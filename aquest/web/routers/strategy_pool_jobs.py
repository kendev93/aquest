"""Strategy-pool job submission, polling, signal-gap and cancellation routes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from threading import Lock
from time import monotonic
from typing import Literal, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request, status

from aquest.market_data.store import MarketDataStoreError
from aquest.market_data.store_base import _WRITE_LOCK
from aquest.strategy_discovery.job_backend import StrategyJobBackend
from aquest.strategy_pool.signal_session import SignalSession, resolve_signal_session
from aquest.strategy_pool.tracking_scheduler import TRACKING_OPERATION
from aquest.strategy_pool.tracking_store import PoolTrackingStore

from ._errors import store_guard
from .strategy_pool_common import (
    JOB_DESCRIPTION,
    PoolJobRequest,
    _job_backend,
    _job_store,
    _market_store,
    _pool_store,
)

router = APIRouter()


def _pool_job_state(job_id: str, request: Request) -> dict[str, object]:
    try:
        envelope = _job_store(request).read_request(job_id)
        if envelope is None or envelope.get("operation") not in {
            "market_strategy_pool",
            TRACKING_OPERATION,
        }:
            raise HTTPException(status_code=404, detail="策略池任务不存在")
        state = _job_backend(request).get(job_id)
    except (MarketDataStoreError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail="策略池任务状态暂时无法读取，请稍后自动重试",
        ) from exc
    if state is None:
        raise HTTPException(status_code=404, detail="策略池任务不存在")
    return state


#: 任务状态轮询的进程内缓存。页面在任务运行期间每 1.5 秒问一次，每次都要为它开一条
#: 状态库只读连接，正好和扫描的写事务抢同一把跨进程锁（2026-11-05 一轮扫描期间 1,030
#: 次轮询）。缓存几秒足够让进度条照常走，跨进程的只读打开能少一大半；读库失败时退回
#: 上一份——写事务占着库的那几秒，页面只会慢一拍，不会变成 503。
_JOB_STATE_CACHE_TTL_SECONDS = 4.0
_JOB_STATE_CACHE_LIMIT = 8
_JOB_STATE_CACHE_LOCK = Lock()


def _job_state_cache(request: Request) -> dict[str, tuple[float, dict[str, object]]]:
    """每个 app 实例一份缓存；锁只保护字典本身，不跨 app 共享状态。"""

    with _JOB_STATE_CACHE_LOCK:
        cache = getattr(request.app.state, "strategy_pool_job_state_cache", None)
        if cache is None:
            cache = {}
            request.app.state.strategy_pool_job_state_cache = cache
        return cast(dict[str, tuple[float, dict[str, object]]], cache)


def _cached_pool_job_state(job_id: str, request: Request) -> dict[str, object]:
    cache = _job_state_cache(request)
    with _JOB_STATE_CACHE_LOCK:
        cached = cache.get(job_id)
    if cached is not None and monotonic() - cached[0] < _JOB_STATE_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        state = _pool_job_state(job_id, request)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE and cached is not None:
            return cached[1]
        raise
    with _JOB_STATE_CACHE_LOCK:
        cache[job_id] = (monotonic(), state)
        while len(cache) > _JOB_STATE_CACHE_LIMIT:
            oldest = min(cache, key=lambda key: cache[key][0])
            cache.pop(oldest, None)
    return state


@router.get("/signals/gap")
def signal_gap(
    request: Request, objective: Literal["annual_return", "sharpe"] | None = None
) -> dict[str, object]:
    """查指定目标的历史缺口；未指定时检查两个目标。"""

    with store_guard("暂时无法读取信号缺口"):
        store = _market_store(request)
        latest = resolve_signal_session(store).scanned
        if latest is None:
            return {"data": {"days": [], "latest": None}}
        predicate = " WHERE objective = ?" if objective else ""
        parameters = [objective] if objective else []
        required = 1 if objective else 2
        with store.state_read_session() as connection:
            last_rows = connection.execute(
                "SELECT objective, MAX(trade_date) FROM pool_simulation_signals"
                + predicate
                + " GROUP BY objective",
                parameters,
            ).fetchall()
            covered_rows = connection.execute(
                "SELECT trade_date, COUNT(DISTINCT objective) FROM pool_simulation_signals"
                + predicate
                + " GROUP BY trade_date",
                parameters,
            ).fetchall()
        last_days = [
            row[1] if isinstance(row[1], date) else date.fromisoformat(str(row[1])[:10])
            for row in last_rows
            if row[1] is not None
        ]
        if len(last_days) < required:
            return {"data": {"days": [], "latest": latest.isoformat()}}
        covered_through = min(last_days)
        covered = {
            (row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0])[:10])): int(
                row[1]
            )
            for row in covered_rows
        }
        days = [
            day.isoformat()
            for day in store.read_completed_trading_dates()
            if covered_through < day < latest and covered.get(day, 0) < required
        ]
        return {
            "data": {
                "days": days,
                "latest": latest.isoformat(),
                "covered_through": covered_through.isoformat(),
            }
        }


def _validate_pool_job_target(payload: PoolJobRequest, request: Request) -> None:
    """按任务模式校验本地行情是否具备可研究或可扫描的标的。"""

    if payload.mode == "single":
        try:
            ref = request.app.state.market_data_adapter.stock_ref(
                "", cast(Literal["SH", "SZ"], payload.market), cast(str, payload.code)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if getattr(ref, "instrument_type", "stock") != "stock":
            raise HTTPException(status_code=422, detail="策略池只支持 A 股股票")
        with _market_store(request).read_session() as connection:
            completed = connection.execute(
                """
                SELECT 1 FROM daily_bars
                WHERE market = ? AND code = ? AND instrument_type = 'stock'
                  AND bar_status = 'completed'
                LIMIT 1
                """,
                [payload.market, payload.code],
            ).fetchone()
        if completed is None:
            raise HTTPException(status_code=422, detail="这只股票没有已完成的本地日线")
    elif payload.mode == "full":
        refs = request.app.state.market_data_adapter.list_stock_refs(
            "", "all", instrument_types=("stock",)
        )
        if not refs:
            raise HTTPException(status_code=422, detail="本地行情没有可研究的 A 股日线")
        with _market_store(request).read_session() as connection:
            has_completed = connection.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM daily_bars
                    WHERE instrument_type = 'stock' AND bar_status = 'completed'
                )
                """
            ).fetchone()
        if not has_completed or not has_completed[0]:
            raise HTTPException(status_code=422, detail="本地行情没有已完成的 A 股日线")
    elif not _pool_store(request).has_entries():
        raise HTTPException(status_code=422, detail="策略池还没有完成研究，暂时没有可扫描的策略")


def _validate_signal_replay(
    payload: PoolJobRequest,
    request: Request,
    session: SignalSession,
) -> None:
    """校验回放日期不晚于最新已完成行情且当日有已完成日线。"""

    if payload.as_of_date is None:
        return
    if session.scanned is None or payload.as_of_date > session.scanned:
        raise HTTPException(status_code=422, detail="回放日期晚于最新已完成行情")
    with _market_store(request).read_session() as connection:
        completed_day = connection.execute(
            "SELECT 1 FROM daily_bars WHERE trade_date = ? AND bar_status = 'completed' LIMIT 1",
            [payload.as_of_date],
        ).fetchone()
    if completed_day is None:
        raise HTTPException(status_code=422, detail="该日期没有已完成的本地日线，无法回放")


def _find_active_tracking_job(
    payload: PoolJobRequest,
    active_tracking: Sequence[Mapping[str, object]],
) -> dict[str, object] | None:
    """同一标的 + 目标的初始化任务已在队列时返回复用响应。"""

    if not (payload.market and payload.code):
        return None
    # 同一标的 + 目标的初始化任务已经在队列里时直接复用：连点几次按钮
    # 不应该塞进多份一模一样的回放，去重由后端按策略版本兜底。
    for job in active_tracking:
        meta = job.get("metadata")
        if not isinstance(meta, Mapping):
            continue
        if (
            meta.get("market") == payload.market
            and meta.get("code") == payload.code
            and meta.get("objective") == payload.objective
        ):
            return {
                "data": {
                    "job_id": str(job.get("job_id") or ""),
                    "status": str(job.get("status") or "queued"),
                    "deduplicated": True,
                }
            }
    return None


def _submit_signal_tracking_job(
    payload: PoolJobRequest,
    request: Request,
    backend: StrategyJobBackend,
) -> dict[str, object]:
    """提交策略池双目标跟踪（信号扫描）任务，必要时复用已有任务。"""

    if payload.automatic:
        return {"data": {"job_id": "", "status": "completed", "skipped": True}}
    store = _market_store(request)
    session = resolve_signal_session(store)
    scanned = payload.as_of_date or session.scanned
    replayed = payload.as_of_date is not None
    _validate_signal_replay(payload, request, session)
    active_tracking = [
        j for j in backend.active_snapshots() if j.get("operation") == TRACKING_OPERATION
    ]
    deduplicated = _find_active_tracking_job(payload, active_tracking)
    if deduplicated is not None:
        return deduplicated
    target_ids = None
    if payload.market and payload.code:
        target_ids = PoolTrackingStore(store).current_version_ids(payload.market, payload.code)
    if active_tracking:
        raise HTTPException(status_code=409, detail="已有策略池跟踪任务正在运行")
    job_payload = payload.model_dump(exclude_none=True)
    job_payload.pop("as_of_date", None)
    job_id = backend.submit(
        TRACKING_OPERATION,
        {
            **job_payload,
            "as_of_date": scanned.isoformat() if scanned else None,
            "data_lag": session.lag,
            "replayed": replayed,
            "version_ids": target_ids,
        },
        description="策略池双目标跟踪",
        worker_count=1,
        metadata={
            "mode": "signals",
            "phase_label": "排队等待跟踪通道",
            "market": payload.market,
            "code": payload.code,
            "objective": payload.objective,
            "version_ids": list(target_ids or []),
        },
    )
    return {"data": {"job_id": job_id, "status": "queued"}}


def _submit_market_pool_job(
    payload: PoolJobRequest,
    request: Request,
    backend: StrategyJobBackend,
) -> dict[str, object]:
    """提交全市场/单股研究任务；同一时刻只允许一个研究任务排队或运行。"""

    # Serialize the durable daily check and submission, including simultaneous page entries.
    with _WRITE_LOCK:
        if payload.automatic:
            current = datetime.now(ZoneInfo("Asia/Shanghai"))
            start = datetime.combine(current.date(), time.min, tzinfo=current.tzinfo)
            with store_guard("每日扫描记录暂时无法读取", include_runtime=False):
                existing = _job_store(request).latest_pool_signal_attempt(
                    start.timestamp(), (start + timedelta(days=1)).timestamp()
                )
            if existing is not None:
                return {"data": {**existing, "skipped": True}}
        active = [
            item
            for item in backend.active_snapshots()
            if item.get("operation") == "market_strategy_pool"
        ]
        active_metadata = active[0].get("metadata") if len(active) == 1 else None
        can_queue_single_after_signal_scan = (
            payload.mode == "single"
            and isinstance(active_metadata, Mapping)
            and active_metadata.get("mode") == "signals"
        )
        if active and not can_queue_single_after_signal_scan:
            raise HTTPException(status_code=409, detail="已有全市场策略池任务正在运行")
        job_payload = payload.model_dump(exclude_none=True)
        with store_guard("策略池任务暂时无法提交", include_runtime=True):
            job_id = backend.submit(
                "market_strategy_pool",
                job_payload,
                description=JOB_DESCRIPTION,
                worker_count=1,
                metadata={"mode": payload.mode, "phase_label": "排队等待策略 worker"},
            )
        return {"data": {"job_id": job_id, "status": "queued"}}


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
def create_strategy_pool_job(payload: PoolJobRequest, request: Request) -> dict[str, object]:
    backend = _job_backend(request)
    _validate_pool_job_target(payload, request)
    if payload.mode == "signals":
        return _submit_signal_tracking_job(payload, request, backend)
    return _submit_market_pool_job(payload, request, backend)


@router.get("/jobs")
def list_strategy_pool_jobs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    with store_guard("策略池任务历史暂不可用", include_runtime=False):
        return {
            "data": _job_store(request).list_market_strategy_pool_history(
                limit=limit, offset=offset
            )
        }


@router.get("/signal-days")
def list_pool_signal_days(request: Request) -> dict[str, object]:
    """可以回看的信号交易日：每个交易日一份（当天最后一次成功扫描），最多 10 个交易日。

    信号面板默认显示最新那一天，选这里给出的日期就能回看；结果本身由 ``/jobs/{job_id}``
    取，形状和当天那份完全一样。
    """

    with store_guard("信号交易日列表暂不可用", include_runtime=False):
        return {"data": {"items": _job_store(request).pool_signal_days()}}


@router.get("/jobs/stats")
def get_strategy_pool_job_stats(request: Request) -> dict[str, object]:
    """按模式汇总最近终态任务的耗时。

    单独一个接口而不是塞进列表：列表每页只有 20 条且几乎全是十分钟一次的信号
    扫描，平均时长必须按模式各取最近若干条终态任务，跟分页无关。必须注册在
    ``/jobs/{job_id}`` 之前，否则 stats 会被当成 job_id。
    """

    with store_guard("策略池任务统计暂不可用", include_runtime=False):
        return {"data": _job_store(request).market_pool_job_stats()}


@router.get("/jobs/{job_id}")
def get_strategy_pool_job(job_id: str, request: Request) -> dict[str, object]:
    state = _cached_pool_job_state(job_id, request)
    try:
        result = (
            _job_backend(request).result(job_id) if state.get("status") == "completed" else None
        )
    except (MarketDataStoreError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail="策略池任务结果暂时无法读取，请稍后自动重试",
        ) from exc
    return {"data": {**state, "result": result}}


@router.post("/jobs/{job_id}/cancel")
def cancel_strategy_pool_job(job_id: str, request: Request) -> dict[str, object]:
    _pool_job_state(job_id, request)
    with store_guard("策略池取消请求暂不可用", include_runtime=False):
        cancelled = _job_backend(request).cancel(job_id)
    if cancelled:
        # 取消后别再让最长 4 秒的状态缓存把旧 running/cancel_requested=false
        # 喂给前端，进度条会表现为「点了取消没反应」。
        cache = _job_state_cache(request)
        with _JOB_STATE_CACHE_LOCK:
            cache.pop(job_id, None)
    return {"data": {"cancelled": cancelled}}
