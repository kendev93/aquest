"""URL-level assembly: business routers plus the meta endpoints.

新增功能的路由注册集中在这里，``create_app`` 不再需要为每个新模块加两行。
业务路由统一挂 ``/api/v1``；策略 worker 的路由自带前缀，不重复加。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


def install_meta_endpoints(app: FastAPI) -> None:
    """Register the endpoints that are not part of the documented API surface."""

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        """进程活着即可；不代表迁移/初始化已完成。"""

        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False, response_model=None)
    async def readyz(request: Request) -> dict[str, object] | JSONResponse:
        """服务就绪：状态库拆分、池表初始化与启动期缓存维护都完成。

        worker 可以据此决定何时开始领取任务；与 healthz 分开，避免把「进程
        已启动」当成「库已经可以写」。
        """

        readiness = getattr(request.app.state, "readiness", None)
        stages = dict(readiness) if isinstance(readiness, dict) else {"process": "starting"}
        if not stages.get("ready"):
            return JSONResponse(
                status_code=503,
                content={"status": "starting", "stages": stages},
            )
        return {"status": "ready", "stages": stages}

    @app.get("/api/v1/authorization/status", include_in_schema=False, response_model=None)
    async def authorization_status() -> dict[str, object]:
        """Report that this installation does not gate features behind membership.

        The previous machine-bound licensing was removed together with
        the shared market-data integration.  Account-based sign-in is planned,
        so the endpoint stays in place and keeps its shape for existing clients.
        """

        return {
            "data": {
                "required": False,
                "available": True,
                "can_access_core": True,
                "access_state": "unrestricted",
                "message": "本机版不校验会员",
            }
        }


def install_routers(app: FastAPI) -> None:
    from .routers.candidate_library import router as candidate_library_router
    from .routers.condition_research import router as condition_research_router
    from .routers.data_transfer import router as data_transfer_router
    from .routers.factor_attribution import router as factor_attribution_router
    from .routers.factor_test import router as factor_test_router
    from .routers.formula_screen import router as formula_screen_router
    from .routers.history_compare import router as history_compare_router
    from .routers.individual_research import router as individual_research_router
    from .routers.instrument_lab import router as instrument_lab_router
    from .routers.jobs import router as jobs_router
    from .routers.market_data import router as market_data_router
    from .routers.pool_simulations import router as pool_simulations_router
    from .routers.portfolio_backtest import router as portfolio_backtest_router
    from .routers.release import router as release_router
    from .routers.research_presets import router as research_presets_router
    from .routers.screen_presets import router as screen_presets_router
    from .routers.settings import router as settings_router
    from .routers.stock_groups import router as stock_groups_router
    from .routers.strategies import router as strategies_router
    from .routers.strategy_discovery import router as strategy_discovery_router
    from .routers.strategy_fitness import router as strategy_fitness_router
    from .routers.strategy_pool import router as strategy_pool_router
    from .routers.strategy_worker import router as strategy_worker_router
    from .routers.swing_research import router as swing_research_router

    app.include_router(candidate_library_router, prefix="/api/v1")
    app.include_router(formula_screen_router, prefix="/api/v1")
    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(market_data_router, prefix="/api/v1")
    app.include_router(data_transfer_router, prefix="/api/v1")
    app.include_router(condition_research_router, prefix="/api/v1")
    app.include_router(factor_test_router, prefix="/api/v1")
    app.include_router(factor_attribution_router, prefix="/api/v1")
    app.include_router(history_compare_router, prefix="/api/v1")
    app.include_router(instrument_lab_router, prefix="/api/v1")
    app.include_router(individual_research_router, prefix="/api/v1")
    app.include_router(portfolio_backtest_router, prefix="/api/v1")
    app.include_router(research_presets_router, prefix="/api/v1")
    app.include_router(screen_presets_router, prefix="/api/v1")
    app.include_router(stock_groups_router, prefix="/api/v1")
    app.include_router(strategy_discovery_router, prefix="/api/v1")
    app.include_router(pool_simulations_router, prefix="/api/v1")
    app.include_router(strategy_pool_router, prefix="/api/v1")
    app.include_router(strategy_fitness_router, prefix="/api/v1")
    app.include_router(strategies_router, prefix="/api/v1")
    app.include_router(swing_research_router, prefix="/api/v1")
    app.include_router(release_router, prefix="/api/v1")
    app.include_router(settings_router, prefix="/api/v1")
    app.include_router(strategy_worker_router)
