"""Incremental full-universe research using the existing individual-stock pipeline."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from threading import local
from typing import cast

from aquest.backtest.service import BacktestService
from aquest.individual_research.service import (
    IndividualStockResearchService,
    InsufficientResearchHistoryError,
)
from aquest.market_data.adapter import BatchMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import RESEARCH_START
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.screening.jobs import TaskCancelledError
from aquest.strategy_discovery.catalog import IndicatorCatalog
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget

from .candidate_rules import (
    _BENCHMARK_VERSION_LIKE as _BENCHMARK_VERSION_LIKE,
)
from .candidate_rules import (
    BENCHMARK_CALIBER_VERSION as BENCHMARK_CALIBER_VERSION,
)
from .candidate_rules import (
    MARKET_POOL_ALGORITHM_VERSION as MARKET_POOL_ALGORITHM_VERSION,
)
from .candidate_rules import (
    MIN_LISTING_HISTORY_DAYS as MIN_LISTING_HISTORY_DAYS,
)
from .candidate_rules import (
    MIN_RESEARCH_BARS as MIN_RESEARCH_BARS,
)
from .candidate_rules import (
    POOL_BOARDS as POOL_BOARDS,
)
from .candidate_rules import (
    RESEARCH_WARMUP_BARS as RESEARCH_WARMUP_BARS,
)
from .candidate_rules import (
    PoolObjective as PoolObjective,
)
from .candidate_rules import (
    _active_candidate as _active_candidate,
)
from .candidate_rules import (
    _boards_from_payload as _boards_from_payload,
)
from .candidate_rules import (
    _calendar_metadata,
    _individual_config,
    _market_fingerprint,
    _positive_int,
    _research_config,
    _symbol_from_payload,
    _trial_count,
)
from .candidate_rules import (
    _fingerprint as _fingerprint,
)
from .candidate_rules import (
    _parse_rule as _parse_rule,
)
from .candidate_rules import (
    _pool_portfolio_config as _pool_portfolio_config,
)
from .candidate_rules import (
    _portfolio_strategies as _portfolio_strategies,
)
from .candidate_rules import (
    _research_settings as _research_settings,
)
from .candidate_rules import (
    _sort_pending_oldest_first as _sort_pending_oldest_first,
)
from .candidate_rules import (
    _symbol_benchmark as _symbol_benchmark,
)
from .candidate_rules import (
    _symbol_board as _symbol_board,
)
from .candidate_rules import (
    bottom_recheck_days as bottom_recheck_days,
)
from .candidate_rules import (
    bottom_recheck_percent as bottom_recheck_percent,
)
from .candidate_rules import (
    no_strategy_recheck_days as no_strategy_recheck_days,
)
from .phase_timing import PhaseTimings
from .progress import (
    POOL_PROGRESS_EMIT_INTERVAL_SECONDS as POOL_PROGRESS_EMIT_INTERVAL_SECONDS,
)
from .progress import (
    PoolEntryWriter as PoolEntryWriter,
)
from .progress import (
    PoolProgressCallback as PoolProgressCallback,
)
from .progress import (
    _PoolProgressCoordinator as _PoolProgressCoordinator,
)
from .progress import (
    _report as _report,
)
from .progress import (
    _TickerProgress as _TickerProgress,
)
from .replacement import (
    COMPOSITE_METRICS as COMPOSITE_METRICS,
)
from .replacement import (
    MIN_BOTTOM_RANK_ENTRIES as MIN_BOTTOM_RANK_ENTRIES,
)
from .replacement import (
    _bottom_ranked_symbols as _bottom_ranked_symbols,
)
from .replacement import (
    _keep_better_automatic_candidates as _keep_better_automatic_candidates,
)
from .replacement import (
    _replacement_reference as _replacement_reference,
)
from .research_run import _ResearchRunMixin
from .resources import pool_worker_cap
from .selection import common_calendar_windows
from .signal_scan import _SignalScanMixin
from .store import StrategyPoolStore
from .tracking_store import PoolTrackingStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _RunRequest:
    """一次策略池运行中跨阶段共享的不变输入与回调。"""

    payload: Mapping[str, object]
    job_id: str
    mode: str
    progress_callback: PoolProgressCallback | None
    abort_check: Callable[[], bool] | None
    timed_writer: PoolEntryWriter | None
    timings: PhaseTimings
    snapshot: Mapping[str, object] | None


@dataclass
class _RunTotals:
    """一次策略池运行的累计计数与排期结果。"""

    completed: int = 0
    skipped: int = 0
    failed: int = 0
    metrics_failed: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)
    deferred: list[date] = field(default_factory=list)
    total: int = 0


def _split_policy(horizon: int) -> dict[str, object]:
    """训练/验证/留出切分口径，随任务结果一并返回给前端展示。"""

    return {
        "method": "按每只股票自身的已完成交易日顺序切分训练、验证、留出",
        "train_ratio": 0.6,
        "validation_ratio": 0.2,
        "holdout_ratio": 0.2,
        "purge_trading_days": horizon,
    }


class MarketStrategyPoolService(_ResearchRunMixin, _SignalScanMixin):
    """Research local A shares with memory-bounded concurrency and checkpoints."""

    def __init__(
        self,
        *,
        store: MarketDataStore,
        adapter: BatchMarketDataAdapter,
        individual_service: IndividualStockResearchService | None = None,
        backtest_service: BacktestService | None = None,
        pool_store: StrategyPoolStore | None = None,
        portfolio_service: PortfolioBacktestService | None = None,
        individual_service_factory: Callable[[], IndividualStockResearchService] | None = None,
        max_pool_workers: int | None = None,
        evaluation_worker_budget: EvaluationWorkerBudget | None = None,
    ) -> None:
        self._store = store
        self._adapter = adapter
        self._individual_service = individual_service
        self._backtest_service = backtest_service
        self._pool_store = pool_store
        self._portfolio_service = portfolio_service
        self._individual_service_factory = individual_service_factory
        self._research_local = local()
        self._evaluation_worker_budget = evaluation_worker_budget
        requested_pool_workers = (
            1
            if individual_service_factory is None
            else pool_worker_cap()
            if max_pool_workers is None
            else max_pool_workers
        )
        self._max_pool_workers = requested_pool_workers
        if self._max_pool_workers < 1:
            raise ValueError("全市场策略池最大并发数必须大于 0")

    def run(
        self,
        payload: Mapping[str, object],
        *,
        job_id: str,
        progress_callback: PoolProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
        entry_writer: PoolEntryWriter | None = None,
        research_snapshot_reader: Callable[[], Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        timings = PhaseTimings()
        mode = str(payload.get("mode") or "full")
        if mode not in {"full", "single", "signals", "portfolio"}:
            raise ValueError("策略池任务范围无效")
        request = _RunRequest(
            payload=payload,
            job_id=job_id,
            mode=mode,
            progress_callback=progress_callback,
            abort_check=abort_check,
            timed_writer=self._timed_entry_writer(entry_writer, timings),
            timings=timings,
            snapshot=research_snapshot_reader() if research_snapshot_reader else None,
        )
        signals_result = self._signals_mode_result(request)
        if signals_result is not None:
            return signals_result
        refs, calendar, horizon, risk_trials = self._resolve_run_targets(request)
        if mode == "portfolio":
            return self._portfolio_mode_result(
                calendar,
                payload,
                horizon,
                progress_callback=progress_callback,
                abort_check=abort_check,
            )
        return self._run_research_mode(request, refs, calendar, horizon, risk_trials)

    @staticmethod
    def _timed_entry_writer(
        entry_writer: PoolEntryWriter | None,
        timings: PhaseTimings,
    ) -> PoolEntryWriter | None:
        """包装落库回调，记录持久化等待耗时。"""

        if entry_writer is None:
            return None
        original_writer = entry_writer

        def _timed_writer(item: Mapping[str, object]) -> None:
            with timings.measure("persist_wait_ms"):
                original_writer(item)

        return _timed_writer

    def _signals_mode_result(self, request: _RunRequest) -> dict[str, object] | None:
        """信号扫描模式直接委托给信号扫描流程。"""

        if request.mode != "signals":
            return None
        payload = request.payload
        signal_symbol = (
            _symbol_from_payload(payload)
            if payload.get("market") is not None or payload.get("code") is not None
            else None
        )
        return self._scan_signals(
            payload,
            job_id=request.job_id,
            single_symbol=signal_symbol,
            progress_callback=request.progress_callback,
            abort_check=request.abort_check,
        )

    def _resolve_run_targets(
        self, request: _RunRequest
    ) -> tuple[list[StockRef], list[date], int, int]:
        """解析研究范围、日历、波段窗口与风险试验次数。"""

        payload = request.payload
        single_symbol = _symbol_from_payload(payload) if request.mode == "single" else None
        risk_trials = _trial_count(payload.get("risk_trials", 3_000))
        research_boards, exclude_st = self._research_universe(
            payload,
            single_symbol,
            saved_settings=request.snapshot.get("settings") if request.snapshot else None,
            settings_supplied=request.snapshot is not None,
        )
        refs = self._list_refs(single_symbol, boards=research_boards, exclude_st=exclude_st)
        if not refs:
            if single_symbol is None and (research_boards is not None or exclude_st):
                raise ValueError("研究范围过滤后没有可研究的标的，请放宽板块勾选或 ST 过滤")
            raise ValueError("本地行情没有可研究的 A 股日线")
        calendar = self._research_calendar()
        horizon = _positive_int(payload.get("horizon"), 10, "波段预测窗口")
        return refs, calendar, horizon, risk_trials

    def _research_calendar(self) -> list[date]:
        """取研究窗口内的已完成交易日历并校验非空。"""

        calendar = self._common_calendar()
        if not calendar:
            raise ValueError("本地行情没有已完成的 A 股日线")
        # 2015 全年只作指标预热（引擎读取 start_date 之前的 warmup_bars 覆盖它），
        # 研究与回测窗口从 RESEARCH_START 起跑；基准与全区间展示窗口随之对齐。
        calendar = [day for day in calendar if day >= RESEARCH_START]
        if not calendar:
            raise ValueError("本地行情没有研究窗口内（2016 年起）的已完成日线")
        return calendar

    def _portfolio_mode_result(
        self,
        calendar: list[date],
        payload: Mapping[str, object],
        horizon: int,
        *,
        progress_callback: PoolProgressCallback | None,
        abort_check: Callable[[], bool] | None,
    ) -> dict[str, object]:
        """执行组合回测模式并返回其结果。"""

        windows = common_calendar_windows(calendar, purge_days=horizon)
        metadata = _calendar_metadata(calendar, windows, horizon)
        objective = str(payload.get("objective") or "")
        if objective not in {"annual_return", "sharpe"}:
            raise ValueError("组合回测必须选择年化收益或夏普目标")
        summary = self._portfolio_summary(
            cast(PoolObjective, objective),
            windows,
            calendar[-1],
            progress_callback=progress_callback,
            progress_index=0,
            progress_total=1,
            abort_check=abort_check,
        )
        return {"mode": "portfolio", "common_calendar": metadata, "portfolio": summary}

    def _run_research_mode(
        self,
        request: _RunRequest,
        refs: list[StockRef],
        calendar: list[date],
        horizon: int,
        risk_trials: int,
    ) -> dict[str, object]:
        """执行 full / single 研究模式并汇总结果。"""

        payload = request.payload
        settings, catalog, config_fingerprint = _research_config(payload, risk_trials)
        rebuild = payload.get("rebuild") is True
        self._prepare_rebuild(request, rebuild=rebuild)
        prior_entries = self._run_prior_entries(request, rebuild=rebuild)
        post_launch_summaries = self._run_post_launch_summaries(request, rebuild=rebuild)
        started = date.today()
        if request.mode == "single" and self._pool_store is not None:
            reused = self._reuse_insufficient_history(
                refs[0],
                prior_entries,
                request=request,
                config_fingerprint=config_fingerprint,
                risk_trials=risk_trials,
                horizon=horizon,
                started=started,
            )
            if reused is not None:
                return reused
        totals = _RunTotals(total=len(refs))
        single_result: dict[str, object] | None = None
        if request.mode == "full":
            self._execute_full_mode(
                request,
                refs,
                totals=totals,
                prior_entries=prior_entries,
                post_launch_summaries=post_launch_summaries,
                calendar=calendar,
                settings=settings,
                catalog=catalog,
                config_fingerprint=config_fingerprint,
                rebuild=rebuild,
            )
        else:
            single_result = self._execute_single_mode(
                request,
                refs[0],
                totals=totals,
                calendar=calendar,
                catalog=catalog,
                settings=settings,
                config_fingerprint=config_fingerprint,
            )
        return self._build_run_result(
            request,
            totals,
            single_result=single_result,
            risk_trials=risk_trials,
            horizon=horizon,
            started=started,
        )

    def _prepare_rebuild(self, request: _RunRequest, *, rebuild: bool) -> None:
        """清空重建时校验模式、取消状态并落库 reset 指令。"""

        if not rebuild:
            return
        if request.mode != "full":
            raise ValueError("只有全市场任务支持清空重建")
        if request.abort_check is not None and request.abort_check():
            raise TaskCancelledError("全市场策略池研究已取消")
        if request.timed_writer is not None:
            request.timed_writer({"reset": True})
        elif self._pool_store is not None:
            self._pool_store.persist_worker_entry({"reset": True}, source_job_id=request.job_id)
        else:
            raise ValueError("清空重建需要可写策略池")

    def _run_prior_entries(
        self,
        request: _RunRequest,
        *,
        rebuild: bool,
    ) -> Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]]:
        """读取研究前的已有条目，供增量复用判断。"""

        snapshot = request.snapshot
        if snapshot is not None and not rebuild:
            return {
                (str(row[0]), str(row[1])): (
                    str(row[2] or ""),
                    str(row[3] or ""),
                    str(row[4] or ""),
                    bool(row[5]),
                    datetime.fromisoformat(str(row[6])) if row[6] else None,
                )
                for row in cast(list[list[object]], snapshot["prior"])
            }
        return self._prior_entries() if not rebuild and request.mode in {"full", "single"} else {}

    def _run_post_launch_summaries(
        self,
        request: _RunRequest,
        *,
        rebuild: bool,
    ) -> Mapping[tuple[str, str, str], Mapping[str, object]]:
        """只取自动版本的跟踪摘要，避免手工覆盖影响自动候选重研判定。"""

        if rebuild or request.mode not in {"full", "single"} or self._store is None:
            return {}
        snapshot = request.snapshot
        # 只取自动版本的跟踪摘要：手工覆盖生效时，手工账户的表现不能拿来决定
        # 自动候选要不要重研；老快照缺字段时衰减判定不生效，跟踪刷新一轮后补齐。
        if snapshot is not None:
            return {
                (str(row[0]), str(row[1]), str(row[2])): cast(Mapping[str, object], row[3])
                for row in cast(list[list[object]], snapshot["summaries"])
            }
        return PoolTrackingStore(self._store).automatic_summaries()

    def _reuse_insufficient_history(
        self,
        ref: StockRef,
        prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
        *,
        request: _RunRequest,
        config_fingerprint: str,
        risk_trials: int,
        horizon: int,
        started: date,
    ) -> dict[str, object] | None:
        """单股重跑且历史样本不足、行情与配置未变时复用旧记录。"""

        prior = prior_entries.get((ref.market, ref.code))
        if prior is None or prior[1] != config_fingerprint or prior[2] != "insufficient_history":
            return None
        try:
            market_fingerprint = _market_fingerprint(self._adapter, ref)
        except Exception:  # noqa: BLE001 - fingerprint errors should allow a fresh attempt
            logger.exception("读取单股历史样本不足指纹失败: %s", ref.symbol)
            return None
        # 显式单股重跑与全市场增量的语义不同：这只股票上次连研究都没法
        # 开始（历史不足），行情没变时重试注定以同样失败收场，跳过省
        # 一次必败寻优；数据长了的当天指纹就不同，自然落到重新研究。
        if not market_fingerprint or market_fingerprint != prior[0]:
            return None
        snapshot = request.snapshot
        saved_entry = (
            next(
                (
                    item
                    for item in cast(list[dict[str, object]], snapshot["entries"])
                    if item.get("market") == ref.market and item.get("code") == ref.code
                ),
                {},
            )
            if snapshot is not None
            else (self._pool_store.get(ref.market, ref.code) if self._pool_store else None) or {}
        )
        _report(request.progress_callback, 1, 1, "复用历史样本不足记录", ref.symbol, 1)
        return {
            "mode": "single",
            "total_symbols": 1,
            "completed_symbols": 1,
            "skipped_symbols": 1,
            "failed_symbols": 0,
            "errors": [],
            "split_policy": _split_policy(horizon),
            "single_candidate": {
                "market": ref.market,
                "code": ref.code,
                "name": ref.name or "",
                "status": "insufficient_history",
                "error": saved_entry.get("last_error") or "历史样本不足：当前数据和研究配置未变化",
                "annual_candidate": None,
                "sharpe_candidate": None,
                "saved_to_pool": True,
            },
            "risk_trials_per_rule_set": risk_trials,
            "started_date": started.isoformat(),
        }

    def _execute_full_mode(
        self,
        request: _RunRequest,
        refs: list[StockRef],
        *,
        totals: _RunTotals,
        prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
        post_launch_summaries: Mapping[tuple[str, str, str], Mapping[str, object]],
        calendar: list[date],
        settings: Mapping[str, object],
        catalog: IndicatorCatalog,
        config_fingerprint: str,
        rebuild: bool,
    ) -> None:
        """执行全市场模式：先预扫描排期，再并发研究待重算标的。"""

        snapshot = request.snapshot
        # 清空重建不使用旧候选做降级保护；增量研究读一次全表，既给预扫描复用，
        # 也给逐股重研时的「不降级」比较用。
        entries_index = (
            {}
            if rebuild
            else {
                (str(item["market"]), str(item["code"])): item
                for item in cast(list[dict[str, object]], snapshot["entries"])
            }
            if snapshot is not None
            else self._pool_entries_index()
        )
        plan = self._plan_research_queue(
            refs,
            prior_entries,
            config_fingerprint,
            post_launch_summaries=post_launch_summaries,
            entries=entries_index,
            data_end=calendar[-1] if calendar else None,
        )
        pending_refs = plan.pending
        reused_count = len(plan.reusable)
        totals.deferred = [until for _, until in plan.deferred]
        totals.total = len(pending_refs)
        (
            totals.completed,
            totals.skipped,
            totals.failed,
            totals.errors,
            totals.metrics_failed,
        ) = self._run_full_research(
            pending_refs,
            calendar=calendar,
            settings=settings,
            value_ids=catalog.value_ids,
            signal_ids=catalog.signal_ids,
            config_fingerprint=config_fingerprint,
            prior_entries=prior_entries,
            post_launch_summaries=post_launch_summaries,
            previous_entries=entries_index,
            bottom_symbols=plan.bottom_symbols,
            job_id=request.job_id,
            total_work=totals.total,
            reused_symbols=reused_count,
            deferred=totals.deferred,
            progress_callback=request.progress_callback,
            abort_check=request.abort_check,
            entry_writer=request.timed_writer,
            timings=request.timings,
        )
        totals.skipped += reused_count

    def _execute_single_mode(
        self,
        request: _RunRequest,
        ref: StockRef,
        *,
        totals: _RunTotals,
        calendar: list[date],
        catalog: IndicatorCatalog,
        settings: Mapping[str, object],
        config_fingerprint: str,
    ) -> dict[str, object] | None:
        """执行单股研究模式，返回单股结果明细并更新累计计数。"""

        symbol = f"{ref.market}:{ref.code}"
        config = _individual_config(
            ref,
            calendar[0],
            calendar[-1],
            catalog.value_ids,
            catalog.signal_ids,
            settings,
        )
        ticker_progress = _TickerProgress(
            index=1,
            total=totals.total,
            symbol=symbol,
            name=ref.name or "",
            callback=request.progress_callback,
        )
        try:
            record, single_result = self._research_symbol(
                ref,
                config,
                job_id=request.job_id,
                mode="single",
                config_fingerprint=config_fingerprint,
                previous_market_fingerprint="",
                progress=ticker_progress,
                abort_check=request.abort_check,
                timings=request.timings,
            )
            saved_to_pool = self._persist_single_record(request, ref, record)
            if single_result is not None:
                single_result["saved_to_pool"] = saved_to_pool
            totals.completed = 1
            _report(
                request.progress_callback,
                totals.completed,
                totals.total,
                "保存标的候选",
                symbol,
                0,
            )
            return single_result
        except TaskCancelledError:
            raise
        except InsufficientResearchHistoryError as exc:
            return self._single_insufficient_history(
                request,
                ref,
                exc,
                symbol=symbol,
                config_fingerprint=config_fingerprint,
                totals=totals,
            )
        except Exception as exc:  # noqa: BLE001 - expose a safe single-symbol failure
            raise ValueError(f"{symbol} 个股研究失败：{str(exc)[:500]}") from exc

    def _persist_single_record(
        self,
        request: _RunRequest,
        ref: StockRef,
        record: Mapping[str, object],
    ) -> bool:
        """把单股研究记录落库，返回是否保存成功。"""

        if request.timed_writer is not None:
            request.timed_writer(record)
            return True
        if self._pool_store is None:
            return False
        annual_candidate = record.get("annual_candidate")
        sharpe_candidate = record.get("sharpe_candidate")
        benchmark = record.get("benchmark")
        self._pool_store.upsert_automatic(
            market=ref.market,
            code=ref.code,
            name=ref.name or "",
            annual_candidate=(
                dict(annual_candidate) if isinstance(annual_candidate, Mapping) else None
            ),
            sharpe_candidate=(
                dict(sharpe_candidate) if isinstance(sharpe_candidate, Mapping) else None
            ),
            data_fingerprint=str(record.get("data_fingerprint") or ""),
            market_fingerprint=str(record.get("market_fingerprint") or ""),
            config_fingerprint=str(record.get("config_fingerprint") or ""),
            source_job_id=request.job_id,
            benchmark=(dict(benchmark) if isinstance(benchmark, Mapping) else None),
        )
        return True

    def _single_insufficient_history(
        self,
        request: _RunRequest,
        ref: StockRef,
        exc: InsufficientResearchHistoryError,
        *,
        symbol: str,
        config_fingerprint: str,
        totals: _RunTotals,
    ) -> dict[str, object]:
        """记录历史样本不足的检查点并组装单股结果。"""

        try:
            market_fingerprint = _market_fingerprint(self._adapter, ref)
        except Exception as fingerprint_error:  # noqa: BLE001 - missing fingerprint retries
            message = f"{symbol} 研究样本不足，且无法记录行情指纹"
            raise ValueError(message) from fingerprint_error
        message = f"历史样本不足：{exc}"
        checkpoint = {
            "market": ref.market,
            "code": ref.code,
            "name": ref.name or "",
            "error": message,
            "status": "insufficient_history",
            "data_fingerprint": exc.data_fingerprint,
            "market_fingerprint": market_fingerprint,
            "config_fingerprint": config_fingerprint,
            "source_job_id": request.job_id,
        }
        if request.timed_writer is not None:
            request.timed_writer(checkpoint)
            saved_to_pool = True
        elif self._pool_store is not None:
            self._pool_store.persist_worker_entry(checkpoint, source_job_id=request.job_id)
            saved_to_pool = True
        else:
            saved_to_pool = False
        totals.skipped = 1
        totals.completed = 1
        _report(
            request.progress_callback,
            totals.completed,
            totals.total,
            "历史样本不足",
            symbol,
            totals.skipped,
        )
        return {
            "market": ref.market,
            "code": ref.code,
            "name": ref.name or "",
            "status": "insufficient_history",
            "error": message,
            "split_metadata": exc.split_metadata,
            "annual_candidate": None,
            "sharpe_candidate": None,
            "saved_to_pool": saved_to_pool,
        }

    @staticmethod
    def _build_run_result(
        request: _RunRequest,
        totals: _RunTotals,
        *,
        single_result: dict[str, object] | None,
        risk_trials: int,
        horizon: int,
        started: date,
    ) -> dict[str, object]:
        """汇总一次策略池运行的返回结构。"""

        return {
            "mode": request.mode,
            "total_symbols": totals.total,
            "completed_symbols": totals.completed,
            "skipped_symbols": totals.skipped,
            "failed_symbols": totals.failed,
            "full_period_failures": totals.metrics_failed,
            "phase_durations_ms": request.timings.snapshot(),
            # 排期出去的历史样本不足标的：本轮不占队列，但用户得知道它们哪天回来，
            # 否则「需重算 0 只」看着像任务什么都不用做（2026-10-19 用户要求）。
            "deferred_symbols": len(totals.deferred),
            "next_eligible_date": min(totals.deferred).isoformat() if totals.deferred else None,
            "errors": totals.errors[:200],
            "split_policy": _split_policy(horizon),
            "single_candidate": single_result,
            "risk_trials_per_rule_set": risk_trials,
            "started_date": started.isoformat(),
        }

    def estimate_incremental(self, payload: Mapping[str, object]) -> dict[str, object]:
        """点「增量更新策略池」之前的工作量预估。

        与任务预扫描同源：同一份研究口径指纹、同一批跟踪摘要、同一个
        `_plan_research_queue`（含弱策略到期与上线后衰减那两道判定），所以这里的
        「待重算」就是点下去之后进度条上「需重算 N 只」的那个数。
        """

        research_boards, exclude_st = self._research_universe(payload, None)
        refs = self._list_refs(None, boards=research_boards, exclude_st=exclude_st)
        with self._store.read_session() as connection:
            latest = connection.execute(
                """
                SELECT MAX(trade_date) FROM daily_bars
                WHERE instrument_type = 'stock' AND bar_status = 'completed' AND trade_date >= ?
                """,
                [RESEARCH_START],
            ).fetchone()
        data_end = latest[0] if latest and isinstance(latest[0], date) else None
        risk_trials = _trial_count(payload.get("risk_trials", 3_000))
        _, _, config_fingerprint = _research_config(payload, risk_trials)
        rebuild = payload.get("rebuild") is True
        if rebuild or not refs:
            # 清空重建不复用任何东西；范围过滤到没有标的时没什么可跑。
            return {
                "universe_symbols": len(refs),
                "pending_symbols": len(refs),
                "reusable_symbols": 0,
                "deferred_symbols": 0,
                "next_eligible_date": None,
                "rebuild": rebuild,
                "risk_trials": risk_trials,
                "boards": sorted(research_boards) if research_boards is not None else None,
                "exclude_st": exclude_st,
                "data_end": data_end.isoformat() if data_end is not None else None,
            }
        prior_entries = self._prior_entries()
        needs_candidate_data = any(
            self._can_reuse(prior_entries[key], config_fingerprint)
            and prior_entries[key][2] in {"ready", "partial"}
            and prior_entries[key][3]
            for ref in refs
            if (key := (ref.market, ref.code)) in prior_entries
        )
        entries = self._pool_entries_index() if needs_candidate_data else {}
        summaries = PoolTrackingStore(self._store).automatic_summaries() if entries else {}
        plan = self._plan_research_queue(
            refs,
            prior_entries,
            config_fingerprint,
            post_launch_summaries=summaries,
            entries=entries,
            data_end=data_end,
        )
        next_date = min((until for _, until in plan.deferred), default=None)
        return {
            "universe_symbols": len(refs),
            "pending_symbols": len(plan.pending),
            "reusable_symbols": len(plan.reusable),
            "deferred_symbols": len(plan.deferred),
            "next_eligible_date": next_date.isoformat() if next_date is not None else None,
            "rebuild": False,
            "risk_trials": risk_trials,
            "boards": sorted(research_boards) if research_boards is not None else None,
            "exclude_st": exclude_st,
            "data_end": data_end.isoformat() if data_end is not None else None,
        }


__all__ = ["MarketStrategyPoolService"]
