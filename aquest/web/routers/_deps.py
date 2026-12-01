"""Typed accessors for application services stored on ``app.state``."""

from __future__ import annotations

from typing import cast

from fastapi import Request

from aquest.market_data.paths import ensure_local_path
from aquest.market_data.store import DuckDbMarketDataStore
from aquest.screening.jobs import ScreenJobRunner


def market_store(request: Request) -> DuckDbMarketDataStore:
    return cast(DuckDbMarketDataStore, request.app.state.market_data_store)


def job_runner(request: Request) -> ScreenJobRunner:
    return cast(ScreenJobRunner, request.app.state.screen_job_runner)


def require_universe_file(value: str) -> None:
    """Validate a browser-supplied universe file before the service reads it."""

    path = ensure_local_path(value, what="自定义股票列表文件")
    if not path.is_file():
        raise ValueError(f"自定义股票列表文件不存在: {value}")
