"""Orchestration between candidate search and the local portfolio backtester."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import multiprocessing
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from typing import cast

from aquest.indicators.cache import IndicatorCache
from aquest.market_data.adapter import MarketDataAdapter, StoreMarketDataAdapter
from aquest.market_data.models import InstrumentBoard, InstrumentType
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.screening.jobs import TaskCancelledError

from .candidates import build_random_candidate
from .catalog import default_indicator_catalog
from .discovery_evaluation import (
    _RISK_PARAMETER_FIELDS as _RISK_PARAMETER_FIELDS,
)
from .discovery_evaluation import (
    PortfolioServiceLike as PortfolioServiceLike,
)
from .discovery_evaluation import (
    _DiscoveryEvaluationMixin,
)
from .discovery_support import (
    _executed_orders as _executed_orders,
)
from .discovery_support import (
    _expose_training_metrics as _expose_training_metrics,
)
from .discovery_support import (
    _fallback_enabled as _fallback_enabled,
)
from .discovery_support import (
    _fidelity_end as _fidelity_end,
)
from .discovery_support import (
    _find_parent_candidate as _find_parent_candidate,
)
from .discovery_support import (
    _number as _number,
)
from .discovery_support import (
    _package_version as _package_version,
)
from .discovery_support import (
    _partial_candidates as _partial_candidates,
)
from .discovery_support import (
    _progress_metadata as _progress_metadata,
)
from .discovery_support import (
    _progress_plan as _progress_plan,
)
from .discovery_support import (
    _stage_duration as _stage_duration,
)
from .discovery_support import (
    _string_tuple as _string_tuple,
)
from .discovery_support import (
    _turnover as _turnover,
)
from .discovery_support import (
    _validate_expected_fingerprint as _validate_expected_fingerprint,
)
from .discovery_worker import (
    _evaluate_candidate_process as _evaluate_candidate_process,
)
from .discovery_worker import (
    _init_discovery_worker as _init_discovery_worker,
)
from .discovery_worker import (
    _RiskEvaluationPool as _RiskEvaluationPool,
)
from .evaluation import run_validation_pipeline
from .evaluation_budget import EvaluationWorkerBudget
from .fingerprints import trade_fingerprint as trade_fingerprint
from .models import DiscoveryRequest, StrategyCandidate
from .refinement import (
    RefinementRadius,
    build_refined_candidate,
    candidate_from_payload,
    discovery_request_from_dict,
)
from .replay import ReplayLeaderboard
from .replay_service import ReplayProgressCallback, StrategyReplayService
from .resources import (
    resolve_discovery_workers,
    validate_discovery_workers,
)
from .search import BatchEvaluator, HybridSearchEngine, SearchResult
from .snapshot import (
    DiscoverySnapshot,
    DiscoverySnapshotCache,
    _request_refs,
    build_discovery_snapshot,
)

ProgressCallback = Callable[[int, int, str, Mapping[str, object]], None]


@dataclass
class _DiscoveryRunState:
    """一次策略发现运行的可变进度与指纹状态。"""

    request: DiscoveryRequest
    started: float
    snapshot_build_seconds: float
    snapshot_metadata: Mapping[str, object]
    expected_data_fingerprint: str | None
    progress_callback: ProgressCallback | None
    progress_plan: tuple[tuple[str, ...], dict[str, int], int]
    fingerprint_holder: list[str]
    best_metrics: dict[str, float | None]
    best_executed_orders: list[float | None]
    fidelity_checkpoints: dict[str, Mapping[str, object]]
    checkpoint_metrics: dict[str, int]
    evaluation_executor: ProcessPoolExecutor | None


class StrategyDiscoveryService(_DiscoveryEvaluationMixin):
    """Run bounded strategy discovery against local market data."""

    def __init__(
        self,
        *,
        portfolio_service: PortfolioServiceLike | None = None,
        store: MarketDataStore | None = None,
        market_data_adapter: MarketDataAdapter | None = None,
        discovery_snapshot: DiscoverySnapshot | None = None,
        evaluation_workers: int | None = None,
        persist_indicator_cache: bool = True,
        discovery_snapshot_cache: DiscoverySnapshotCache | None = None,
        evaluation_worker_budget: EvaluationWorkerBudget | None = None,
    ) -> None:
        selected_store = store or MarketDataStore()
        selected_market_adapter = market_data_adapter or getattr(
            portfolio_service, "_adapter", None
        )
        if selected_market_adapter is None:
            selected_market_adapter = StoreMarketDataAdapter(selected_store)
        self._market_data_adapter = cast(MarketDataAdapter, selected_market_adapter)
        self._portfolio_service = portfolio_service or PortfolioBacktestService(
            adapter=self._market_data_adapter,
            indicator_cache=IndicatorCache(selected_store),
        )
        self._store = selected_store
        self._discovery_snapshot = discovery_snapshot
        self._risk_config_template: tuple[bytes, PortfolioBacktestConfig] | None = None
        self._persist_indicator_cache = persist_indicator_cache
        self._discovery_snapshot_cache = discovery_snapshot_cache
        self._evaluation_worker_budget = evaluation_worker_budget
        self._risk_evaluation_pool: ContextVar[_RiskEvaluationPool | None] = ContextVar(
            "risk_evaluation_pool", default=None
        )
        self._evaluation_workers = validate_discovery_workers(
            resolve_discovery_workers() if evaluation_workers is None else evaluation_workers
        )
        self._parallel_enabled = isinstance(
            self._portfolio_service, PortfolioBacktestService
        ) and all(
            callable(getattr(self._market_data_adapter, name, None))
            for name in ("read_many_stocks", "count_many_stocks")
        )
        self._replay_service = StrategyReplayService(
            portfolio_service=self._portfolio_service,
            store=self._store,
            market_data_adapter=self._market_data_adapter,
            evaluation_workers=self._evaluation_workers,
            persist_indicator_cache=persist_indicator_cache,
        )

    def capabilities(self) -> dict[str, object]:
        catalog = default_indicator_catalog()
        optuna_available = importlib.util.find_spec("optuna") is not None
        lightgbm_available = importlib.util.find_spec("lightgbm") is not None
        fallback_enabled = _fallback_enabled()
        ml_available = optuna_available and lightgbm_available
        return {
            "enabled": ml_available or fallback_enabled,
            "strategy_type": "portfolio",
            "frequency": "daily",
            "evaluation_mode": "process_pool" if self._parallel_enabled else "serial",
            "evaluation_workers": (self._evaluation_workers if self._parallel_enabled else 1),
            "data_snapshot": "shared_memmap" if self._parallel_enabled else "none",
            "indicator_count": len(catalog.values),
            "signal_count": len(catalog.signal_ids),
            "indicators": [
                {
                    "id": item.id,
                    "display_name": item.display_name,
                    "rankable": item.rankable,
                }
                for item in catalog.values
            ],
            "signals": [
                {
                    "id": item.id,
                    "display_name": item.display_name,
                    "description": item.description,
                }
                for item in catalog.signals
            ],
            "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "cross_up", "cross_down"],
            "optuna_available": optuna_available,
            "lightgbm_available": lightgbm_available,
            "fallback_enabled": fallback_enabled,
            "algorithm": (
                "optuna_tpe_lightgbm_surrogate"
                if ml_available
                else "seeded_random_fallback"
                if fallback_enabled
                else "docker_dependencies_required"
            ),
            "versions": {
                "optuna": _package_version("optuna"),
                "lightgbm": _package_version("lightgbm"),
            },
        }

    def replay(
        self,
        experiment: Mapping[str, object],
        leaderboard: ReplayLeaderboard,
        *,
        progress_callback: ReplayProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Replay one leaderboard against the latest completed local history."""

        if leaderboard not in {"sharpe", "return"}:
            raise ValueError("策略复核榜单类型无效")
        return self._replay_service.run(
            experiment,
            leaderboard,
            progress_callback=progress_callback,
            abort_check=abort_check,
        )

    def _snapshot_progress_reporter(
        self,
        progress_callback: ProgressCallback | None,
        request: DiscoveryRequest,
        started: float,
    ) -> Callable[[int, int], None] | None:
        """构造快照准备阶段的进度回调。"""

        if progress_callback is None:
            return None
        estimated_total = _progress_plan(request)[2]

        def report_snapshot_progress(current: int, total: int) -> None:
            progress_callback(
                current,
                total,
                "preparing_snapshot",
                {
                    "overall_progress": 0.0,
                    "phase_current": current,
                    "phase_total": total,
                    "phase_label": "准备行情和指标快照",
                    "estimated_total_evaluations": estimated_total,
                    "completed_work_units": 0.0,
                    "elapsed_seconds": max(0.0, time.monotonic() - started),
                    "throughput_per_second": 0.0,
                    "estimated_seconds_remaining": None,
                },
            )

        report_snapshot_progress(0, 1)
        return report_snapshot_progress

    def _report_snapshot_ready(
        self,
        progress_callback: ProgressCallback | None,
        request: DiscoveryRequest,
        *,
        started: float,
        snapshot_build_seconds: float,
        snapshot_metadata: Mapping[str, object],
    ) -> None:
        """快照准备完成后上报一次就绪进度。"""

        if progress_callback is None:
            return
        progress_callback(
            1,
            1,
            "snapshot_ready",
            {
                "overall_progress": 0.0,
                "phase_current": 1,
                "phase_total": 1,
                "phase_label": (
                    "快照已准备，等待可用计算资源"
                    if self._evaluation_worker_budget is not None
                    else "快照已准备，开始寻优"
                ),
                "estimated_total_evaluations": _progress_plan(request)[2],
                "completed_work_units": 0.0,
                "elapsed_seconds": max(0.0, time.monotonic() - started),
                "throughput_per_second": 0.0,
                "estimated_seconds_remaining": None,
                "snapshot_build_seconds": snapshot_build_seconds,
                "snapshot_cache_hit": snapshot_metadata.get("snapshot_cache_hit", False),
            },
        )

    def _run_with_snapshot(
        self,
        request: DiscoveryRequest,
        *,
        progress_callback: ProgressCallback | None,
        abort_check: Callable[[], bool] | None,
        started: float,
        pool: _RiskEvaluationPool | None,
        candidate_builder: Callable[[DiscoveryRequest, object], StrategyCandidate],
        result_metadata: Mapping[str, object] | None,
        expected_data_fingerprint: str | None,
    ) -> dict[str, object]:
        """并行模式下构建行情快照并在快照内执行搜索。"""

        report_snapshot_progress = self._snapshot_progress_reporter(
            progress_callback, request, started
        )
        snapshot_started = time.monotonic()
        with build_discovery_snapshot(
            self._store,
            request,
            adapter=self._market_data_adapter,
            progress_callback=report_snapshot_progress,
            abort_check=abort_check,
            persist_indicator_cache=self._persist_indicator_cache,
            cache=self._discovery_snapshot_cache,
            before_snapshot_replace=pool.close if pool is not None else None,
        ) as snapshot:
            snapshot_build_seconds = max(0.0, time.monotonic() - snapshot_started)
            snapshot_metadata = dict(snapshot.build_metadata)
            self._report_snapshot_ready(
                progress_callback,
                request,
                started=started,
                snapshot_build_seconds=snapshot_build_seconds,
                snapshot_metadata=snapshot_metadata,
            )
            with self._snapshot_evaluation_executor(
                str(snapshot.root), pool, abort_check=abort_check
            ) as evaluation_executor:
                return self._run_impl(
                    request,
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                    evaluation_executor=evaluation_executor,
                    started=started,
                    snapshot_build_seconds=snapshot_build_seconds,
                    snapshot_metadata=snapshot_metadata,
                    candidate_builder=candidate_builder,
                    result_metadata=result_metadata,
                    expected_data_fingerprint=expected_data_fingerprint,
                )

    @staticmethod
    def _apply_risk_only_metadata(result: dict[str, object], request: DiscoveryRequest) -> None:
        """风控寻优结果补充模式标记、配置指纹与训练指标。"""

        result["mode"] = "risk_optimization"
        result["configuration_fingerprint"] = hashlib.sha256(
            json.dumps(
                dict(request.base_config),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        _expose_training_metrics(result)

    def run(
        self,
        request: DiscoveryRequest,
        *,
        progress_callback: ProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
        candidate_builder: Callable[
            [DiscoveryRequest, object], StrategyCandidate
        ] = build_random_candidate,
        result_metadata: Mapping[str, object] | None = None,
        expected_data_fingerprint: str | None = None,
    ) -> dict[str, object]:
        started = time.monotonic()
        snapshot_metadata: Mapping[str, object] = {}
        pool = self._risk_evaluation_pool.get() if request.candidate_mode == "risk_only" else None
        if self._parallel_enabled:
            self._assert_local_data(request)
            result = self._run_with_snapshot(
                request,
                progress_callback=progress_callback,
                abort_check=abort_check,
                started=started,
                pool=pool,
                candidate_builder=candidate_builder,
                result_metadata=result_metadata,
                expected_data_fingerprint=expected_data_fingerprint,
            )
        else:
            with self._evaluation_executor() as evaluation_executor:
                result = self._run_impl(
                    request,
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                    evaluation_executor=evaluation_executor,
                    started=started,
                    snapshot_metadata=snapshot_metadata,
                    candidate_builder=candidate_builder,
                    result_metadata=result_metadata,
                    expected_data_fingerprint=expected_data_fingerprint,
                )
        if request.candidate_mode == "risk_only":
            self._apply_risk_only_metadata(result, request)
        return result

    def refine(
        self,
        experiment: Mapping[str, object],
        parent_candidate_hash: str,
        *,
        max_trials: int | None = None,
        seed: int | None = None,
        radius: RefinementRadius = "medium",
        progress_callback: ProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Search a bounded neighborhood around one stored parent candidate."""

        raw_request = experiment.get("request")
        if not isinstance(raw_request, Mapping):
            raise ValueError("父实验请求内容无效")
        discovery_request = discovery_request_from_dict(raw_request)
        parent = _find_parent_candidate(experiment, parent_candidate_hash)
        parent_candidate = candidate_from_payload(parent, base_config=discovery_request.base_config)
        resolved_request = replace(
            discovery_request,
            required_buy_conditions=(),
            required_sell_conditions=(),
            max_trials=max_trials or discovery_request.max_trials,
            seed=discovery_request.seed if seed is None else seed,
        )
        source_fingerprint = str(experiment.get("data_fingerprint") or "")

        def builder(request: DiscoveryRequest, rng: object) -> StrategyCandidate:
            return build_refined_candidate(parent_candidate, request, rng, radius=radius)

        result = self.run(
            resolved_request,
            progress_callback=progress_callback,
            abort_check=abort_check,
            candidate_builder=builder,
            result_metadata={
                "mode": "refinement",
                "refinement": {
                    "parent_history_id": str(
                        experiment.get("history_id") or experiment.get("experiment_id") or ""
                    ),
                    "parent_candidate_hash": parent_candidate_hash,
                    "refinement_radius": radius,
                    "parent_candidate": parent_candidate.to_dict(),
                    "parent_metrics": (
                        dict(parent_metrics)
                        if isinstance(parent_metrics := parent.get("metrics"), Mapping)
                        else {}
                    ),
                },
            },
        )
        request_payload = result.get("request")
        refinement_payload = result.get("refinement")
        if isinstance(request_payload, dict) and isinstance(refinement_payload, Mapping):
            request_payload["mode"] = "refinement"
            request_payload["refinement"] = {
                "parent_history_id": refinement_payload.get("parent_history_id"),
                "parent_candidate_hash": refinement_payload.get("parent_candidate_hash"),
                "refinement_radius": refinement_payload.get("refinement_radius"),
            }
        refinement = result.get("refinement")
        if isinstance(refinement, dict):
            refinement["parent_data_fingerprint"] = source_fingerprint
            current_fingerprint = str(result.get("data_fingerprint") or "")
            refinement["data_changed"] = bool(
                source_fingerprint
                and current_fingerprint
                and source_fingerprint != current_fingerprint
            )
        return result

    @contextmanager
    def reuse_risk_evaluation_pool(self) -> Iterator[None]:
        """Keep a pool only for the risk searches of the current stock."""
        if not self._parallel_enabled or self._discovery_snapshot_cache is None:
            yield
            return
        pool = _RiskEvaluationPool(self._evaluation_workers)
        token = self._risk_evaluation_pool.set(pool)
        try:
            yield
        finally:
            self._risk_evaluation_pool.reset(token)
            pool.close()

    @contextmanager
    def _snapshot_evaluation_executor(
        self,
        snapshot_path: str,
        pool: _RiskEvaluationPool | None,
        *,
        abort_check: Callable[[], bool] | None,
    ) -> Iterator[ProcessPoolExecutor | None]:
        if pool is None:
            with self._evaluation_executor(snapshot_path, abort_check=abort_check) as executor:
                yield executor
            return

        budget = self._evaluation_worker_budget
        if pool.snapshot_path != snapshot_path or (
            budget is not None
            and pool.executor is not None
            and not budget.can_reuse_lease(self._evaluation_workers, pool.requested_workers)
        ):
            pool.close()
        try:
            if abort_check is not None and abort_check():
                raise TaskCancelledError("策略实验已取消")
            if pool.executor is None:
                pool.executor = pool.resources.enter_context(
                    self._evaluation_executor(snapshot_path, abort_check=abort_check)
                )
                pool.snapshot_path = snapshot_path
            yield pool.executor
        except BaseException:
            pool.close()
            raise
        if budget is not None and not budget.can_reuse_lease(
            self._evaluation_workers, pool.requested_workers
        ):
            pool.close()

    @contextmanager
    def _evaluation_executor(
        self, snapshot_path: str | None = None, *, abort_check: Callable[[], bool] | None = None
    ) -> Iterator[ProcessPoolExecutor | None]:
        if not self._parallel_enabled:
            yield None
            return
        requested = self._evaluation_workers
        lease = (
            self._evaluation_worker_budget.lease(requested, abort_check)
            if self._evaluation_worker_budget is not None
            else nullcontext(requested)
        )
        with lease as workers:
            self._evaluation_workers = workers
            try:
                database_path = str(self._store.database_path)
                executor = ProcessPoolExecutor(
                    max_workers=self._evaluation_workers,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=_init_discovery_worker,
                    initargs=(database_path, snapshot_path),
                )
                try:
                    yield executor
                finally:
                    executor.shutdown(wait=True, cancel_futures=True)
            finally:
                self._evaluation_workers = requested

    def _assert_local_data(self, request: DiscoveryRequest) -> None:
        base = request.base_config
        universe = str(base.get("universe") or "all")
        universe_file_value = base.get("universe_file")
        universe_file = str(universe_file_value) if universe_file_value else None
        instrument_types = cast(
            tuple[InstrumentType, ...] | None,
            _string_tuple(base.get("instrument_types")),
        )
        boards = cast(
            tuple[InstrumentBoard, ...] | None,
            _string_tuple(base.get("boards")),
        )
        refs = _request_refs(
            self._market_data_adapter,
            base,
            universe=universe,
            universe_file=universe_file,
            instrument_types=instrument_types,
            boards=boards,
        )
        if not refs:
            raise ValueError("行情数据库没有可用日线，请先同步行情")

    def _run_impl(
        self,
        request: DiscoveryRequest,
        *,
        progress_callback: ProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
        evaluation_executor: ProcessPoolExecutor | None = None,
        started: float | None = None,
        snapshot_build_seconds: float = 0.0,
        snapshot_metadata: Mapping[str, object] | None = None,
        candidate_builder: Callable[
            [DiscoveryRequest, object], StrategyCandidate
        ] = build_random_candidate,
        result_metadata: Mapping[str, object] | None = None,
        expected_data_fingerprint: str | None = None,
    ) -> dict[str, object]:
        state = _DiscoveryRunState(
            request=request,
            started=time.monotonic() if started is None else started,
            snapshot_build_seconds=snapshot_build_seconds,
            snapshot_metadata=snapshot_metadata or {},
            expected_data_fingerprint=expected_data_fingerprint,
            progress_callback=progress_callback,
            progress_plan=_progress_plan(request),
            fingerprint_holder=[""],
            best_metrics={"sharpe": None, "annual_return": None},
            # 本组观察到的最多成交笔数。零成交候选的年化与夏普都是 0.0（一条纯现金曲线），只看
            # 那两个指标会把「什么都没买进去」显示成「收益 0.00% 的有效结果」。
            best_executed_orders=[None],
            fidelity_checkpoints={},
            checkpoint_metrics={"captured": 0, "resume_attempts": 0, "fallbacks": 0},
            evaluation_executor=evaluation_executor,
        )
        batch_evaluator = self._build_batch_evaluator(state)
        search_result = HybridSearchEngine().search(
            request,
            candidate_builder=candidate_builder,
            evaluator=partial(self._evaluate_with_fingerprint, state),
            batch_evaluator=batch_evaluator,
            fidelity_evaluator=(
                partial(self._evaluate_fidelity, state) if request.multifidelity_enabled else None
            ),
            checkpoint_retention_callback=(
                partial(self._retain_candidate_checkpoints, state)
                if request.multifidelity_enabled
                else None
            ),
            batch_size=self._evaluation_workers if batch_evaluator is not None else 1,
            evaluation_workers=(self._evaluation_workers if batch_evaluator is not None else 1),
            evaluation_mode="process_pool" if batch_evaluator is not None else "serial",
            max_trials=request.max_trials,
            seed=request.seed,
            validation_limit=request.validation_candidates,
            holdout_limit=request.holdout_candidates,
            convergence_enabled=request.convergence_enabled,
            progress_callback=partial(self._report_progress, state),
            abort_check=abort_check,
        )
        # High-fidelity checkpoints are only needed while search promotes
        # candidates. Validation and holdout evaluate from their own date ranges.
        state.fidelity_checkpoints.clear()
        if abort_check is not None and abort_check():
            raise TaskCancelledError("策略实验已取消")
        if not search_result.results_by_sharpe and not search_result.results_by_return:
            if (
                search_result.search_metadata.get("stop_reason") == "timeout"
                and search_result.partial_by_sharpe
            ):
                return self._partial_timeout_result(state, search_result)
            raise ValueError("没有找到满足约束的策略候选")
        discovery = run_validation_pipeline(
            search_result,
            request,
            partial(self._evaluate_with_fingerprint, state),
            progress_callback=partial(self._report_progress, state),
            abort_check=abort_check,
            batch_evaluator=batch_evaluator,
            batch_size=self._evaluation_workers if batch_evaluator is not None else 1,
        )
        return self._finalize_result(state, search_result, discovery.to_dict(), result_metadata)

    def _observe_metrics(
        self,
        state: _DiscoveryRunState,
        metrics: Mapping[str, object],
        split: str,
    ) -> None:
        if split not in {"search", "validation", "holdout"}:
            return
        executed = _executed_orders(metrics)
        if executed is not None:
            observed = state.best_executed_orders[0]
            if observed is None or executed > observed:
                state.best_executed_orders[0] = executed
        for key in state.best_metrics:
            try:
                raw = metrics.get(key, float("nan"))
                value = float(raw) if isinstance(raw, (int, float)) else float(str(raw))
            except (TypeError, ValueError):
                continue
            if not value == value:
                continue
            current = state.best_metrics[key]
            if current is None or value > current:
                state.best_metrics[key] = value

    def _report_progress(
        self,
        state: _DiscoveryRunState,
        current: int,
        total: int,
        stage: str,
    ) -> None:
        if state.progress_callback is None:
            return
        metadata = _progress_metadata(
            current,
            total,
            stage,
            state.progress_plan,
            state.started,
        )
        metadata.update(
            {
                "best_sharpe": state.best_metrics["sharpe"],
                "best_return": state.best_metrics["annual_return"],
                "best_orders": state.best_executed_orders[0],
            }
        )
        state.progress_callback(current, total, stage, metadata)

    def _evaluate_with_fingerprint(
        self,
        state: _DiscoveryRunState,
        candidate: StrategyCandidate,
        split: str,
    ) -> Mapping[str, object]:
        metrics = self._evaluate_candidate(
            candidate,
            state.request,
            split,
            data_fingerprint_holder=state.fingerprint_holder,
        )
        _validate_expected_fingerprint(metrics, state.expected_data_fingerprint)
        self._observe_metrics(state, metrics, split)
        return metrics

    def _prepare_fidelity_metrics(
        self,
        state: _DiscoveryRunState,
        candidate: StrategyCandidate,
        metrics: Mapping[str, object],
    ) -> dict[str, object]:
        sanitized = dict(metrics)
        raw_checkpoint = sanitized.pop("_simulation_checkpoint", None)
        if isinstance(raw_checkpoint, Mapping):
            state.fidelity_checkpoints[candidate.candidate_hash] = dict(raw_checkpoint)
            state.checkpoint_metrics["captured"] += 1
        if sanitized.pop("_checkpoint_resume_attempted", False) is True:
            state.checkpoint_metrics["resume_attempts"] += 1
        if sanitized.pop("_checkpoint_fallback", False) is True:
            state.checkpoint_metrics["fallbacks"] += 1
        return sanitized

    def _evaluate_fidelity(
        self,
        state: _DiscoveryRunState,
        candidate: StrategyCandidate,
        fidelity: str,
    ) -> Mapping[str, object]:
        metrics = self._evaluate_candidate(
            candidate,
            state.request,
            "search",
            fidelity=fidelity,
            checkpoint=(
                state.fidelity_checkpoints.get(candidate.candidate_hash)
                if fidelity in {"medium", "full"}
                else None
            ),
            data_fingerprint_holder=state.fingerprint_holder,
        )
        metrics = self._prepare_fidelity_metrics(state, candidate, metrics)
        _validate_expected_fingerprint(metrics, state.expected_data_fingerprint)
        self._observe_metrics(state, metrics, "search")
        return metrics

    def _retain_candidate_checkpoints(
        self,
        state: _DiscoveryRunState,
        candidates: Sequence[StrategyCandidate],
    ) -> None:
        retained_hashes = {candidate.candidate_hash for candidate in candidates}
        for candidate_hash in tuple(state.fidelity_checkpoints):
            if candidate_hash not in retained_hashes:
                state.fidelity_checkpoints.pop(candidate_hash, None)

    def _build_batch_evaluator(self, state: _DiscoveryRunState) -> BatchEvaluator | None:
        if state.evaluation_executor is None:
            return None
        return partial(self._evaluate_batch, state, str(self._store.database_path))

    def _evaluate_batch(
        self,
        state: _DiscoveryRunState,
        database_path: str,
        candidates: Sequence[StrategyCandidate],
        stage: str,
    ) -> Sequence[Mapping[str, object]]:
        executor = state.evaluation_executor
        if executor is None:
            raise RuntimeError("策略实验评估进程池未启动")
        fidelity = stage if stage in {"coarse", "medium", "full"} else None
        jobs = [
            (
                candidate,
                state.request,
                stage,
                fidelity,
                database_path,
                state.fidelity_checkpoints.get(candidate.candidate_hash)
                if fidelity in {"medium", "full"}
                else None,
            )
            for candidate in candidates
        ]
        try:
            metrics = list(executor.map(_evaluate_candidate_process, jobs, chunksize=1))
        except (BrokenProcessPool, OSError) as exc:
            raise RuntimeError(
                f"策略实验的 {self._evaluation_workers} 个评估进程启动失败，"
                "请检查 Docker 运行时和行情数据库权限"
            ) from exc
        sanitized_metrics: list[Mapping[str, object]] = []
        for candidate, item in zip(candidates, metrics, strict=True):
            sanitized_metrics.append(self._prepare_fidelity_metrics(state, candidate, item))
        metrics = sanitized_metrics
        observed_stage = "search" if fidelity is not None else stage
        for item in metrics:
            _validate_expected_fingerprint(item, state.expected_data_fingerprint)
            self._observe_metrics(state, item, observed_stage)
            data_fingerprint = item.get("data_fingerprint")
            if isinstance(data_fingerprint, str) and data_fingerprint:
                state.fingerprint_holder[0] = data_fingerprint
        return metrics

    def _partial_timeout_result(
        self,
        state: _DiscoveryRunState,
        search_result: SearchResult,
    ) -> dict[str, object]:
        partial_by_sharpe = _partial_candidates(search_result.partial_by_sharpe)
        partial_by_return = _partial_candidates(search_result.partial_by_return)
        partial_search_metadata = dict(search_result.search_metadata)
        partial_stage_durations = partial_search_metadata.get("stage_durations_seconds")
        stage_durations = (
            dict(partial_stage_durations) if isinstance(partial_stage_durations, Mapping) else {}
        )
        stage_durations["snapshot"] = max(0.0, state.snapshot_build_seconds)
        stage_durations["indicators"] = _number(
            state.snapshot_metadata.get("indicator_compute_seconds")
        )
        partial_algorithm = {
            "algorithm": partial_search_metadata.get("algorithm"),
            "algorithm_version": partial_search_metadata.get("algorithm_version", "1"),
            "fallback_enabled": partial_search_metadata.get("fallback_enabled", False),
            "surrogate_enabled": partial_search_metadata.get("surrogate_enabled", False),
            "surrogate_fit_count": partial_search_metadata.get("surrogate_fit_count", 0),
            "data_snapshot": "shared_memmap" if state.evaluation_executor is not None else "none",
            "snapshot_build_seconds": state.snapshot_build_seconds,
            "snapshot_metrics": dict(state.snapshot_metadata),
            "checkpoint_metrics": dict(state.checkpoint_metrics),
            "seed": state.request.seed,
            "optuna_version": _package_version("optuna"),
            "lightgbm_version": _package_version("lightgbm"),
        }
        return {
            "request": state.request.to_dict(),
            "results_by_sharpe": [],
            "results_by_return": [],
            "partial": True,
            "status": "partial",
            "message": (
                "搜索在完整精度复核完成前超时；以下候选仅供参考，尚未通过完整约束，"
                "不会进入正式榜单或自动候选池。"
            ),
            "partial_candidate_count": len(search_result.partial_by_sharpe),
            "partial_by_sharpe": partial_by_sharpe,
            "partial_by_return": partial_by_return,
            "search_metadata": partial_search_metadata,
            "algorithm_metadata": partial_algorithm,
            "stage_durations_seconds": stage_durations,
            "data_fingerprint": state.fingerprint_holder[0],
            "duration_seconds": max(0.0, time.monotonic() - state.started),
            "validation_metadata": {
                "status": "not_run",
                "reason": "搜索候选尚未完成完整精度复核",
            },
        }

    def _finalize_result(
        self,
        state: _DiscoveryRunState,
        search_result: SearchResult,
        result: dict[str, object],
        result_metadata: Mapping[str, object] | None,
    ) -> dict[str, object]:
        if search_result.search_metadata.get("stop_reason") == "timeout":
            result.update(
                partial=True,
                status="partial",
                message=(
                    "搜索超时；正式榜单仅包含通过完整精度约束的候选，另有候选尚未完成完整精度复核。"
                ),
                partial_candidate_count=len(search_result.partial_by_sharpe),
                partial_by_sharpe=_partial_candidates(search_result.partial_by_sharpe),
                partial_by_return=_partial_candidates(search_result.partial_by_return),
            )
        result["data_fingerprint"] = state.fingerprint_holder[0]
        search_metadata = result.get("search_metadata")
        validation_metadata = result.get("validation_metadata")
        search_metadata_map = search_metadata if isinstance(search_metadata, Mapping) else {}
        stage_durations = {
            "snapshot": max(0.0, state.snapshot_build_seconds),
            "indicators": _number(state.snapshot_metadata.get("indicator_compute_seconds")),
            "search": _stage_duration(search_metadata, "search"),
            "coarse": _number(search_metadata_map.get("coarse_seconds")),
            "medium": _stage_duration(search_metadata, "medium"),
            "full": _stage_duration(search_metadata, "full"),
            "validation": _stage_duration(validation_metadata, "validation"),
            "holdout": _stage_duration(validation_metadata, "holdout"),
            "candidate_generation": _number(
                search_metadata_map.get("candidate_generation_seconds")
            ),
            "surrogate": _number(search_metadata_map.get("surrogate_seconds")),
        }
        result["stage_durations_seconds"] = stage_durations
        result["algorithm_metadata"] = {
            "algorithm": search_result.search_metadata.get("algorithm"),
            "algorithm_version": search_result.search_metadata.get("algorithm_version", "1"),
            "fallback_enabled": search_result.search_metadata.get("fallback_enabled", False),
            "surrogate_enabled": search_result.search_metadata.get("surrogate_enabled", False),
            "surrogate_fit_count": search_result.search_metadata.get("surrogate_fit_count", 0),
            "data_snapshot": ("shared_memmap" if state.evaluation_executor is not None else "none"),
            "snapshot_build_seconds": state.snapshot_build_seconds,
            "snapshot_metrics": dict(state.snapshot_metadata),
            "stage_durations_seconds": stage_durations,
            "checkpoint_metrics": dict(state.checkpoint_metrics),
            "seed": state.request.seed,
            "optuna_version": _package_version("optuna"),
            "lightgbm_version": _package_version("lightgbm"),
        }
        if result_metadata:
            result.update(dict(result_metadata))
        result["duration_seconds"] = max(0.0, time.monotonic() - state.started)
        return result
