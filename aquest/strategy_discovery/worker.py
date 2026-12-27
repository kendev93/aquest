"""Independent strategy executor coordinated by the backend worker API."""

from __future__ import annotations

import logging
import os
import signal
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, get_ident
from typing import Literal, Protocol, cast

from aquest.errors import error_reason
from aquest.runtime_control import install_stdin_control

# BLAS/OpenMP 线程池默认按可见 CPU 数展开；研究负载里几乎没有它们能加速的运算，
# 却足以让单个 worker 占满整机 CPU（多开股票并发反而互相踩踏）。numpy 首次导入
# 之后再设置就不生效，所以必须放在下面所有 aquest 导入之前；spawn 出去的
# 评估子进程继承本进程环境，一并被覆盖。setdefault：用户显式配置的值优先。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_MAX_THREADS", "1")

from aquest.backtest.service import BacktestService
from aquest.indicators.cache import IndicatorCache
from aquest.individual_research.service import IndividualStockResearchService
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.strategy_pool.resources import (
    pool_evaluation_budget_capacity,
    pool_evaluation_worker_count,
)
from aquest.strategy_pool.service import (
    MarketStrategyPoolService,
    PoolProgressCallback,
)
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

from .evaluation_budget import EvaluationWorkerBudget
from .job_backend import completion_state, decorate_result
from .job_store import is_job_operation
from .models import DiscoveryRequest
from .refinement import discovery_request_from_dict
from .replay import ReplayLeaderboard
from .replay_service import ReplayProgressCallback
from .service import ProgressCallback, StrategyDiscoveryService
from .snapshot import DiscoverySnapshotCache
from .worker_api_client import HttpStrategyJobClient, TransientWorkerApiError
from .worker_pool import (
    DeferredPoolEntryWriter as DeferredPoolEntryWriter,
)
from .worker_pool import (
    PoolResearchCancelled as PoolResearchCancelled,
)
from .worker_pool import (
    _summarize_pool_changes as _summarize_pool_changes,
)
from .worker_pool import _WorkerPoolMixin

logger = logging.getLogger(__name__)
DEFAULT_WORKER_POLL_INTERVAL_SECONDS = 0.5
#: 空闲轮询的退避上限：新任务最多晚这么几秒起跑。
DEFAULT_WORKER_IDLE_POLL_MAX_SECONDS = 3.0
DEFAULT_STALE_AFTER_SECONDS = 120.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 15.0


class StrategyDiscoveryServiceLike(Protocol):
    def run(
        self,
        request: DiscoveryRequest,
        *,
        progress_callback: ProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]: ...

    def refine(
        self,
        experiment: Mapping[str, object],
        parent_candidate_hash: str,
        *,
        max_trials: int | None = None,
        seed: int | None = None,
        radius: Literal["medium"] = "medium",
        progress_callback: ProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]: ...

    def replay(
        self,
        experiment: Mapping[str, object],
        leaderboard: ReplayLeaderboard,
        *,
        progress_callback: ReplayProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> dict[str, object]: ...


class StrategyJobClient(Protocol):
    def recover_stale_running(self, *, stale_after_seconds: float) -> list[str]: ...

    def claim_next(self) -> str | None: ...

    def read_request(self, job_id: str) -> dict[str, object] | None: ...

    def read_state(self, job_id: str) -> dict[str, object] | None: ...

    def is_cancel_requested(self, job_id: str) -> bool: ...

    def update(
        self,
        job_id: str,
        fields: Mapping[str, object] | None = None,
        **updates: object,
    ) -> None: ...

    def write_result(self, job_id: str, result: Mapping[str, object]) -> None: ...


class StrategyDiscoveryWorker(_WorkerPoolMixin):
    """Claim and execute at most one strategy job at a time."""

    def __init__(
        self,
        job_store: StrategyJobClient,
        service: StrategyDiscoveryServiceLike,
        *,
        service_factory: Callable[[int | None], StrategyDiscoveryServiceLike] | None = None,
        strategy_pool_service: MarketStrategyPoolService | None = None,
        pool_tracking_service: PoolTrackingRunner | None = None,
        poll_interval_seconds: float = DEFAULT_WORKER_POLL_INTERVAL_SECONDS,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("策略 worker 轮询间隔必须大于 0")
        if stale_after_seconds <= poll_interval_seconds:
            raise ValueError("策略 worker stale 时间必须大于轮询间隔")
        self._job_store = job_store
        self._service = service
        self._service_factory = service_factory
        self._strategy_pool_service = strategy_pool_service
        self._pool_tracking_service = pool_tracking_service
        self._poll_interval_seconds = poll_interval_seconds
        self._stale_after_seconds = stale_after_seconds
        self._heartbeat_interval_seconds = min(
            DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
            stale_after_seconds / 3,
        )

    def run_once(self) -> str | None:
        self._job_store.recover_stale_running(stale_after_seconds=self._stale_after_seconds)
        job_id = self._job_store.claim_next()
        if job_id is None:
            return None
        try:
            if self._job_store.is_cancel_requested(job_id):
                self._mark_cancelled(job_id)
                return job_id
            request = self._job_store.read_request(job_id)
            if request is None:
                raise ValueError("策略任务请求文件不存在")
            operation = request.get("operation")
            if not is_job_operation(operation):
                raise ValueError("策略任务类型无效")
            started_at = datetime.now(timezone.utc).isoformat()
            state = self._job_store.read_state(job_id) or {}
            raw_worker_count = state.get("worker_count")
            worker_count = (
                int(raw_worker_count)
                if isinstance(raw_worker_count, (int, float))
                and not isinstance(raw_worker_count, bool)
                else None
            )
            service = (
                self._service_factory(worker_count)
                if self._service_factory is not None
                else self._service
            )
            result = self._dispatch_with_heartbeat(job_id, request, service=service)
            normalized = decorate_result(
                job_id,
                operation,
                result,
                started_at=started_at,
            )
            completion = completion_state(operation, normalized)
            self._job_store.update(job_id, {"status": "running", **completion})
            self._job_store.write_result(
                job_id,
                normalized,
            )
        except PoolResearchCancelled as exc:
            self._mark_cancelled(job_id, metadata=exc.metadata)
        except Exception as exc:  # noqa: BLE001 - worker must keep serving later jobs
            if self._job_store.is_cancel_requested(job_id):
                self._mark_cancelled(job_id)
            else:
                logger.exception("策略 worker 执行任务失败: %s", job_id)
                self._job_store.update(
                    job_id,
                    status="failed",
                    phase="failed",
                    error=error_reason(exc, limit=500, fallback="策略 worker 执行失败"),
                    error_code=_error_code(exc),
                )
        return job_id

    def _dispatch_with_heartbeat(
        self,
        job_id: str,
        request: Mapping[str, object],
        *,
        service: StrategyDiscoveryServiceLike,
    ) -> dict[str, object]:
        """Keep the backend lease alive while a candidate batch blocks progress callbacks."""

        stop_event = Event()
        heartbeat_thread = Thread(
            target=self._heartbeat_loop,
            args=(job_id, stop_event),
            name=f"strategy-heartbeat-{job_id[:8]}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            return self._dispatch(job_id, request, service=service)
        finally:
            stop_event.set()
            heartbeat_thread.join()

    def _heartbeat_loop(self, job_id: str, stop_event: Event) -> None:
        while not stop_event.wait(self._heartbeat_interval_seconds):
            try:
                # The HTTP client implements this as a lightweight heartbeat plus
                # cancellation check. It runs independently of long process-pool batches.
                self._job_store.is_cancel_requested(job_id)
            except Exception as exc:  # noqa: BLE001 - progress callbacks also renew the lease
                logger.warning("策略 worker 定时心跳失败（任务 %s）: %s", job_id, exc)

    def run_forever(self, *, stop_event: Event | None = None) -> None:
        """Poll for work, surviving failures in the polling path itself.

        ``run_once`` only guards the job it is executing. A transient failure in
        ``recover_stale_running`` or ``claim_next`` escapes it - the backend
        restarting while it still holds a database write transaction is the usual one -
        and used to take the whole worker down. Docker's restart policy brings
        the container back, but until it does nothing claims any job, and a
        portfolio backtest that is merely waiting reads to the user as
        "backtest failed, check your data". A transient error is no reason to
        stop serving the next job, so it is logged and the loop goes on.
        """

        idle_attempts = 0
        while stop_event is None or not stop_event.is_set():
            try:
                idle_attempts = 0 if self.run_once() is not None else idle_attempts + 1
                time.sleep(self._idle_sleep_seconds(idle_attempts))
            except Exception:  # noqa: BLE001 - one poll failing must not end the loop
                logger.exception("策略 worker 领取任务失败，稍后重试")
                idle_attempts += 1
                time.sleep(self._idle_sleep_seconds(idle_attempts))

    def _idle_sleep_seconds(self, idle_attempts: int) -> float:
        """没有活可干时越等越长，领取到任务就立刻回到最快节拍。

        一次领取要做两把库连接（清理失联任务 + 认领），空闲时按 0.5 秒轮一次就是每秒 4
        把：全市场页的读、策略 worker 的落库都跟它在同一个数据库上排队。退到 3 秒
        封顶只让新任务的起跑晚几秒，却把常态锁压力削掉八成。
        """

        if idle_attempts <= 0:
            return self._poll_interval_seconds
        steps = min(idle_attempts - 1, 3)
        backed_off: float = self._poll_interval_seconds * (2.0**steps)
        return min(DEFAULT_WORKER_IDLE_POLL_MAX_SECONDS, backed_off)

    def _progress_reporter(self, job_id: str) -> PoolProgressCallback:
        """构造按 1 秒节流并容忍后端短暂不可用的进度上报回调。"""

        last_progress_warning_at = 0.0
        last_progress_sent_at = 0.0

        def progress_callback(
            current: int,
            total: int,
            phase: str,
            metadata: Mapping[str, object] | None = None,
        ) -> None:
            nonlocal last_progress_warning_at, last_progress_sent_at
            # 全市场任务的上报由池协调器按 1.5s 节流；单股重跑没有协调器，逐 trial
            # 的回调会退化成每 trial 一次 HTTP + 后端数据库写（实测把寻优阶段拖慢
            # 约 4 倍）。这里按时间统一节流：终态由 run_once 的 completion 更新负责，
            # 不经过这里，租约续期另有 15s 的心跳线程兜底。
            now = time.monotonic()
            if now - last_progress_sent_at < 1.0:
                return
            last_progress_sent_at = now
            details = dict(metadata or {})
            raw_progress = details.get("overall_progress")
            progress = (
                float(raw_progress)
                if isinstance(raw_progress, (int, float))
                else current / total
                if total > 0
                else 1.0
            )
            try:
                self._job_store.update(
                    job_id,
                    phase=phase,
                    progress=progress,
                    total_candidates=total,
                    total_scanned=current,
                    heartbeat_at=time.time(),
                    metadata=details,
                )
            except TransientWorkerApiError as exc:
                now = time.monotonic()
                if now - last_progress_warning_at >= 30.0:
                    logger.warning(
                        "策略 worker 进度暂时无法上报，计算继续并在下一次进度更新时重试: %s",
                        exc,
                    )
                    last_progress_warning_at = now

        return progress_callback

    def _dispatch_discovery_service(
        self,
        selected_service: StrategyDiscoveryServiceLike,
        operation: object,
        payload: Mapping[str, object],
        *,
        progress_callback: PoolProgressCallback,
        abort_check: Callable[[], bool],
    ) -> dict[str, object] | None:
        """执行 discovery / refinement / replay 三类纯研究任务；不匹配返回 None。"""

        if operation in {"discovery", "risk_optimization"}:
            raw_request = payload.get("request")
            if not isinstance(raw_request, Mapping):
                raise ValueError("策略实验请求内容无效")
            discovery_request = discovery_request_from_dict(raw_request)
            result = dict(
                selected_service.run(
                    discovery_request,
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                )
            )
            if operation == "risk_optimization":
                result["mode"] = "risk_optimization"
            return result
        if operation == "refinement":
            experiment = _mapping(payload.get("experiment"), "父实验")
            parent_hash = _required_string(payload.get("parent_candidate_hash"), "父候选 hash")
            return dict(
                selected_service.refine(
                    experiment,
                    parent_hash,
                    max_trials=_optional_int(payload.get("max_trials")),
                    seed=_optional_int(payload.get("seed")),
                    radius=cast(Literal["medium"], str(payload.get("radius") or "medium")),
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                )
            )
        if operation == "replay":
            experiment = _mapping(payload.get("experiment"), "复核实验")
            leaderboard = str(payload.get("leaderboard") or "")
            if leaderboard not in {"sharpe", "return"}:
                raise ValueError("策略复核榜单类型无效")
            return dict(
                selected_service.replay(
                    experiment,
                    cast(ReplayLeaderboard, leaderboard),
                    progress_callback=progress_callback,
                    abort_check=abort_check,
                )
            )
        return None

    def _dispatch(
        self,
        job_id: str,
        request: Mapping[str, object],
        *,
        service: StrategyDiscoveryServiceLike | None = None,
    ) -> dict[str, object]:
        selected_service = service or self._service
        operation = request.get("operation")
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError("策略任务 payload 格式无效")

        def abort_check() -> bool:
            return self._job_store.is_cancel_requested(job_id)

        progress_callback = self._progress_reporter(job_id)
        result = self._dispatch_discovery_service(
            selected_service,
            operation,
            payload,
            progress_callback=progress_callback,
            abort_check=abort_check,
        )
        if result is not None:
            return result
        if operation == "market_strategy_pool_tracking":
            return self._dispatch_pool_tracking(
                job_id,
                payload,
                abort_check=abort_check,
                progress_callback=progress_callback,
            )
        if operation == "market_strategy_pool":
            return self._dispatch_market_pool(
                job_id,
                payload,
                abort_check=abort_check,
                progress_callback=progress_callback,
            )
        raise ValueError("策略任务类型无效")

    def _mark_cancelled(self, job_id: str, *, metadata: Mapping[str, object] | None = None) -> None:
        self._job_store.update(
            job_id,
            status="cancelled",
            phase="cancelled",
            error="策略实验已取消",
            error_code="cancelled",
            **({"metadata": metadata} if metadata is not None else {}),
        )


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label}内容无效")
    return value


def _required_string(value: object, label: str) -> str:
    result = str(value or "").strip()
    if not result:
        raise ValueError(f"{label}不能为空")
    return result


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("策略任务整数参数无效")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("策略任务整数参数无效") from exc


def _error_code(exc: Exception) -> str:
    message = str(exc).lower()
    if "resource_budget_exceeded" in message or "内存预算" in message:
        return "resource_budget_exceeded"
    if "取消" in str(exc):
        return "cancelled"
    return "worker_failed"


def _install_stop_signals(stop_event: Event) -> None:
    """注册进程信号与 stdin 控制，统一置位停止事件。"""

    # 桌面启动器通过 stdin 管道发送退出命令；管道关闭说明启动器已异常退出，
    # 同样把 stop_event 置位，避免 worker 变成孤儿进程继续轮询。
    install_stdin_control(stop_event.set)

    def stop(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)


def _pool_individual_service_factory(
    *,
    store: MarketDataStore,
    market_adapter: StoreMarketDataAdapter,
    pool_indicator_cache: IndicatorCache,
    pool_evaluation_budget: EvaluationWorkerBudget,
    cache_root: str,
) -> Callable[[], IndividualStockResearchService]:
    """构造全市场研究用的逐线程个股研究服务工厂。"""

    def factory() -> IndividualStockResearchService:
        per_thread_snapshots = DiscoverySnapshotCache(
            Path(cache_root) / f"pool-worker-{get_ident()}"
        )
        per_thread_strategy_service = StrategyDiscoveryService(
            store=store,
            market_data_adapter=market_adapter,
            portfolio_service=PortfolioBacktestService(
                adapter=market_adapter, indicator_cache=pool_indicator_cache
            ),
            evaluation_workers=pool_evaluation_worker_count(),
            evaluation_worker_budget=pool_evaluation_budget,
            persist_indicator_cache=False,
            discovery_snapshot_cache=per_thread_snapshots,
        )
        return IndividualStockResearchService(
            adapter=market_adapter,
            backtest_service=BacktestService(
                adapter=market_adapter,
                indicator_cache=pool_indicator_cache,
            ),
            portfolio_service=PortfolioBacktestService(
                adapter=market_adapter,
                indicator_cache=pool_indicator_cache,
            ),
            strategy_service=per_thread_strategy_service,
            validation_database_path=str(store.database_path),
            validation_workers=pool_evaluation_worker_count(),
            evaluation_worker_budget=pool_evaluation_budget,
        )

    return factory


def _build_worker_runtime(
    store: MarketDataStore,
    market_adapter: StoreMarketDataAdapter,
    job_client: HttpStrategyJobClient,
    cache_root: str,
) -> tuple[
    StrategyDiscoveryWorker,
    StrategyDiscoveryService,
    EvaluationWorkerBudget,
    MarketDataStore,
]:
    """组装策略研究 worker 及其共享的指标缓存、组合服务与评估预算。"""

    snapshot_cache = DiscoverySnapshotCache(cache_root)
    # Keep market access read-only; only the cache receives a writable PostgreSQL store.
    cache_store = MarketDataStore(store.database_path)
    pool_indicator_cache = IndicatorCache(cache_store, max_memory_entries=64)
    pool_backtest_service = BacktestService(
        adapter=market_adapter,
        indicator_cache=pool_indicator_cache,
    )
    pool_portfolio_service = PortfolioBacktestService(
        adapter=market_adapter,
        indicator_cache=pool_indicator_cache,
    )
    strategy_service = StrategyDiscoveryService(
        store=store,
        market_data_adapter=market_adapter,
        portfolio_service=pool_portfolio_service,
        evaluation_workers=1,
        persist_indicator_cache=False,
        discovery_snapshot_cache=snapshot_cache,
    )
    pool_evaluation_budget = EvaluationWorkerBudget(pool_evaluation_budget_capacity())
    pool_individual_service_factory = _pool_individual_service_factory(
        store=store,
        market_adapter=market_adapter,
        pool_indicator_cache=pool_indicator_cache,
        pool_evaluation_budget=pool_evaluation_budget,
        cache_root=cache_root,
    )
    pool_individual_service = pool_individual_service_factory()
    worker = StrategyDiscoveryWorker(
        job_client,
        strategy_service,
        strategy_pool_service=MarketStrategyPoolService(
            store=store,
            adapter=market_adapter,
            individual_service=pool_individual_service,
            backtest_service=pool_backtest_service,
            pool_store=StrategyPoolStore(store),
            portfolio_service=pool_portfolio_service,
            individual_service_factory=pool_individual_service_factory,
            evaluation_worker_budget=pool_evaluation_budget,
        ),
        service_factory=lambda worker_count: StrategyDiscoveryService(
            store=store,
            market_data_adapter=market_adapter,
            portfolio_service=pool_portfolio_service,
            evaluation_workers=worker_count,
            persist_indicator_cache=False,
            discovery_snapshot_cache=snapshot_cache,
        ),
    )
    return worker, strategy_service, pool_evaluation_budget, cache_store


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    store = MarketDataStore(read_only=True)
    market_adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    stop_event = Event()
    _install_stop_signals(stop_event)
    with HttpStrategyJobClient.from_env(
        operations=[
            "discovery",
            "risk_optimization",
            "refinement",
            "replay",
            "market_strategy_pool",
        ]
    ) as job_client:
        with TemporaryDirectory(prefix="aquest-worker-snapshots-") as cache_root:
            worker, strategy_service, budget, cache_store = _build_worker_runtime(
                store, market_adapter, job_client, cache_root
            )
            with HttpStrategyJobClient.from_env(
                operations=["market_strategy_pool_tracking"], suffix="-tracking"
            ) as tracking_client:
                tracker = StrategyDiscoveryWorker(
                    tracking_client,
                    strategy_service,
                    pool_tracking_service=PoolTrackingRunner(store, budget),
                )
                thread = Thread(
                    target=tracker.run_forever,
                    kwargs={"stop_event": stop_event},
                    name="pool-tracking-consumer",
                    daemon=True,
                )
                thread.start()
                try:
                    worker.run_forever(stop_event=stop_event)
                finally:
                    stop_event.set()
                    thread.join()
                    store.close_postgres_state()
                    cache_store.close_postgres_state()


if __name__ == "__main__":
    main()


__all__ = ["StrategyDiscoveryWorker", "main"]
