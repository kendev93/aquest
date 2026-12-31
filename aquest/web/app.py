"""FastAPI application factory for the standalone selector."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import cast

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from aquest import __version__
from aquest.adapters.market_data_sync import MarketDataSync
from aquest.backtest.service import BacktestService
from aquest.candidate_library.service import CandidateLibraryService
from aquest.condition_research.service import ConditionResearchService
from aquest.factor_attribution.service import FactorAttributionService
from aquest.factor_test.service import FactorTestService
from aquest.history_compare.service import HistoryCompareService
from aquest.indicators.cache import IndicatorCache
from aquest.indicators.precompute import IndicatorPrecomputeService
from aquest.individual_research.service import IndividualStockResearchService
from aquest.instrument_lab.service import InstrumentLabService
from aquest.market_data.adapter import (
    BatchMarketDataAdapter,
    MarketDataAdapter,
    StoreMarketDataAdapter,
)
from aquest.market_data.auto_sync import AutomaticMarketSyncScheduler
from aquest.market_data.service import LocalMarketDataService
from aquest.market_data.staging import cleanup_stale_staging, staging_directory
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.auto_tracking import StrategyTrackingScheduler
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.release_check import (
    ReleaseChecker,
    release_repository,
)
from aquest.research_presets.service import ResearchPresetService
from aquest.screen_presets.service import ScreenPresetService
from aquest.screening.engine import ScreenEngine
from aquest.screening.jobs import (
    ScanEngineLike,
    ScreenJobRunner,
)
from aquest.screening.models import ScanReport
from aquest.stock_groups.service import StockGroupService
from aquest.strategy_discovery.job_backend import (
    DatabaseStrategyJobBackend,
    InProcessStrategyJobBackend,
    StrategyJobBackend,
)
from aquest.strategy_discovery.job_store import default_strategy_job_root
from aquest.strategy_discovery.job_sweeper import StaleJobSweeper
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_discovery.resources import resolve_discovery_workers
from aquest.strategy_discovery.service import StrategyDiscoveryService
from aquest.strategy_fitness.service import StrategyFitnessService
from aquest.strategy_pool.simulations import PoolSimulations
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_scheduler import PoolTrackingScheduler
from aquest.strategy_pool.tracking_store import PoolTrackingStore
from aquest.swing_research.service import SwingResearchService

from .app_errors import install_error_handlers
from .app_routes import install_meta_endpoints, install_routers
from .app_settings import (
    _resolve_auto_sync_enabled,
    _resolve_auto_sync_interval,
    _resolve_pool_tracking_enabled,
    _resolve_strategy_tracking_enabled,
    _resolve_strategy_tracking_interval,
    _resolve_strategy_worker_token,
    _resolve_update_check_enabled,
)
from .body_limit import BodySizeLimitMiddleware

logger = logging.getLogger(__name__)


async def _cancel_background_tasks(tasks: Sequence[asyncio.Task[None] | None]) -> None:
    """Cancel and drain every lifespan task even if one already failed."""

    active = [task for task in tasks if task is not None]
    for task in active:
        task.cancel()
    if not active:
        return
    outcomes = await asyncio.gather(*active, return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
            logger.error(
                "后台 lifespan 任务退出时发生异常",
                exc_info=(type(outcome), outcome, outcome.__traceback__),
            )


def _resolve_market_data_adapter(store: MarketDataStore) -> MarketDataAdapter:
    """Return the adapter over this installation's own market database."""

    return StoreMarketDataAdapter(store)


@dataclass(frozen=True)
class _AppOverrides:
    """create_app 的可注入依赖覆盖项，未提供的走默认实现。"""

    engine: ScanEngineLike | None = None
    runner: ScreenJobRunner | None = None
    market_sync: MarketDataSync | object | None = None
    backtest_service: BacktestService | object | None = None
    condition_research_service: ConditionResearchService | object | None = None
    portfolio_backtest_service: PortfolioBacktestService | object | None = None
    strategy_discovery_service: StrategyDiscoveryService | object | None = None
    strategy_job_backend: StrategyJobBackend | object | None = None
    strategy_fitness_service: StrategyFitnessService | object | None = None
    individual_research_service: IndividualStockResearchService | object | None = None
    swing_research_service: SwingResearchService | object | None = None
    factor_test_service: FactorTestService | object | None = None
    factor_attribution_service: FactorAttributionService | object | None = None
    history_compare_service: HistoryCompareService | object | None = None
    instrument_lab_service: InstrumentLabService | object | None = None
    screen_preset_service: ScreenPresetService | object | None = None
    research_preset_service: ResearchPresetService | object | None = None
    candidate_library_service: CandidateLibraryService | object | None = None
    stock_group_service: StockGroupService | object | None = None
    local_market_data_service: LocalMarketDataService | object | None = None
    market_data_store: MarketDataStore | object | None = None
    market_data_adapter: MarketDataAdapter | object | None = None
    strategy_worker_token: str | None = None
    indicator_cache: IndicatorCache | object | None = None
    indicator_precompute_service: IndicatorPrecomputeService | object | None = None
    auto_sync_enabled: bool | None = None
    auto_sync_interval_seconds: float | None = None
    strategy_tracking_enabled: bool | None = None
    pool_tracking_enabled: bool | None = None
    strategy_tracking_interval_seconds: float | None = None
    release_checker: ReleaseChecker | None = None


@dataclass(frozen=True)
class _StorageServices:
    """行情存储、适配器、缓存与筛选执行器。"""

    store: MarketDataStore
    adapter: MarketDataAdapter
    batch_adapter: BatchMarketDataAdapter
    indicator_cache: IndicatorCache
    backtest_cache: IndicatorCache
    precompute_service: IndicatorPrecomputeService
    market_sync: MarketDataSync
    runner: ScreenJobRunner
    owns_runner: bool


@dataclass(frozen=True)
class _DataServices:
    """应用数据层与后台调度配置。"""

    storage: _StorageServices
    strategy_job_store: PostgresStrategyJobStore
    strategy_pool_store: StrategyPoolStore
    pool_simulations: PoolSimulations
    release_checker: ReleaseChecker
    auto_sync_enabled: bool
    auto_sync_interval: float
    tracking_enabled: bool
    tracking_interval: float


@dataclass(frozen=True)
class _ResearchServices:
    """回测、研究服务与策略任务后端。"""

    backtest_service: BacktestService
    condition_research_service: ConditionResearchService
    portfolio_service: PortfolioBacktestService
    discovery_service: StrategyDiscoveryService
    individual_research_service: IndividualStockResearchService
    strategy_backend: StrategyJobBackend


def _resolve_storage(overrides: _AppOverrides) -> _StorageServices:
    """解析行情存储、适配器、指标缓存、预计算与筛选执行器。"""

    owns_runner = overrides.runner is None
    store = cast(
        MarketDataStore,
        overrides.market_data_store
        if overrides.market_data_store is not None
        else MarketDataStore(),
    )
    adapter = cast(
        MarketDataAdapter,
        overrides.market_data_adapter
        if overrides.market_data_adapter is not None
        else _resolve_market_data_adapter(store),
    )
    indicator_cache = cast(
        IndicatorCache,
        overrides.indicator_cache
        if overrides.indicator_cache is not None
        else IndicatorCache(store),
    )
    precompute_service = cast(
        IndicatorPrecomputeService,
        overrides.indicator_precompute_service
        if overrides.indicator_precompute_service is not None
        else IndicatorPrecomputeService(adapter, indicator_cache),
    )
    market_sync = cast(
        MarketDataSync,
        overrides.market_sync if overrides.market_sync is not None else MarketDataSync(store=store),
    )

    def save_scan(job_id: str, report: ScanReport) -> None:
        store.save_screen_history(
            job_id,
            results=(result.to_dict() for result in report.results),
            meta=report.summary_dict(),
        )

    runner = overrides.runner or ScreenJobRunner(
        engine=overrides.engine or ScreenEngine(adapter=adapter, indicator_cache=indicator_cache),
        save_scan=save_scan,
    )
    return _StorageServices(
        store=store,
        adapter=adapter,
        batch_adapter=cast(BatchMarketDataAdapter, adapter),
        indicator_cache=indicator_cache,
        backtest_cache=IndicatorCache(store, max_memory_entries=512),
        precompute_service=precompute_service,
        market_sync=market_sync,
        runner=runner,
        owns_runner=owns_runner,
    )


def _resolve_data_services(overrides: _AppOverrides) -> _DataServices:
    """解析策略池存储、模拟盘、任务存储与后台调度开关。"""

    storage = _resolve_storage(overrides)
    auto_sync_enabled = _resolve_auto_sync_enabled(overrides.auto_sync_enabled)
    auto_sync_interval = _resolve_auto_sync_interval(overrides.auto_sync_interval_seconds)
    tracking_enabled = _resolve_strategy_tracking_enabled(overrides.strategy_tracking_enabled)
    tracking_interval = _resolve_strategy_tracking_interval(
        overrides.strategy_tracking_interval_seconds
    )
    # 上游版本检查：默认每天查一次，可在设置页或通过 AQUEST_UPDATE_CHECK=off 彻底关闭。
    # 它既不读行情库也不写任何东西，因此不参与"有没有任务在跑"那套互斥。
    release_checker = overrides.release_checker or ReleaseChecker(
        current_version=__version__,
        repository=release_repository(),
        enabled_provider=_resolve_update_check_enabled,
    )
    return _DataServices(
        storage=storage,
        strategy_job_store=PostgresStrategyJobStore(storage.store),
        strategy_pool_store=StrategyPoolStore(storage.store),
        pool_simulations=PoolSimulations(storage.store),
        release_checker=release_checker,
        auto_sync_enabled=auto_sync_enabled,
        auto_sync_interval=auto_sync_interval,
        tracking_enabled=tracking_enabled,
        tracking_interval=tracking_interval,
    )


def _resolve_strategy_backend(
    overrides: _AppOverrides,
    data: _DataServices,
    discovery_service: StrategyDiscoveryService,
) -> StrategyJobBackend:
    """选择显式注入、进程内或数据库策略任务后端。"""

    if overrides.strategy_job_backend is not None:
        return cast(StrategyJobBackend, overrides.strategy_job_backend)
    storage = data.storage
    if overrides.strategy_discovery_service is not None:
        return InProcessStrategyJobBackend(storage.store, storage.runner, discovery_service)
    return DatabaseStrategyJobBackend(
        storage.store,
        data.strategy_job_store,
        worker_count=resolve_discovery_workers,
        market_data_adapter=storage.batch_adapter,
    )


def _resolve_research_services(
    overrides: _AppOverrides,
    data: _DataServices,
) -> _ResearchServices:
    """解析回测、条件研究、策略发现与个股研究服务。"""

    storage = data.storage
    backtest_service = cast(
        BacktestService,
        overrides.backtest_service
        if overrides.backtest_service is not None
        else BacktestService(
            adapter=storage.adapter,
            indicator_cache=storage.indicator_cache,
        ),
    )
    condition_research_service = cast(
        ConditionResearchService,
        overrides.condition_research_service
        if overrides.condition_research_service is not None
        else ConditionResearchService(
            adapter=storage.adapter,
            backtest_service=backtest_service,
        ),
    )
    # 回测用一份独立的缓存（内存上限更小），读缓存但不写缓存：缓存键是标的级数据
    # 版本、存的是全历史，所以窗口请求能命中预计算出来的结果；写入留给预计算任务
    # 单线程批量做——8 个线程抢同一把写锁实测比计算贵三个数量级。
    #
    # 但「独立」不等于可以不被失效：行情重写后它的版本号同样会陈旧，于是两份都要
    # 登记进 ``app.state.indicator_caches``，由 _invalidate_indicator_cache 一起清。
    portfolio_service = cast(
        PortfolioBacktestService,
        overrides.portfolio_backtest_service
        if overrides.portfolio_backtest_service is not None
        else PortfolioBacktestService(
            adapter=storage.adapter,
            indicator_cache=storage.backtest_cache,
        ),
    )
    discovery_service = cast(
        StrategyDiscoveryService,
        overrides.strategy_discovery_service
        if overrides.strategy_discovery_service is not None
        else StrategyDiscoveryService(
            portfolio_service=portfolio_service,
            store=storage.store,
            market_data_adapter=storage.adapter,
        ),
    )
    individual_research_service = cast(
        IndividualStockResearchService,
        overrides.individual_research_service
        if overrides.individual_research_service is not None
        else IndividualStockResearchService(
            adapter=storage.adapter,
            backtest_service=backtest_service,
            portfolio_service=portfolio_service,
            strategy_service=discovery_service,
        ),
    )
    return _ResearchServices(
        backtest_service=backtest_service,
        condition_research_service=condition_research_service,
        portfolio_service=portfolio_service,
        discovery_service=discovery_service,
        individual_research_service=individual_research_service,
        strategy_backend=_resolve_strategy_backend(overrides, data, discovery_service),
    )


def _bootstrap_app(app: FastAPI, data: _DataServices) -> None:
    """完成启动前初始化并更新就绪状态（进程启动与就绪分开）。"""

    # 进程启动与服务就绪分开：worker 要等的不是 healthz，而是这些阶段完成。
    app.state.readiness = {
        "process": "started",
        "state_database": "pending",
        "market_store": "pending",
        "pool_store": "pending",
        "simulations": "pending",
        "ready": False,
    }
    readiness = app.state.readiness
    storage = data.storage
    with storage.store.state_read_session() as connection:
        connection.execute("SELECT 1 FROM strategy_jobs LIMIT 0")
    readiness["state_database"] = "ready"
    app.state.auto_sync_job_id = None
    storage.store.status()
    readiness["market_store"] = "ready"
    data.strategy_pool_store.initialize()
    readiness["pool_store"] = "ready"
    data.pool_simulations.initialize()
    readiness["simulations"] = "ready"
    PoolTrackingStore(storage.store).bootstrap()
    imported_strategy_jobs = data.strategy_job_store.initialize(
        default_strategy_job_root(storage.store.database_path)
    )
    if imported_strategy_jobs:
        logger.info(
            "已将 %d 条旧策略任务状态迁入 AQuest 数据库",
            imported_strategy_jobs,
        )
    cleanup_stale_staging(staging_directory(storage.store.database_path))


def _scheduler_reconciler(
    app: FastAPI,
    data: _DataServices,
    research: _ResearchServices,
    overrides: _AppOverrides,
    *,
    background_tasks: dict[str, asyncio.Task[None]],
    scheduler_lock: asyncio.Lock,
) -> Callable[[], Awaitable[None]]:
    """构造按最新设置重建后台调度任务的异步回调。"""

    storage = data.storage

    async def reconcile_background_schedulers() -> None:
        async with scheduler_lock:
            previous_tasks = list(background_tasks.values())
            background_tasks.clear()
            await _cancel_background_tasks(previous_tasks)
            if not storage.owns_runner:
                return
            auto_enabled = _resolve_auto_sync_enabled(overrides.auto_sync_enabled)
            auto_interval = _resolve_auto_sync_interval(overrides.auto_sync_interval_seconds)
            tracking_enabled = _resolve_strategy_tracking_enabled(
                overrides.strategy_tracking_enabled
            )
            tracking_interval = _resolve_strategy_tracking_interval(
                overrides.strategy_tracking_interval_seconds
            )
            pool_tracking = _resolve_pool_tracking_enabled(overrides.pool_tracking_enabled)
            app.state.auto_sync_enabled = auto_enabled
            app.state.auto_sync_interval_seconds = auto_interval
            app.state.strategy_tracking_enabled = tracking_enabled
            app.state.strategy_tracking_interval_seconds = tracking_interval
            if auto_enabled:
                auto_scheduler = AutomaticMarketSyncScheduler(
                    store=storage.store,
                    runner=storage.runner,
                    market_sync=storage.market_sync,
                    precomputer=storage.precompute_service,
                    interval_seconds=auto_interval,
                    indicator_cache=storage.indicator_cache,
                    indicator_caches=app.state.indicator_caches,
                )
                background_tasks["auto_sync"] = asyncio.create_task(
                    auto_scheduler.run(
                        on_job_submitted=lambda job_id: setattr(
                            app.state, "auto_sync_job_id", job_id
                        )
                    )
                )
            if tracking_enabled:
                background_tasks["tracking"] = asyncio.create_task(
                    StrategyTrackingScheduler(
                        store=storage.store,
                        runner=storage.runner,
                        runner_service=research.portfolio_service,
                        interval_seconds=tracking_interval,
                    ).run()
                )
            if pool_tracking:
                background_tasks["pool_tracking"] = asyncio.create_task(
                    PoolTrackingScheduler(
                        storage.store, research.strategy_backend, storage.runner
                    ).run()
                )
            if data.release_checker.enabled:
                background_tasks["release"] = asyncio.create_task(data.release_checker.run())

    return reconcile_background_schedulers


def _lifespan_for(
    data: _DataServices,
    research: _ResearchServices,
    overrides: _AppOverrides,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """构造 FastAPI lifespan：启动初始化、后台调度与优雅关闭。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _bootstrap_app(app, data)
        background_tasks: dict[str, asyncio.Task[None]] = {}
        scheduler_lock = asyncio.Lock()
        reconcile = _scheduler_reconciler(
            app,
            data,
            research,
            overrides,
            background_tasks=background_tasks,
            scheduler_lock=scheduler_lock,
        )
        app.state.reconfigure_background_schedulers = reconcile
        await reconcile()
        # 过期任务回收不再依赖有人来读状态接口：worker 重启期间也按心跳判死/退回队列。
        stale_job_task: asyncio.Task[None] | None = None
        simulation_task: asyncio.Task[None] | None = None
        if data.storage.owns_runner:
            app.state.stale_job_sweeper = StaleJobSweeper(data.strategy_job_store)
            stale_job_task = asyncio.create_task(app.state.stale_job_sweeper.run())
            simulation_task = asyncio.create_task(data.pool_simulations.run())
        app.state.readiness["ready"] = True
        try:
            yield
        finally:
            try:
                app.state.reconfigure_background_schedulers = None
                await _cancel_background_tasks(
                    [
                        simulation_task,
                        stale_job_task,
                        *background_tasks.values(),
                    ]
                )
            finally:
                if data.storage.owns_runner:
                    data.storage.runner.shutdown()
                data.storage.store.close_postgres_state()

    return lifespan


def _install_feature_services(
    app: FastAPI,
    data: _DataServices,
    overrides: _AppOverrides,
) -> None:
    """注册按需构造的功能服务实例（注入优先，否则建默认实现）。"""

    storage = data.storage
    app.state.strategy_fitness_service = (
        overrides.strategy_fitness_service
        or StrategyFitnessService(
            adapter=storage.adapter,
            indicator_cache=storage.indicator_cache,
        )
    )
    app.state.swing_research_service = overrides.swing_research_service or SwingResearchService(
        adapter=storage.batch_adapter,
    )
    app.state.factor_test_service = overrides.factor_test_service or FactorTestService(
        adapter=storage.batch_adapter,
    )
    app.state.factor_attribution_service = (
        overrides.factor_attribution_service
        or FactorAttributionService(
            adapter=storage.batch_adapter,
            store=storage.store,
        )
    )
    app.state.history_compare_service = overrides.history_compare_service or HistoryCompareService(
        storage.store,
    )
    app.state.instrument_lab_service = overrides.instrument_lab_service or InstrumentLabService(
        storage.store,
        backtest_service=BacktestService(
            adapter=storage.adapter,
            indicator_cache=storage.indicator_cache,
        ),
    )
    app.state.screen_preset_service = overrides.screen_preset_service or ScreenPresetService(
        storage.store,
    )
    app.state.research_preset_service = overrides.research_preset_service or ResearchPresetService(
        storage.store,
    )
    app.state.candidate_library_service = (
        overrides.candidate_library_service or CandidateLibraryService(storage.store)
    )
    app.state.stock_group_service = overrides.stock_group_service or StockGroupService(
        storage.store,
    )
    app.state.local_market_data_service = (
        overrides.local_market_data_service
        or LocalMarketDataService(adapter=storage.adapter, store=storage.store)
    )


def _install_app_state(
    app: FastAPI,
    data: _DataServices,
    research: _ResearchServices,
    overrides: _AppOverrides,
) -> None:
    """把解析好的核心服务与配置挂到 app.state。"""

    storage = data.storage
    app.state.screen_job_runner = storage.runner
    app.state.market_sync_service = storage.market_sync
    app.state.condition_research_service = research.condition_research_service
    app.state.portfolio_backtest_service = research.portfolio_service
    app.state.strategy_discovery_service = research.discovery_service
    app.state.individual_research_service = research.individual_research_service
    app.state.strategy_job_backend = research.strategy_backend
    app.state.strategy_job_store = data.strategy_job_store
    app.state.pool_simulations = data.pool_simulations
    app.state.strategy_pool_store = data.strategy_pool_store
    app.state.strategy_worker_token = _resolve_strategy_worker_token(
        overrides.strategy_worker_token
    )
    _install_feature_services(app, data, overrides)
    app.state.market_data_store = storage.store
    app.state.market_data_adapter = storage.adapter
    app.state.backtest_service = research.backtest_service
    app.state.indicator_cache = storage.indicator_cache
    app.state.release_checker = data.release_checker
    # 行情重写后要一起失效的全部缓存实例（组合回测那份是独立实例）。
    app.state.indicator_caches = [storage.indicator_cache, storage.backtest_cache]
    app.state.indicator_precompute_service = storage.precompute_service
    # 懒加载会与并发首次请求撞出两份实例；一律在 app 装配时建好。
    # 策略池任务状态缓存按 app 实例隔离，取消时可主动失效，不再用模块级字典。
    app.state.strategy_pool_job_state_cache = {}
    app.state.auto_sync_enabled = data.auto_sync_enabled
    app.state.auto_sync_interval_seconds = data.auto_sync_interval
    app.state.strategy_tracking_enabled = data.tracking_enabled
    app.state.strategy_tracking_interval_seconds = data.tracking_interval


def _install_middleware(app: FastAPI) -> None:
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
    )


def _create_app(overrides: _AppOverrides) -> FastAPI:
    """按已解析的覆盖项装配 FastAPI 应用。"""

    # uvicorn 只为自己的 logger 配 handler，应用模块的 INFO 会落到没有 handler 的 root
    # 被丢掉——启动维护、自动同步这类一次性提示在生产里看不到。这里补上 root handler；
    # 测试或嵌入方已经配过 logging 时 basicConfig 不会重复添加。
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    data = _resolve_data_services(overrides)
    research = _resolve_research_services(overrides, data)
    lifespan = _lifespan_for(data, research, overrides)
    app = FastAPI(
        title="AQuest",
        description="基于项目自有 PostgreSQL 行情仓库的指标筛选、组合与回测 API",
        version="0.6.5",
        lifespan=lifespan,
    )
    _install_app_state(app, data, research, overrides)
    _install_middleware(app)
    install_error_handlers(app)
    install_meta_endpoints(app)
    install_routers(app)
    return app


def create_app(
    *,
    engine: ScanEngineLike | None = None,
    runner: ScreenJobRunner | None = None,
    market_sync: MarketDataSync | object | None = None,
    backtest_service: BacktestService | object | None = None,
    condition_research_service: ConditionResearchService | object | None = None,
    portfolio_backtest_service: PortfolioBacktestService | object | None = None,
    strategy_discovery_service: StrategyDiscoveryService | object | None = None,
    strategy_job_backend: StrategyJobBackend | object | None = None,
    strategy_fitness_service: StrategyFitnessService | object | None = None,
    individual_research_service: IndividualStockResearchService | object | None = None,
    swing_research_service: SwingResearchService | object | None = None,
    factor_test_service: FactorTestService | object | None = None,
    factor_attribution_service: FactorAttributionService | object | None = None,
    history_compare_service: HistoryCompareService | object | None = None,
    instrument_lab_service: InstrumentLabService | object | None = None,
    screen_preset_service: ScreenPresetService | object | None = None,
    research_preset_service: ResearchPresetService | object | None = None,
    candidate_library_service: CandidateLibraryService | object | None = None,
    stock_group_service: StockGroupService | object | None = None,
    local_market_data_service: LocalMarketDataService | object | None = None,
    market_data_store: MarketDataStore | object | None = None,
    market_data_adapter: MarketDataAdapter | object | None = None,
    strategy_worker_token: str | None = None,
    indicator_cache: IndicatorCache | object | None = None,
    indicator_precompute_service: IndicatorPrecomputeService | object | None = None,
    auto_sync_enabled: bool | None = None,
    auto_sync_interval_seconds: float | None = None,
    strategy_tracking_enabled: bool | None = None,
    pool_tracking_enabled: bool | None = None,
    strategy_tracking_interval_seconds: float | None = None,
    release_checker: ReleaseChecker | None = None,
) -> FastAPI:
    return _create_app(
        _AppOverrides(
            engine=engine,
            runner=runner,
            market_sync=market_sync,
            backtest_service=backtest_service,
            condition_research_service=condition_research_service,
            portfolio_backtest_service=portfolio_backtest_service,
            strategy_discovery_service=strategy_discovery_service,
            strategy_job_backend=strategy_job_backend,
            strategy_fitness_service=strategy_fitness_service,
            individual_research_service=individual_research_service,
            swing_research_service=swing_research_service,
            factor_test_service=factor_test_service,
            factor_attribution_service=factor_attribution_service,
            history_compare_service=history_compare_service,
            instrument_lab_service=instrument_lab_service,
            screen_preset_service=screen_preset_service,
            research_preset_service=research_preset_service,
            candidate_library_service=candidate_library_service,
            stock_group_service=stock_group_service,
            local_market_data_service=local_market_data_service,
            market_data_store=market_data_store,
            market_data_adapter=market_data_adapter,
            strategy_worker_token=strategy_worker_token,
            indicator_cache=indicator_cache,
            indicator_precompute_service=indicator_precompute_service,
            auto_sync_enabled=auto_sync_enabled,
            auto_sync_interval_seconds=auto_sync_interval_seconds,
            strategy_tracking_enabled=strategy_tracking_enabled,
            pool_tracking_enabled=pool_tracking_enabled,
            strategy_tracking_interval_seconds=strategy_tracking_interval_seconds,
            release_checker=release_checker,
        )
    )


app = create_app()
