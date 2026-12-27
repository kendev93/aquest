"""Shared path types and app-state accessors for the strategy-pool routers."""

from __future__ import annotations

from typing import Annotated, Literal, cast

from fastapi import HTTPException, Path, Request

from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.job_backend import StrategyJobBackend
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool.store import Objective, StrategyPoolStore

JOB_DESCRIPTION = "全市场策略池研究"

MarketPath = Annotated[Literal["SH", "SZ"], Path(description="交易所：SH 或 SZ")]
CodePath = Annotated[str, Path(pattern=r"^\d{6}$", description="6 位证券代码")]
VersionIdPath = Annotated[str, Path(min_length=1, max_length=64)]


def _pool_store(request: Request) -> StrategyPoolStore:
    return cast(StrategyPoolStore, request.app.state.strategy_pool_store)


def _market_store(request: Request) -> MarketDataStore:
    return cast(MarketDataStore, request.app.state.market_data_store)


def _job_store(request: Request) -> PostgresStrategyJobStore:
    return cast(PostgresStrategyJobStore, request.app.state.strategy_job_store)


def _job_backend(request: Request) -> StrategyJobBackend:
    return cast(StrategyJobBackend, request.app.state.strategy_job_backend)


def _objective(value: str) -> Objective:
    if value not in {"annual_return", "sharpe"}:
        raise HTTPException(status_code=422, detail="优化目标必须是 annual_return 或 sharpe")
    return cast(Objective, value)


def _entry_or_404(market: str, code: str, request: Request) -> dict[str, object]:
    item = _pool_store(request).get(market, code)
    if item is None:
        raise HTTPException(status_code=404, detail="策略池中找不到这只股票")
    return item
