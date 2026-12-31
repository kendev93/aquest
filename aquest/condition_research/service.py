"""Mine and replay buy/sell condition candidates across independent stocks."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import cast

from aquest.backtest.service import (
    BacktestMarketDataAdapter,
    BacktestService,
)
from aquest.formulas.registry import FORMULA_REGISTRY, FormulaRegistry
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.market_data.store import MarketDataStore

from . import parallel
from .metrics import summarize_backtests
from .mining import MinedCondition
from .models import ConditionResearchConfig
from .parallel import (
    CandidateWindowOutcome,
    CandidateWindowPayload,
    HoldoutOutcome,
    HoldoutPayload,
    TrainPayload,
)
from .reporting import (
    _candidate_evidence_key,
    _combined_fingerprint,
    _condition_dict,
    _disclosure,
    _resolved_ranking,
    _rolling_note,
    _sample_totals,
    _select_holdout_candidates,
    _splits_dict,
    _without_stock_rows,
    assign_validation_objective_scores,
    candidate_constraint_failures,
    candidate_performance_warnings,
)
from .reporting import (
    _mining_dict as _mining_dict,
)
from .resources import (
    ResearchWorkerPlan,
    plan_research_workers,
)
from .samples import MiningSamples
from .sensitivity import build_sensitivity_for_samples, sensitivity_dict
from .service_reporting import (
    CancelCheck as CancelCheck,
)
from .service_reporting import (
    OutcomeT as OutcomeT,
)
from .service_reporting import (
    ProgressCallback as ProgressCallback,
)
from .service_reporting import (
    ResearchMarketDataAdapter as ResearchMarketDataAdapter,
)
from .service_reporting import (
    _ConditionReportingMixin,
)
from .service_reporting import (
    _holdout_evaluation as _holdout_evaluation,
)
from .service_reporting import (
    _KeyedOutcome as _KeyedOutcome,
)
from .service_rollout import _ConditionRolloutMixin
from .time_split import DateWindow, ResearchSplits, split_calendar_range, split_windows
from .worker_tasks import (
    _candidate_window_task,
    _holdout_task,
    _train_task,
)


@dataclass
class _RunContext:
    """一次条件研究运行的共享上下文，避免各阶段辅助方法重复传递参数。"""

    config: ConditionResearchConfig
    refs: Sequence[StockRef]
    splits: ResearchSplits
    feature_ids: tuple[str, ...]
    fingerprints: dict[str, str]
    failures: Counter[str]
    progress_callback: ProgressCallback | None
    cancel_check: CancelCheck | None
    executor: parallel.ResearchExecutor | None
    work_total: int
    trading_dates: Sequence[date] | None


@dataclass
class _PreparedResearch:
    """训练阶段与候选挖掘的产物，供后续验证、留出阶段复用。"""

    mined: list[tuple[str, str, MinedCondition]]
    trial_context: dict[str, object]
    sample_totals: Mapping[str, Mapping[str, object]]
    baseline_train: Mapping[str, object]
    full_period_reports: list[Mapping[str, object]]
    buy_samples: list[MiningSamples]
    sell_samples: list[MiningSamples]
    processed: set[str]
    ranking: dict[str, object]


class ConditionResearchService(_ConditionRolloutMixin, _ConditionReportingMixin):
    """Run fixed base rules, mine outcome-contrast rules, then replay candidates."""

    def __init__(
        self,
        *,
        adapter: ResearchMarketDataAdapter | None = None,
        store: MarketDataStore | None = None,
        backtest_service: BacktestService | None = None,
        registry: FormulaRegistry | None = None,
        workers: int | None = None,
        memory_budget_bytes: int | None = None,
    ) -> None:
        selected_store = store
        if adapter is None and selected_store is None:
            selected_store = MarketDataStore()
        self._store = selected_store
        self._adapter = (
            adapter
            if adapter is not None
            else StoreMarketDataAdapter(cast(MarketDataStore, selected_store))
        )
        self._registry = registry or FORMULA_REGISTRY
        self._backtest_service = backtest_service or BacktestService(
            adapter=cast(BacktestMarketDataAdapter, self._adapter),
            registry=self._registry,
        )
        self._memory_budget_bytes = memory_budget_bytes
        self._worker_plan: ResearchWorkerPlan = plan_research_workers(
            workers, memory_budget_bytes=memory_budget_bytes
        )
        # Workers rebuild the pipeline from a database path and always use the
        # default registry, so anything else stays on the in-process path.
        self._parallel_target = (
            parallel.adapter_worker_target(self._adapter)
            if self._registry is FORMULA_REGISTRY
            else None
        )

    def run(
        self,
        config: ConditionResearchConfig,
        progress_callback: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> dict[str, object]:
        self._raise_if_cancelled(cancel_check)
        refs = self._list_stock_refs(config)
        if not refs:
            raise ValueError("所选市场没有可用于研究的本地股票行情")
        plan = self._plan_for(refs, config)
        if self._parallel_target is not None and plan.selected_workers > 1:
            with parallel.research_executor(plan, *self._parallel_target) as executor:
                return self._run(config, refs, progress_callback, cancel_check, executor)
        return self._run(config, refs, progress_callback, cancel_check, None)

    def _run(
        self,
        config: ConditionResearchConfig,
        refs: Sequence[StockRef],
        progress_callback: ProgressCallback | None,
        cancel_check: CancelCheck | None,
        executor: parallel.ResearchExecutor | None,
    ) -> dict[str, object]:
        ctx, calendar_source, rolling_windows = self._build_run_context(
            config, refs, progress_callback, cancel_check, executor
        )
        rolling = len(rolling_windows) > 1
        prepared = self._research_candidates(ctx)
        if not prepared.mined:
            return self._empty_run_result(
                ctx,
                processed=prepared.processed,
                baseline_train=prepared.baseline_train,
                full_period_reports=prepared.full_period_reports,
                sample_totals=prepared.sample_totals,
                ranking=prepared.ranking,
            )
        validation_candidates, validation_baseline = self._run_validation_phase(ctx, prepared.mined)
        validation_baseline_summary = summarize_backtests(validation_baseline)
        results, holdout_ids = self._build_candidate_results(
            ctx,
            prepared.mined,
            validation_candidates=validation_candidates,
            validation_baseline=validation_baseline,
            validation_baseline_summary=validation_baseline_summary,
            buy_samples=prepared.buy_samples,
            sell_samples=prepared.sell_samples,
            trial_context=prepared.trial_context,
        )
        holdout_candidates, full_period_candidates, holdout_baseline = self._run_holdout_phase(
            ctx, prepared.mined, holdout_ids
        )
        self._apply_holdout_metrics(
            ctx,
            results,
            holdout_ids=holdout_ids,
            holdout_candidates=holdout_candidates,
            full_period_candidates=full_period_candidates,
            full_period_reports=prepared.full_period_reports,
            holdout_baseline=holdout_baseline,
        )
        baseline_windows: list[dict[str, object]] = []
        if rolling and not holdout_ids:
            # 没有候选进留出期，逐窗基线没有对照对象，不必再跑 K 轮。
            rolling = False
        if rolling:
            baseline_windows = self._rolling_baseline(
                ctx,
                rolling_windows=rolling_windows,
                mined=prepared.mined,
                holdout_ids=holdout_ids,
                results=results,
            )
        return self._run_result_payload(
            ctx,
            mined=prepared.mined,
            processed=prepared.processed,
            sample_totals=prepared.sample_totals,
            ranking=prepared.ranking,
            trial_context=prepared.trial_context,
            rolling=rolling,
            rolling_windows=rolling_windows,
            holdout_ids=holdout_ids,
            baseline_windows=baseline_windows,
            baseline_train=prepared.baseline_train,
            validation_baseline_summary=validation_baseline_summary,
            full_period_reports=prepared.full_period_reports,
            holdout_baseline=holdout_baseline,
            results=results,
            calendar_source=calendar_source,
        )

    def _build_run_context(
        self,
        config: ConditionResearchConfig,
        refs: Sequence[StockRef],
        progress_callback: ProgressCallback | None,
        cancel_check: CancelCheck | None,
        executor: parallel.ResearchExecutor | None,
    ) -> tuple[_RunContext, str, tuple[DateWindow, ...]]:
        calendar_source, trading_dates = self._trading_calendar_source()
        splits = split_calendar_range(
            config.start_date,
            config.end_date,
            train_ratio=config.train_ratio,
            validation_ratio=config.validation_ratio,
            trading_dates=trading_dates,
        )
        feature_ids = self._feature_ids(config)
        # 滚动复验：留出段再切几段逐个回放。每多一个窗口就多一轮逐股回放，
        # 进度条的总量要跟着涨，否则后半程进度会卡在不动。
        rolling_windows = (
            split_windows(
                splits.holdout.start_date,
                splits.holdout.end_date,
                config.walk_forward_windows,
            )
            if config.walk_forward_windows > 1
            else ()
        )
        work_total = max(1, len(refs) * (3 + len(rolling_windows)))
        self._progress(progress_callback, 0, work_total, "准备训练样本", 0, len(refs))
        ctx = _RunContext(
            config=config,
            refs=refs,
            splits=splits,
            feature_ids=feature_ids,
            fingerprints={},
            failures=Counter(),
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            executor=executor,
            work_total=work_total,
            trading_dates=trading_dates,
        )
        return ctx, calendar_source, tuple(rolling_windows)

    def _research_candidates(self, ctx: _RunContext) -> _PreparedResearch:
        config = ctx.config
        train_reports, full_period_reports, buy_samples, sell_samples, processed = (
            self._run_training_phase(ctx)
        )
        # The ranking advice needs only the signal samples, not the mined
        # candidates, so it is computed first: that lets mining score every
        # candidate under the slot limit the portfolio will actually face.
        self._raise_if_cancelled(ctx.cancel_check)
        self._progress(ctx.progress_callback, len(ctx.refs), ctx.work_total, "挖掘候选条件", 0, 0)
        ranking = self._ranking_assessment(config, buy_samples, ctx.feature_ids)
        ranking_value, rank_order = _resolved_ranking(config, ranking)
        self._raise_if_cancelled(ctx.cancel_check)
        trial_stats: dict[str, int] = {}
        mined = self._mine_candidates(
            config,
            buy_samples,
            sell_samples,
            ranking_value=ranking_value,
            rank_order=rank_order,
            stats=trial_stats,
            cancel_check=ctx.cancel_check,
        )
        trial_context = self._record_trial(
            config,
            fingerprints=ctx.fingerprints,
            tested_conditions=trial_stats.get("tested_conditions", 0),
        )
        return _PreparedResearch(
            mined=mined,
            trial_context=trial_context,
            sample_totals=_sample_totals(buy_samples, sell_samples),
            baseline_train=summarize_backtests(train_reports),
            full_period_reports=full_period_reports,
            buy_samples=buy_samples,
            sell_samples=sell_samples,
            processed=processed,
            ranking=ranking,
        )

    def _trading_calendar_source(self) -> tuple[str, Sequence[date] | None]:
        read_trading_dates = getattr(self._store, "read_completed_trading_dates", None)
        calendar_source = "completed_default_basis_bars"
        if not callable(read_trading_dates):
            read_trading_dates = getattr(self._store, "read_trading_dates", None)
            calendar_source = "observed_bars" if callable(read_trading_dates) else "calendar_days"
        trading_dates = read_trading_dates() if callable(read_trading_dates) else None
        return calendar_source, cast(Sequence[date] | None, trading_dates)

    def _run_training_phase(
        self, ctx: _RunContext
    ) -> tuple[
        list[Mapping[str, object]],
        list[Mapping[str, object]],
        list[MiningSamples],
        list[MiningSamples],
        set[str],
    ]:
        train_reports: list[Mapping[str, object]] = []
        full_period_reports: list[Mapping[str, object]] = []
        buy_samples: list[MiningSamples] = []
        sell_samples: list[MiningSamples] = []
        processed: set[str] = set()
        train_payload = TrainPayload(
            config=ctx.config,
            feature_ids=ctx.feature_ids,
            train_start=ctx.splits.train.start_date,
            train_end=ctx.splits.train.end_date,
        )
        for train_outcome in self._run_phase(
            train_payload,
            ctx.refs,
            _train_task,
            progress_callback=ctx.progress_callback,
            cancel_check=ctx.cancel_check,
            progress_offset=0,
            work_total=ctx.work_total,
            phase_label="挖掘盈利/亏损样本特征",
            executor=ctx.executor,
        ):
            if train_outcome.failure is not None:
                ctx.failures[train_outcome.failure] += 1
                continue
            train_reports.append(cast(Mapping[str, object], train_outcome.train_report))
            full_period_reports.append(cast(Mapping[str, object], train_outcome.full_report))
            ctx.fingerprints[train_outcome.key] = cast(str, train_outcome.fingerprint)
            processed.add(train_outcome.key)
            if train_outcome.buy_samples is not None:
                buy_samples.append(train_outcome.buy_samples)
            if train_outcome.sell_samples is not None:
                sell_samples.append(train_outcome.sell_samples)
        return train_reports, full_period_reports, buy_samples, sell_samples, processed

    def _baseline_reports(
        self,
        ctx: _RunContext,
        *,
        payload: object,
        task: Callable[[StockRef], CandidateWindowOutcome | HoldoutOutcome],
        progress_offset: int,
        phase_label: str,
    ) -> list[Mapping[str, object]]:
        reports: list[Mapping[str, object]] = []
        for outcome in self._run_phase(
            payload,
            ctx.refs,
            task,
            progress_callback=ctx.progress_callback,
            cancel_check=ctx.cancel_check,
            progress_offset=progress_offset,
            work_total=ctx.work_total,
            phase_label=phase_label,
            executor=ctx.executor,
        ):
            if outcome.failure is not None:
                ctx.failures[outcome.failure] += 1
                continue
            reports.append(cast(Mapping[str, object], outcome.baseline))
        return reports

    def _empty_run_result(
        self,
        ctx: _RunContext,
        *,
        processed: set[str],
        baseline_train: Mapping[str, object],
        full_period_reports: Sequence[Mapping[str, object]],
        sample_totals: Mapping[str, Mapping[str, object]],
        ranking: Mapping[str, object],
    ) -> dict[str, object]:
        config = ctx.config
        splits = ctx.splits
        validation_reports = self._baseline_reports(
            ctx,
            payload=CandidateWindowPayload(
                config=config,
                feature_ids=ctx.feature_ids,
                start_date=splits.validation.start_date,
                end_date=splits.validation.end_date,
                fingerprints=dict(ctx.fingerprints),
                candidates=(),
            ),
            task=_candidate_window_task,
            progress_offset=len(ctx.refs),
            phase_label="计算基础规则验证结果",
        )
        holdout_reports = self._baseline_reports(
            ctx,
            payload=HoldoutPayload(
                config=config,
                feature_ids=ctx.feature_ids,
                start_date=splits.holdout.start_date,
                end_date=splits.holdout.end_date,
                fingerprints=dict(ctx.fingerprints),
                candidates=(),
            ),
            task=_holdout_task,
            progress_offset=len(ctx.refs) * 2,
            phase_label="计算基础规则留出结果",
        )
        empty_result = self._empty_result(
            config,
            splits,
            len(ctx.refs),
            processed,
            ctx.feature_ids,
            baseline_train,
            ctx.failures,
            ctx.fingerprints,
            sample_totals,
        )
        baseline_payload = cast(dict[str, object], empty_result["baseline"])
        baseline_payload["validation"] = _without_stock_rows(
            summarize_backtests(validation_reports)
        )
        baseline_payload["full_period"] = summarize_backtests(full_period_reports)
        baseline_payload["holdout"] = summarize_backtests(holdout_reports)
        baseline_payload["windows"] = []
        empty_result["ranking"] = ranking
        return empty_result

    def _run_validation_phase(
        self,
        ctx: _RunContext,
        mined: Sequence[tuple[str, str, MinedCondition]],
    ) -> tuple[dict[str, list[Mapping[str, object]]], list[Mapping[str, object]]]:
        config = ctx.config
        splits = ctx.splits
        validation_candidates: dict[str, list[Mapping[str, object]]] = {
            candidate_id: [] for candidate_id, _, _ in mined
        }
        validation_baseline: list[Mapping[str, object]] = []
        candidate_specs = tuple(
            (candidate_id, side, candidate.condition) for candidate_id, side, candidate in mined
        )
        for validation_outcome in self._run_phase(
            CandidateWindowPayload(
                config=config,
                feature_ids=ctx.feature_ids,
                start_date=splits.validation.start_date,
                end_date=splits.validation.end_date,
                fingerprints=dict(ctx.fingerprints),
                candidates=candidate_specs,
            ),
            ctx.refs,
            _candidate_window_task,
            progress_callback=ctx.progress_callback,
            cancel_check=ctx.cancel_check,
            progress_offset=len(ctx.refs),
            work_total=ctx.work_total,
            phase_label="验证候选条件",
            executor=ctx.executor,
        ):
            if validation_outcome.failure is not None:
                ctx.failures[validation_outcome.failure] += 1
                continue
            validation_baseline.append(cast(Mapping[str, object], validation_outcome.baseline))
            for candidate_id, report in validation_outcome.candidates:
                validation_candidates[candidate_id].append(report)
        return validation_candidates, validation_baseline

    def _build_candidate_results(
        self,
        ctx: _RunContext,
        mined: Sequence[tuple[str, str, MinedCondition]],
        *,
        validation_candidates: Mapping[str, list[Mapping[str, object]]],
        validation_baseline: list[Mapping[str, object]],
        validation_baseline_summary: Mapping[str, object],
        buy_samples: Sequence[MiningSamples],
        sell_samples: Sequence[MiningSamples],
        trial_context: Mapping[str, object],
    ) -> tuple[list[dict[str, object]], set[str]]:
        config = ctx.config
        results: list[dict[str, object]] = []
        for candidate_id, side, candidate in mined:
            self._raise_if_cancelled(ctx.cancel_check)
            summary = summarize_backtests(
                validation_candidates[candidate_id],
                baseline_reports=validation_baseline,
            )
            mining_payload = _mining_dict(
                candidate,
                trial_count=cast(int, trial_context["trial_count"]),
                quantile=config.significance_quantile,
            )
            # 参数敏感性在挖掘样本（寻优期）上重算邻域，所以每个候选都能算，
            # 不需要等它进留出期。口径与 mining_payload 同源，可逐个数字核对。
            sensitivity_payload = sensitivity_dict(
                build_sensitivity_for_samples(
                    candidate.condition,
                    buy_samples if side == "buy" else sell_samples,
                    min_support=config.min_trades,
                )
            )
            raw_significant = mining_payload["significant"]
            reasons = candidate_constraint_failures(
                summary,
                validation_baseline_summary,
                min_trades=config.min_trades,
                min_instruments=config.min_instruments,
                significant=raw_significant if isinstance(raw_significant, bool) else None,
            )
            performance_warnings = candidate_performance_warnings(
                summary,
                validation_baseline_summary,
            )
            results.append(
                {
                    "candidate_id": candidate_id,
                    "side": side,
                    "condition": _condition_dict(candidate.condition),
                    "mining": mining_payload,
                    # 邻域曲线：阈值往两边挪一点，优势还在不在。
                    "sensitivity": sensitivity_payload,
                    "validation": _without_stock_rows(summary),
                    "passed_constraints": not reasons,
                    "constraint_failures": list(reasons),
                    "performance_warnings": list(performance_warnings),
                    "validation_objective_score": None,
                    "full_period": None,
                    "holdout": None,
                    "windows": [],
                    "consistency": None,
                }
            )
        assign_validation_objective_scores(results)
        results.sort(
            key=lambda item: (
                not bool(item.get("passed_constraints")),
                *_candidate_evidence_key(item),
            )
        )
        holdout_ids = _select_holdout_candidates(results, config.holdout_candidates)
        return results, holdout_ids

    def _run_holdout_phase(
        self,
        ctx: _RunContext,
        mined: Sequence[tuple[str, str, MinedCondition]],
        holdout_ids: set[str],
    ) -> tuple[
        dict[str, list[Mapping[str, object]]],
        dict[str, list[Mapping[str, object]]],
        list[Mapping[str, object]],
    ]:
        config = ctx.config
        splits = ctx.splits
        holdout_candidates: dict[str, list[Mapping[str, object]]] = {
            candidate_id: [] for candidate_id in holdout_ids
        }
        full_period_candidates: dict[str, list[Mapping[str, object]]] = {
            candidate_id: [] for candidate_id in holdout_ids
        }
        holdout_baseline: list[Mapping[str, object]] = []
        holdout_specs = tuple(
            (candidate_id, side, candidate.condition)
            for candidate_id, side, candidate in mined
            if candidate_id in holdout_ids
        )
        for holdout_outcome in self._run_phase(
            HoldoutPayload(
                config=config,
                feature_ids=ctx.feature_ids,
                start_date=splits.holdout.start_date,
                end_date=splits.holdout.end_date,
                fingerprints=dict(ctx.fingerprints),
                candidates=holdout_specs,
            ),
            ctx.refs,
            _holdout_task,
            progress_callback=ctx.progress_callback,
            cancel_check=ctx.cancel_check,
            progress_offset=len(ctx.refs) * 2,
            work_total=ctx.work_total,
            phase_label="复验最终留出期",
            executor=ctx.executor,
        ):
            if holdout_outcome.failure is not None:
                ctx.failures[holdout_outcome.failure] += 1
                continue
            holdout_baseline.append(cast(Mapping[str, object], holdout_outcome.baseline))
            for candidate_id, report in holdout_outcome.holdout:
                holdout_candidates[candidate_id].append(report)
            for candidate_id, report in holdout_outcome.full_period:
                full_period_candidates[candidate_id].append(report)
        return holdout_candidates, full_period_candidates, holdout_baseline

    def _apply_holdout_metrics(
        self,
        ctx: _RunContext,
        results: list[dict[str, object]],
        *,
        holdout_ids: set[str],
        holdout_candidates: Mapping[str, list[Mapping[str, object]]],
        full_period_candidates: Mapping[str, list[Mapping[str, object]]],
        full_period_reports: Sequence[Mapping[str, object]],
        holdout_baseline: list[Mapping[str, object]],
    ) -> None:
        config = ctx.config
        splits = ctx.splits
        baseline_holdout_summary = summarize_backtests(holdout_baseline)
        for result in results:
            candidate_id = cast(str, result["candidate_id"])
            if candidate_id in holdout_ids:
                result["full_period"] = summarize_backtests(
                    full_period_candidates[candidate_id],
                    baseline_reports=full_period_reports,
                )
                result["holdout"] = summarize_backtests(
                    holdout_candidates[candidate_id],
                    baseline_reports=holdout_baseline,
                )
                result["holdout_evaluation"] = _holdout_evaluation(
                    cast(Mapping[str, object], result["holdout"]),
                    baseline_holdout_summary,
                    trading_day_count=(
                        sum(
                            splits.holdout.start_date <= day <= splits.holdout.end_date
                            for day in ctx.trading_dates
                        )
                        if ctx.trading_dates is not None
                        else None
                    ),
                    min_trades=config.min_trades,
                    min_instruments=config.min_instruments,
                )

    def _rolling_baseline(
        self,
        ctx: _RunContext,
        *,
        rolling_windows: Sequence[DateWindow],
        mined: Sequence[tuple[str, str, MinedCondition]],
        holdout_ids: set[str],
        results: Sequence[dict[str, object]],
    ) -> list[dict[str, object]]:
        holdout_specs = tuple(
            (candidate_id, side, candidate.condition)
            for candidate_id, side, candidate in mined
            if candidate_id in holdout_ids
        )
        return self._rolling_windows(
            ctx.config,
            rolling_windows,
            refs=ctx.refs,
            feature_ids=ctx.feature_ids,
            fingerprints=ctx.fingerprints,
            holdout_ids=holdout_ids,
            holdout_specs=holdout_specs,
            results=results,
            failures=ctx.failures,
            progress_callback=ctx.progress_callback,
            cancel_check=ctx.cancel_check,
            executor=ctx.executor,
            work_total=ctx.work_total,
        )

    def _run_result_payload(
        self,
        ctx: _RunContext,
        *,
        mined: Sequence[tuple[str, str, MinedCondition]],
        processed: set[str],
        sample_totals: Mapping[str, Mapping[str, object]],
        ranking: Mapping[str, object],
        trial_context: Mapping[str, object],
        rolling: bool,
        rolling_windows: Sequence[DateWindow],
        holdout_ids: set[str],
        baseline_windows: list[dict[str, object]],
        baseline_train: Mapping[str, object],
        validation_baseline_summary: Mapping[str, object],
        full_period_reports: Sequence[Mapping[str, object]],
        holdout_baseline: list[Mapping[str, object]],
        results: list[dict[str, object]],
        calendar_source: str,
    ) -> dict[str, object]:
        config = ctx.config
        splits = ctx.splits
        return {
            "universe": config.universe,
            "start_date": config.start_date.isoformat(),
            "end_date": config.end_date.isoformat(),
            "search_sides": config.search_sides,
            "data_fingerprint": _combined_fingerprint(ctx.fingerprints),
            "feature_count": len(ctx.feature_ids),
            "min_trades": config.min_trades,
            "min_instruments": config.min_instruments,
            # 同义条件合并：门槛 + 本次一共合并掉多少条。合并是"换了别条进榜"
            # 不是"少给几条"，所以数量要能被用户看见。
            "duplicate_correlation": config.duplicate_correlation,
            "merged_duplicate_count": sum(len(candidate.duplicates) for _, _, candidate in mined),
            "sample_totals": sample_totals,
            "disclosure": _disclosure(config.universe, len(ctx.refs), len(processed)),
            "total_candidates": len(ctx.refs),
            "processed": len(processed),
            "skipped": max(0, len(ctx.refs) - len(processed)),
            "errors": sum(ctx.failures.values()),
            "failure_reasons": dict(ctx.failures),
            "splits": _splits_dict(splits),
            "split_calendar_source": calendar_source,
            "baseline": {
                "train": _without_stock_rows(baseline_train),
                "validation": _without_stock_rows(validation_baseline_summary),
                "full_period": summarize_backtests(full_period_reports),
                "holdout": summarize_backtests(holdout_baseline),
                "windows": baseline_windows,
            },
            "rolling": {
                "enabled": rolling,
                "requested": config.walk_forward_windows,
                "used": len(rolling_windows) if rolling else 1,
                "note": _rolling_note(
                    config.walk_forward_windows,
                    used=len(rolling_windows),
                    holdout=splits.holdout,
                    has_candidates=bool(holdout_ids),
                ),
            },
            "candidates": results,
            "ranking": ranking,
            # 累计试验记账：跑过多少轮独立数据、本次挖了多少条件、判定有没有被校正。
            "trials": trial_context,
            "algorithm": {
                "mining": "contrastive_threshold_and_pairwise_rules",
                "search": "single_condition_then_full_stock_replay",
                "holdout_candidates_per_side": config.holdout_candidates,
            },
        }


_COMPACT_TRADE_KEYS = ("direction", "pnl", "cost_basis", "rejected")


__all__ = ["ConditionResearchService", "candidate_constraint_failures"]
