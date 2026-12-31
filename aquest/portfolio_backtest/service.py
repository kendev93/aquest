"""Dynamic ranked-slot portfolio backtesting service facade."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import cast

import numpy as np
import pandas as pd

from aquest.concurrency import MAX_WORKERS
from aquest.errors import error_reason
from aquest.formulas.custom import ParsedFormula, parse_formula
from aquest.formulas.registry import FORMULA_REGISTRY, FormulaRegistry
from aquest.indicators.cache import IndicatorCache
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.screening.jobs import TaskCancelledError
from aquest.strategy_fitness.rolling import RollingFitnessFilter, RollingFitnessHistory

from .checkpoint import SimulationCheckpoint
from .context import (
    _CONTEXT_PRELOAD_CHUNK_SIZE,
    PortfolioContextMixin,
    PortfolioMarketDataAdapter,
    _StockSeries,
)
from .models import PortfolioBacktestConfig, PortfolioBacktestReport, PortfolioJsonValue
from .report import PortfolioReportMixin, _portfolio_fingerprint
from .risk import _atr_series
from .simulation import PortfolioSimulationMixin

PortfolioBacktestProgressCallback = Callable[[int, int], None]


class PortfolioBacktestService(
    PortfolioContextMixin,
    PortfolioSimulationMixin,
    PortfolioReportMixin,
):
    """Coordinate context preparation, simulation, and report assembly."""

    def __init__(
        self,
        adapter: PortfolioMarketDataAdapter | None = None,
        registry: FormulaRegistry | None = None,
        indicator_cache: IndicatorCache | None = None,
    ) -> None:
        self._adapter = adapter or StoreMarketDataAdapter(MarketDataStore())
        self._registry = registry or FORMULA_REGISTRY
        self._indicator_cache = indicator_cache
        self._risk_ranked_context_source: Sequence[_StockSeries] | None = None
        self._risk_ranked_context_key: tuple[str, str] | None = None
        self._risk_ranked_candidate_index: dict[int, np.ndarray] | None = None
        self._prepared_action_contexts: Sequence[_StockSeries] | None = None

    def _load_chunk_contexts(
        self,
        chunk: list[StockRef],
        config: PortfolioBacktestConfig,
        parsed: ParsedFormula | None,
        *,
        frames: Mapping[tuple[str, str], pd.DataFrame] | None,
        executor: ThreadPoolExecutor | None,
        offset: int,
        total: int,
        progress_callback: PortfolioBacktestProgressCallback | None,
        abort_check: Callable[[], bool] | None,
        contexts: list[_StockSeries],
        failure_reasons: Counter[str],
    ) -> None:
        """加载一批标的的行情上下文（可选并行），失败按原因计数。"""

        def build(ref: StockRef) -> _StockSeries | None:
            if abort_check is not None and abort_check():
                raise TaskCancelledError("组合回测已取消")
            frame = frames.get((ref.market, ref.code)) if frames is not None else None
            if frames is not None and frame is None:
                return None
            return self._build_context(ref, config, parsed, frame=frame)

        if executor is None:
            for current, ref in enumerate(chunk, start=offset + 1):
                if abort_check is not None and abort_check():
                    raise TaskCancelledError("组合回测已取消")
                try:
                    context = build(ref)
                except TaskCancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad stock must not abort a portfolio
                    failure_reasons[error_reason(exc)] += 1
                    context = None
                if context is not None:
                    contexts.append(context)
                if progress_callback is not None:
                    progress_callback(current, total)
            return
        futures = {executor.submit(build, ref): index for index, ref in enumerate(chunk)}
        batch_contexts: dict[int, _StockSeries] = {}
        completed = offset
        for future in as_completed(futures):
            if abort_check is not None and abort_check():
                for pending in futures:
                    pending.cancel()
                raise TaskCancelledError("组合回测已取消")
            try:
                context = future.result()
            except TaskCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad stock must not abort a portfolio
                failure_reasons[error_reason(exc)] += 1
                context = None
            if context is not None:
                batch_contexts[futures[future]] = context
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, total)
        contexts.extend(batch_contexts[index] for index in sorted(batch_contexts))

    def _load_contexts(
        self,
        refs: list[StockRef],
        config: PortfolioBacktestConfig,
        parsed: ParsedFormula | None,
        *,
        progress_callback: PortfolioBacktestProgressCallback | None,
        abort_check: Callable[[], bool] | None,
    ) -> tuple[list[_StockSeries], Counter[str]]:
        """分批加载全部候选上下文并汇总失败原因。"""

        contexts: list[_StockSeries] = []
        failure_reasons: Counter[str] = Counter()
        # 一次只装一批。曾经是整批读进来再慢慢算：全市场 5000 只 × 全历史常驻在内存里
        # 是十几 GB，回测会把整个后端进程一起带下水（容器直接被 VM 回收，前端只看到
        # 一句含糊的报错）。分批后峰值只跟批次大小有关，算完的批次可以立刻丢掉。
        batched = self._supports_batch_frames()
        parallel_contexts = batched and len(refs) > 1
        executor = (
            ThreadPoolExecutor(
                max_workers=min(MAX_WORKERS, len(refs)),
                thread_name_prefix="portfolio-context",
            )
            if parallel_contexts
            else None
        )
        try:
            for offset in range(0, len(refs), _CONTEXT_PRELOAD_CHUNK_SIZE):
                if abort_check is not None and abort_check():
                    raise TaskCancelledError("组合回测已取消")
                chunk = refs[offset : offset + _CONTEXT_PRELOAD_CHUNK_SIZE]
                frames = self._batch_frames(chunk, config) if batched else None
                if abort_check is not None and abort_check():
                    raise TaskCancelledError("组合回测已取消")
                self._preload_indicator_cache(
                    {
                        (ref.market, ref.code): frames[(ref.market, ref.code)]
                        for ref in chunk
                        if frames is not None and (ref.market, ref.code) in frames
                    },
                    config,
                    parsed,
                )
                self._load_chunk_contexts(
                    chunk,
                    config,
                    parsed,
                    frames=frames,
                    executor=executor,
                    offset=offset,
                    total=len(refs),
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                    contexts=contexts,
                    failure_reasons=failure_reasons,
                )
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
        return contexts, failure_reasons

    def run(
        self,
        config: PortfolioBacktestConfig,
        progress_callback: PortfolioBacktestProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
        *,
        phase_callback: Callable[[str], None] | None = None,
    ) -> PortfolioBacktestReport:
        if phase_callback is not None:
            phase_callback("loading")
        self._refresh_corporate_action_cache()
        resolved = self._list_refs(config)
        refs = resolved.refs
        parsed = parse_formula(config.formula_text) if config.formula_text else None
        self._validate_outputs(config, parsed)
        contexts, failure_reasons = self._load_contexts(
            refs,
            config,
            parsed,
            progress_callback=progress_callback,
            abort_check=abort_check,
        )
        if not contexts:
            return self._empty_report(config, len(refs), failure_reasons, resolved)
        dates = self._global_dates(contexts)
        if not dates:
            return self._empty_report(config, len(refs), failure_reasons, resolved)
        if phase_callback is not None and config.fitness_rank_weight > 0:
            phase_callback("fitness")
        fitness_filter = self._build_fitness_filter(contexts, config, abort_check=abort_check)
        if phase_callback is not None:
            phase_callback("simulation")
        simulation = self._simulate(
            contexts,
            dates,
            config,
            fitness_filter,
            abort_check=abort_check,
        )
        if phase_callback is not None:
            phase_callback("report")
        report = self._build_report(
            config,
            dates,
            len(refs),
            len(contexts),
            len(refs) - len(contexts),
            failure_reasons,
            simulation,
            _portfolio_fingerprint(contexts),
            resolved,
            contexts,
        )
        return report

    def run_prepared_contexts(
        self,
        config: PortfolioBacktestConfig,
        contexts: Sequence[_StockSeries],
        *,
        total_candidates: int | None = None,
        include_details: bool = True,
        checkpoint: SimulationCheckpoint | None = None,
        checkpoint_callback: Callable[[SimulationCheckpoint], None] | None = None,
        precompute_ranked_candidates: bool = False,
    ) -> PortfolioBacktestReport:
        return cast(
            PortfolioBacktestReport,
            self._run_prepared_contexts(
                config,
                contexts,
                total_candidates=total_candidates,
                include_details=include_details,
                checkpoint=checkpoint,
                checkpoint_callback=checkpoint_callback,
                precompute_ranked_candidates=precompute_ranked_candidates,
                metrics_only=False,
            ),
        )

    def run_prepared_metrics(
        self,
        config: PortfolioBacktestConfig,
        contexts: Sequence[_StockSeries],
        *,
        total_candidates: int | None = None,
        checkpoint: SimulationCheckpoint | None = None,
        checkpoint_callback: Callable[[SimulationCheckpoint], None] | None = None,
        precompute_ranked_candidates: bool = False,
    ) -> dict[str, object]:
        """Run an optimizer candidate and return only metrics and replay identity."""

        return cast(
            dict[str, object],
            self._run_prepared_contexts(
                config,
                contexts,
                total_candidates=total_candidates,
                include_details=False,
                checkpoint=checkpoint,
                checkpoint_callback=checkpoint_callback,
                precompute_ranked_candidates=precompute_ranked_candidates,
                metrics_only=True,
            ),
        )

    def _prepare_action_contexts(self, contexts: Sequence[_StockSeries]) -> None:
        """切换共享快照时刷新公司行动缓存（同批候选只查一次）。"""

        # 公司行动只取决于 (标的, 窗口)，与候选的风控参数无关；共享快照会把同一个
        # contexts 对象回给一次寻优里的每个候选，所以这里只在批次换脸时查一次。
        # 逐候选重查等于每候选开一条只读库连接（实测 12.9ms，占单候选成本四成）。
        # 顶层运行仍在 run / run_stock / replay_account 各自入口刷新，「每次运行
        # 都能看到最新除权事件」的契约不变。
        if contexts is not self._prepared_action_contexts:
            self._refresh_corporate_action_cache()
            self._preload_corporate_actions((context.market, context.code) for context in contexts)
            self._prepared_action_contexts = contexts

    def _prepared_empty_report(
        self,
        config: PortfolioBacktestConfig,
        candidate_total: int,
        reason: str,
        *,
        metrics_only: bool,
    ) -> PortfolioBacktestReport | dict[str, object]:
        """共享快照没有可用标的或日期时的空报告。"""

        report = self._empty_report(config, candidate_total, {reason: candidate_total})
        return self._search_summary_from_report(report) if metrics_only else report

    def _prepared_no_trade_result(
        self,
        config: PortfolioBacktestConfig,
        prepared: list[_StockSeries],
        dates: list[int],
        candidate_total: int,
        data_fingerprint: str,
        *,
        include_details: bool,
        metrics_only: bool,
    ) -> PortfolioBacktestReport | dict[str, object]:
        """预检无可交易候选时返回空模拟结果。"""

        simulation = self._no_trade_simulation(dates, config, include_details=include_details)
        if metrics_only:
            return self._build_search_summary(config, simulation, data_fingerprint)
        return self._build_report(
            config,
            dates,
            candidate_total,
            len(prepared),
            candidate_total - len(prepared),
            {},
            simulation,
            data_fingerprint,
            None,
            prepared,
        )

    def _prepared_ranked_index(
        self,
        contexts: Sequence[_StockSeries],
        prepared: Sequence[_StockSeries],
        dates: list[int],
        config: PortfolioBacktestConfig,
        *,
        precompute_ranked_candidates: bool,
        include_details: bool,
    ) -> dict[int, np.ndarray] | None:
        """按需构建或复用排序候选索引缓存。"""

        if not (
            precompute_ranked_candidates and not include_details and config.fitness_rank_weight == 0
        ):
            self._risk_ranked_context_source = None
            self._risk_ranked_context_key = None
            self._risk_ranked_candidate_index = None
            return None
        context_key = (config.ranking_value, config.rank_order)
        if (
            contexts is self._risk_ranked_context_source
            and context_key == self._risk_ranked_context_key
            and self._risk_ranked_candidate_index is not None
        ):
            return self._risk_ranked_candidate_index
        self._risk_ranked_context_source = contexts
        self._risk_ranked_context_key = context_key
        self._risk_ranked_candidate_index = self._build_ranked_candidate_index(
            prepared,
            dates,
            config,
        )
        return self._risk_ranked_candidate_index

    def _run_prepared_simulation(
        self,
        config: PortfolioBacktestConfig,
        prepared: list[_StockSeries],
        dates: list[int],
        candidate_total: int,
        data_fingerprint: str,
        *,
        include_details: bool,
        checkpoint: SimulationCheckpoint | None,
        checkpoint_callback: Callable[[SimulationCheckpoint], None] | None,
        ranked_candidate_index: dict[int, np.ndarray] | None,
        metrics_only: bool,
    ) -> PortfolioBacktestReport | dict[str, object]:
        """运行模拟器并按 metrics_only 返回摘要或完整报告。"""

        fitness_filter = self._build_fitness_filter(prepared, config)
        # 寻优把每个候选的模拟结果只折成几个绩效数字：没有检查点消费者时，逐 bar 净值
        # 明细、下一笔挂单计划和整份检查点的深拷都没人读，属于纯开销。
        lightweight = bool(metrics_only and checkpoint_callback is None and checkpoint is None)
        simulation = self._simulate(
            prepared,
            dates,
            config,
            fitness_filter,
            include_details=include_details,
            checkpoint=checkpoint,
            data_fingerprint=data_fingerprint,
            ranked_candidate_index=ranked_candidate_index,
            lightweight=lightweight,
        )
        restored_checkpoint = simulation.get("checkpoint")
        if checkpoint_callback is not None and isinstance(
            restored_checkpoint, SimulationCheckpoint
        ):
            checkpoint_callback(restored_checkpoint)
        if metrics_only:
            return self._build_search_summary(config, simulation, data_fingerprint)
        return self._build_report(
            config,
            dates,
            candidate_total,
            len(prepared),
            candidate_total - len(prepared),
            {},
            simulation,
            data_fingerprint,
            None,
            prepared,
        )

    def _run_prepared_contexts(
        self,
        config: PortfolioBacktestConfig,
        contexts: Sequence[_StockSeries],
        *,
        total_candidates: int | None = None,
        include_details: bool = True,
        checkpoint: SimulationCheckpoint | None = None,
        checkpoint_callback: Callable[[SimulationCheckpoint], None] | None = None,
        precompute_ranked_candidates: bool = False,
        metrics_only: bool,
    ) -> PortfolioBacktestReport | dict[str, object]:
        """Run the simulator on candidate-specific contexts prepared upstream.

        Strategy discovery uses a read-only shared market snapshot to avoid
        loading and calculating the same full universe for every candidate.
        The contexts still flow through this service's canonical simulator and
        report builder, so ordinary backtest semantics remain the source of
        truth.
        """

        self._prepare_action_contexts(contexts)
        if config.formula_text:
            raise ValueError("共享行情快照不支持自定义公式")
        self._validate_outputs(config, None)
        if contexts is not self._risk_ranked_context_source:
            self._risk_ranked_context_source = None
            self._risk_ranked_context_key = None
            self._risk_ranked_candidate_index = None
        prepared = list(contexts)
        candidate_total = max(len(prepared), total_candidates or len(prepared))
        if not prepared:
            return self._prepared_empty_report(
                config, candidate_total, "共享行情快照没有可用标的", metrics_only=metrics_only
            )
        dates = self._global_dates(prepared)
        if not dates:
            return self._prepared_empty_report(
                config, candidate_total, "共享行情快照没有可用日期", metrics_only=metrics_only
            )
        data_fingerprint = _portfolio_fingerprint(prepared)
        if not self._has_preflight_candidates(prepared, config):
            return self._prepared_no_trade_result(
                config,
                prepared,
                dates,
                candidate_total,
                data_fingerprint,
                include_details=include_details,
                metrics_only=metrics_only,
            )
        ranked_candidate_index = self._prepared_ranked_index(
            contexts,
            prepared,
            dates,
            config,
            precompute_ranked_candidates=precompute_ranked_candidates,
            include_details=include_details,
        )
        return self._run_prepared_simulation(
            config,
            prepared,
            dates,
            candidate_total,
            data_fingerprint,
            include_details=include_details,
            checkpoint=checkpoint,
            checkpoint_callback=checkpoint_callback,
            ranked_candidate_index=ranked_candidate_index,
            metrics_only=metrics_only,
        )

    def run_stock(
        self,
        ref: StockRef,
        config: PortfolioBacktestConfig,
        parsed_formula: ParsedFormula | None = None,
        *,
        metrics_only: bool = False,
    ) -> PortfolioBacktestReport:
        """Run the same execution rules for one stock reference.

        ``metrics_only`` 走 numba 内核路径并跳过净值/持仓等明细表组装，供规则对
        初筛这类只读绩效数字的调用方使用；返回的 report 只保证 ``performance``、
        ``trades``、``data_fingerprint``、``diagnostic`` 与完整路径一致。
        """

        self._refresh_corporate_action_cache()
        parsed = parsed_formula
        if parsed is None and config.formula_text:
            parsed = parse_formula(config.formula_text)
        self._validate_outputs(config, parsed)
        context = self._build_context(ref, config, parsed)
        if context is None:
            raise ValueError("股票没有可用于回测的行情数据")
        dates = self._global_dates([context])
        if not dates:
            raise ValueError("股票没有可用于回测的日期")
        data_fingerprint = context.data_fingerprint
        if metrics_only:
            if self._has_preflight_candidates([context], config):
                simulation = self._simulate([context], dates, config, include_details=False)
            else:
                simulation = self._no_trade_simulation(dates, config, include_details=False)
            summary = self._build_search_summary(config, simulation, data_fingerprint)
            return replace(
                self._empty_report(config, 1, {}),
                processed=1,
                skipped=0,
                bars=len(dates),
                performance=cast("Mapping[str, float | None]", summary["performance"]),
                trades=tuple(cast("list[Mapping[str, PortfolioJsonValue]]", summary["trades"])),
                diagnostic=cast("str | None", summary["diagnostic"]),
                data_fingerprint=data_fingerprint,
            )
        simulation = self._simulate([context], dates, config)
        return self._build_report(
            config,
            dates,
            1,
            1,
            0,
            {},
            simulation,
            data_fingerprint,
            None,
            [context],
        )

    def _build_fitness_filter(
        self,
        contexts: list[_StockSeries],
        config: PortfolioBacktestConfig,
        *,
        abort_check: Callable[[], bool] | None = None,
    ) -> RollingFitnessFilter | None:
        if config.fitness_rank_weight <= 0:
            return None
        history_config = replace(config, fitness_rank_weight=0.0, max_positions=1)
        histories: dict[str, RollingFitnessHistory] = {}
        for context in contexts:
            if abort_check is not None and abort_check():
                raise TaskCancelledError("组合回测已取消")
            simulation = self._simulate(
                [context],
                [int(value) for value in context.dates],
                history_config,
                None,
                include_details=False,
            )
            histories[context.symbol] = RollingFitnessHistory.from_records(
                trades=cast(list[dict[str, PortfolioJsonValue]], simulation["trades"]),
                equity=cast(list[dict[str, PortfolioJsonValue]], simulation["equity"]),
            )
        return RollingFitnessFilter(
            histories,
            min_trades=config.fitness_min_trades,
            max_drawdown=config.fitness_max_drawdown,
        )


__all__ = [
    "PortfolioBacktestProgressCallback",
    "PortfolioBacktestService",
    "PortfolioMarketDataAdapter",
    "SimulationCheckpoint",
    "_StockSeries",
    "_atr_series",
]
