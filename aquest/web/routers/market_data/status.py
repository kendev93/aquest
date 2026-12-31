"""Read-only endpoints describing what the backend can do and what it holds.

``/store`` 是前端各页判断「有没有行情」的入口，所以它对行情库异常要降级成
503 文案而不是抛栈。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from aquest.market_data.benchmark import (
    BENCHMARK_LABEL,
    BENCHMARK_SPECS,
    BENCHMARK_SYMBOL,
    BENCHMARK_SYNC_META_KEY,
    BenchmarkSpec,
)
from aquest.market_data.market_caps import MARKET_CAP_SYNC_META_KEY
from aquest.market_data.store import MarketDataStoreError

from ._shared import _market_status, _runner, _service, _storage_error_message, _store

router = APIRouter(tags=["market-data"])


def _iso(value: object) -> str | None:
    if value is None:
        return None
    formatter = getattr(value, "isoformat", None)
    return formatter() if callable(formatter) else str(value)


def _benchmark_status(request: Request) -> dict[str, object]:
    """模拟盘对比基准（510300 与 159941 前复权）的本地覆盖与最近一次同步结果。

    覆盖范围取自 ``benchmark_daily``，同步结果取自 ``data_meta``：只有覆盖到哪一天，
    用户看不出「今天该刷却没刷成功」；只有任务结果又会被下一次成功刷新盖掉，
    所以两份都要带上，页面上才能把失败明示出来。顶层字段保留主基准（510300）
    的覆盖，``series`` 给出全部基准的逐项覆盖。
    """

    def empty_series(spec: BenchmarkSpec) -> dict[str, object]:
        return {
            "symbol": spec.symbol,
            "label": spec.label,
            "rows": 0,
            "start": None,
            "end": None,
            "fetched_at": None,
        }

    empty_primary: dict[str, object] = {
        "symbol": BENCHMARK_SYMBOL,
        "label": BENCHMARK_LABEL,
        "rows": 0,
        "start": None,
        "end": None,
        "fetched_at": None,
        "last_sync": None,
        "series": [empty_series(spec) for spec in BENCHMARK_SPECS],
    }
    series: list[dict[str, object]] = []
    try:
        with _store(request).read_session() as connection:
            for spec in BENCHMARK_SPECS:
                row = connection.execute(
                    "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), MAX(fetched_at)"
                    " FROM benchmark_daily WHERE symbol = ?",
                    [spec.symbol],
                ).fetchone()
                count, start, end, fetched = row if row is not None else (0, None, None, None)
                series.append(
                    {
                        "symbol": spec.symbol,
                        "label": spec.label,
                        "rows": int(count or 0),
                        "start": _iso(start),
                        "end": _iso(end),
                        "fetched_at": _iso(fetched),
                    }
                )
            meta = connection.execute(
                "SELECT value FROM data_meta WHERE key = ?",
                [BENCHMARK_SYNC_META_KEY],
            ).fetchone()
    except (OSError, RuntimeError):
        # 旧库还没有基准表：当作「尚未同步」，不能让仓库状态整页 503。
        return empty_primary
    last_sync: dict[str, object] | None = None
    if meta:
        try:
            parsed = json.loads(str(meta[0]))
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            last_sync = parsed
    primary = series[0]
    return {
        **empty_primary,
        "symbol": primary["symbol"],
        "label": primary["label"],
        "rows": primary["rows"],
        "start": primary["start"],
        "end": primary["end"],
        "fetched_at": primary["fetched_at"],
        "last_sync": last_sync,
        "series": series,
    }


def _market_cap_status(request: Request) -> dict[str, object]:
    """按日历史市值表的覆盖范围与最近一次同步结果。"""

    empty: dict[str, object] = {"start": None, "end": None, "last_sync": None}
    try:
        with _store(request).read_session() as connection:
            row = connection.execute(
                "SELECT MIN(trade_date), MAX(trade_date) FROM market_cap_daily"
            ).fetchone()
            meta = connection.execute(
                "SELECT value FROM data_meta WHERE key = ?",
                [MARKET_CAP_SYNC_META_KEY],
            ).fetchone()
    except (OSError, RuntimeError):
        return empty
    last_sync: dict[str, object] | None = None
    if meta:
        try:
            parsed = json.loads(str(meta[0]))
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            last_sync = parsed
    return {
        "start": _iso(row[0]) if row is not None else None,
        "end": _iso(row[1]) if row is not None else None,
        "last_sync": last_sync,
    }


@router.get("/capabilities", response_model=None)
def market_data_capabilities(request: Request) -> dict[str, object]:
    service = _service(request)
    method = getattr(service, "provider_capabilities", None)
    if callable(method):
        capabilities = method()
        if isinstance(capabilities, dict):
            return {"data": capabilities}
    return {
        "data": {
            "default_provider": "eastmoney",
            "instrument_count": 0,
            "providers": {},
        }
    }


@router.get("/store", response_model=None)
def market_data_store_status(request: Request) -> dict[str, object] | JSONResponse:
    try:
        data = _market_status(request).to_dict()
        data["market_data_source"] = "aquest"
        data["market_data_read_only"] = False
        data["market_data_write_target"] = "aquest"
        data["full_market_sync_supported"] = False
        data["market_sync_lock"] = None
        data["benchmark"] = _benchmark_status(request)
        data["market_cap"] = _market_cap_status(request)
        auto_sync_job_id = getattr(request.app.state, "auto_sync_job_id", None)
        if auto_sync_job_id:
            auto_sync_state = _runner(request).get(auto_sync_job_id)
            if auto_sync_state is None or auto_sync_state.status in {
                "completed",
                "failed",
                "cancelled",
            }:
                auto_sync_job_id = None
        data["auto_sync_job_id"] = auto_sync_job_id
        data["auto_sync_enabled"] = bool(getattr(request.app.state, "auto_sync_enabled", False))
        data["auto_sync_interval_seconds"] = getattr(
            request.app.state,
            "auto_sync_interval_seconds",
            None,
        )
        return {"data": data}
    except (MarketDataStoreError, OSError, RuntimeError) as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "code": "market_data_store_error",
                    "message": _storage_error_message(exc),
                }
            },
        )
