"""Private backend endpoints for the isolated strategy worker process."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Mapping
from typing import cast

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from aquest.market_data.store import MarketDataStoreError
from aquest.market_data.sync_session import shanghai_now
from aquest.strategy_discovery.job_store import DEFAULT_STALE_AFTER_SECONDS, JobOperation
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool.service import _BENCHMARK_VERSION_LIKE
from aquest.strategy_pool.signal_session import execution_cutoff, resolve_signal_session
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_scheduler import TRACKING_OPERATION
from aquest.strategy_pool.tracking_store import PoolTrackingStore

logger = logging.getLogger(__name__)

#: 单个跟踪快照的序列化上限。正常快照是几十 KB 的 JSON；worker token 泄漏时
#: 没有上限就可以一次次把共享卷写满。
MAX_SNAPSHOT_BLOB_BYTES = 8 * 1024 * 1024

router = APIRouter(
    prefix="/internal/strategy-worker",
    tags=["internal-strategy-worker"],
    include_in_schema=False,
)


class WorkerIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str = Field(min_length=1, max_length=128)

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        selected = value.strip()
        if not selected:
            raise ValueError("策略 worker ID 无效")
        return selected


class WorkerClaim(WorkerIdentity):
    operations: list[JobOperation] | None = None


class WorkerProgress(WorkerIdentity):
    phase: str | None = Field(default=None, max_length=120)
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    total_candidates: int | None = Field(default=None, ge=0)
    total_scanned: int | None = Field(default=None, ge=0)
    total_signals: int | None = Field(default=None, ge=0)
    errors: int | None = Field(default=None, ge=0)
    skipped: int | None = Field(default=None, ge=0)
    metadata: dict[str, object] | None = None


class WorkerResult(WorkerIdentity):
    result: dict[str, object]


class WorkerCancellation(WorkerIdentity):
    metadata: dict[str, object] | None = None


class WorkerFailure(WorkerIdentity):
    error: str = Field(min_length=1, max_length=500)
    error_code: str = Field(min_length=1, max_length=80)


def _check_snapshot_blob(entry: Mapping[str, object]) -> None:
    blob = entry.get("snapshot_blob")
    if isinstance(blob, str) and len(blob.encode("utf-8")) > MAX_SNAPSHOT_BLOB_BYTES:
        raise ValueError("跟踪快照内容过大")


class WorkerPoolCheckpoint(WorkerIdentity):
    entry: dict[str, object]

    @field_validator("entry")
    @classmethod
    def validate_entry(cls, value: dict[str, object]) -> dict[str, object]:
        _check_snapshot_blob(value)
        return value


class WorkerPoolTrackingBatch(WorkerIdentity):
    """一次上报多只标的的跟踪结果，落库合并成一个事务。"""

    entries: list[dict[str, object]] = Field(min_length=1, max_length=256)

    @field_validator("entries")
    @classmethod
    def validate_entries(cls, value: list[dict[str, object]]) -> list[dict[str, object]]:
        for entry in value:
            _check_snapshot_blob(entry)
        return value


def require_worker_token(request: Request) -> None:
    expected = str(getattr(request.app.state, "strategy_worker_token", "") or "")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="策略 worker 未配置认证凭据",
        )
    authorization = request.headers.get("authorization", "")
    scheme, separator, supplied = authorization.partition(" ")
    if (
        not separator
        or scheme.lower() != "bearer"
        or not supplied
        or not secrets.compare_digest(supplied, expected)
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未授权")


def _store(request: Request) -> PostgresStrategyJobStore:
    return cast(PostgresStrategyJobStore, request.app.state.strategy_job_store)


def _pool_store(request: Request) -> StrategyPoolStore:
    return cast(StrategyPoolStore, request.app.state.strategy_pool_store)


def _conflict(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


def _store_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="策略任务存储暂时被占用，请稍后重试",
    )


@router.post("/jobs/claim", dependencies=[Depends(require_worker_token)])
def claim_job(payload: WorkerClaim, request: Request) -> dict[str, object]:
    store = _store(request)
    try:
        store.recover_stale_running(stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS)
        job_id = store.claim_next(
            payload.worker_id, list(payload.operations) if payload.operations else None
        )
        if job_id is None:
            return {"job": None}
        return {"job": store.read_claimed_job(job_id, payload.worker_id)}
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/heartbeat", dependencies=[Depends(require_worker_token)])
def heartbeat_job(
    job_id: str,
    payload: WorkerIdentity,
    request: Request,
) -> dict[str, object]:
    try:
        state = _store(request).heartbeat(job_id, payload.worker_id)
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"state": state, "cancel_requested": state["cancel_requested"]}}


@router.post("/jobs/{job_id}/pool-entry", dependencies=[Depends(require_worker_token)])
def persist_pool_entry(
    job_id: str,
    payload: WorkerPoolCheckpoint,
    request: Request,
) -> dict[str, object]:
    try:
        claimed = _store(request).read_claimed_job(job_id, payload.worker_id)
        operation = claimed.get("request")
        envelope = operation if isinstance(operation, Mapping) else {}
        if envelope.get("operation") != "market_strategy_pool":
            raise ValueError("当前任务不是全市场策略池任务")
        if payload.entry.get("reset") is True:
            job_payload = envelope.get("payload")
            if (
                not isinstance(job_payload, Mapping)
                or job_payload.get("mode") != "full"
                or job_payload.get("rebuild") is not True
            ):
                raise ValueError("当前任务未授权清空重建策略池")
            state = claimed.get("state")
            if isinstance(state, Mapping) and state.get("cancel_requested"):
                raise ValueError("已取消的任务不能清空策略池")
        _pool_store(request).persist_worker_entry(payload.entry, source_job_id=job_id)
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"saved": True}}


class WorkerPoolEntryBatch(WorkerIdentity):
    entries: list[dict[str, object]] = Field(min_length=1, max_length=16)


@router.post("/jobs/{job_id}/pool-entry/batch", dependencies=[Depends(require_worker_token)])
def persist_pool_entries(
    job_id: str, payload: WorkerPoolEntryBatch, request: Request
) -> dict[str, object]:
    try:
        claimed = _store(request).read_claimed_job(job_id, payload.worker_id)
        envelope = claimed.get("request")
        if not isinstance(envelope, Mapping) or envelope.get("operation") != "market_strategy_pool":
            raise ValueError("当前任务不是全市场策略池任务")
        _pool_store(request).persist_worker_entries(payload.entries, source_job_id=job_id)
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"saved": True}}


@router.post("/jobs/{job_id}/pool-research-snapshot", dependencies=[Depends(require_worker_token)])
def pool_research_snapshot(
    job_id: str, payload: WorkerIdentity, request: Request
) -> dict[str, object]:
    try:
        claimed = _store(request).read_claimed_job(job_id, payload.worker_id)
        envelope = claimed.get("request")
        if not isinstance(envelope, Mapping) or envelope.get("operation") != "market_strategy_pool":
            raise ValueError("当前任务不是全市场策略池任务")
        store = request.app.state.market_data_store
        pool = _pool_store(request)
        snapshot: dict[str, object] = {
            "settings": pool.read_research_settings(),
            "entries": [],
            "prior": [],
            "summaries": [],
        }
        options = envelope.get("payload")
        options = options if isinstance(options, Mapping) else {}
        if options.get("mode", "full") == "full" and options.get("rebuild") is True:
            return {"data": snapshot}

        single = options.get("mode") == "single"
        market, code = str(options.get("market") or ""), str(options.get("code") or "")
        query = (
            "SELECT market, code, market_fingerprint, config_fingerprint, status, "
            "benchmark_json IS NOT NULL AND benchmark_json LIKE ?, updated_at "
            "FROM strategy_pool_entries"
        )
        parameters = [_BENCHMARK_VERSION_LIKE]
        if single:
            query += " WHERE market = ? AND code = ?"
            parameters.extend((market, code))
        with store.state_read_session() as connection:
            rows = connection.execute(query, parameters).fetchall()
        snapshot["prior"] = [[*row[:6], row[6].isoformat() if row[6] else None] for row in rows]
        if single:
            entry = pool.get(market, code)
            snapshot["entries"] = [entry] if entry is not None else []
        else:
            snapshot["entries"] = pool.list_entries()
            summaries = PoolTrackingStore(store).automatic_summaries()
            snapshot["summaries"] = [[*key, value] for key, value in summaries.items()]
        return {"data": snapshot}
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc


@router.post("/jobs/{job_id}/pool-tracking", dependencies=[Depends(require_worker_token)])
def persist_pool_tracking(
    job_id: str, payload: WorkerPoolCheckpoint, request: Request
) -> dict[str, object]:
    try:
        claimed = _store(request).read_claimed_job(job_id, payload.worker_id)
        envelope = claimed["request"]
        if (
            not isinstance(envelope, Mapping)
            or envelope.get("operation") != "market_strategy_pool_tracking"
        ):
            raise ValueError("当前任务不是策略池跟踪任务")
        tracks = PoolTrackingStore(request.app.state.market_data_store)
        entry = payload.entry
        if entry.get("error"):
            tracks.record_error(str(entry["version_id"]), str(entry["error"]))
            saved = False
        else:
            snapshot_blob = entry.get("snapshot_blob")
            summary = entry.get("summary")
            if not isinstance(snapshot_blob, str) or not isinstance(summary, Mapping):
                raise ValueError("跟踪快照必须是压缩块 + 摘要")
            saved = tracks.save_snapshot(
                str(entry["version_id"]), str(entry["signature"]), snapshot_blob, summary
            )
        return {"data": {"saved": saved}}
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except (ValueError, KeyError) as exc:
        raise _conflict(ValueError(str(exc))) from exc


@router.post(
    "/jobs/{job_id}/pool-tracking/batch",
    dependencies=[Depends(require_worker_token)],
)
def persist_pool_tracking_batch(
    job_id: str, payload: WorkerPoolTrackingBatch, request: Request
) -> dict[str, object]:
    """批量保存跟踪快照：扫描逐只算完就发过来，这里合成一个事务写库。

    返回的 ``saved`` 与传入顺序一一对应；带 ``error`` 的条目照旧走失败状态记录。
    单只上报那条接口保留不动（重跑单只等场景还在用）。
    """

    try:
        claimed = _store(request).read_claimed_job(job_id, payload.worker_id)
        envelope = claimed["request"]
        if (
            not isinstance(envelope, Mapping)
            or envelope.get("operation") != "market_strategy_pool_tracking"
        ):
            raise ValueError("当前任务不是策略池跟踪任务")
        tracks = PoolTrackingStore(request.app.state.market_data_store)
        pending: list[tuple[str, str, str, Mapping[str, object]]] = []
        positions: list[int] = []
        results: list[bool] = [False] * len(payload.entries)
        for index, entry in enumerate(payload.entries):
            if entry.get("error"):
                tracks.record_error(str(entry["version_id"]), str(entry["error"]))
                continue
            snapshot_blob = entry.get("snapshot_blob")
            summary = entry.get("summary")
            if not isinstance(snapshot_blob, str) or not isinstance(summary, Mapping):
                raise ValueError("跟踪快照必须是压缩块 + 摘要")
            positions.append(index)
            pending.append(
                (str(entry["version_id"]), str(entry["signature"]), snapshot_blob, summary)
            )
        for position, saved in zip(positions, tracks.save_snapshots(pending), strict=True):
            results[position] = saved
        return {"data": {"saved": results}}
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except (ValueError, KeyError) as exc:
        raise _conflict(ValueError(str(exc))) from exc


@router.post("/jobs/{job_id}/progress", dependencies=[Depends(require_worker_token)])
def update_job_progress(
    job_id: str,
    payload: WorkerProgress,
    request: Request,
) -> dict[str, object]:
    updates = payload.model_dump(exclude={"worker_id"}, exclude_unset=True, exclude_none=True)
    try:
        state = _store(request).update_from_worker(job_id, payload.worker_id, updates)
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"state": state, "cancel_requested": state["cancel_requested"]}}


def _queue_research_signal_refresh(request: Request, job_id: str) -> str | None:
    envelope = _store(request).read_request(job_id) or {}
    options = envelope.get("payload")
    if (
        envelope.get("operation") != "market_strategy_pool"
        or not isinstance(options, Mapping)
        or options.get("mode") != "full"
        or options.get("rebuild")
    ):
        return None
    store = request.app.state.market_data_store
    with store.state_read_session() as connection:
        pending = connection.execute(
            """
            SELECT 1 FROM pool_tracking_versions AS version
            JOIN strategy_pool_entries AS entry USING (market, code)
            WHERE entry.source_job_id = ? AND version.source = 'automatic'
              AND version.is_current AND version.status = 'pending'
            LIMIT 1
            """,
            [job_id],
        ).fetchone()
    if pending is None:
        return None
    session = resolve_signal_session(store)
    if session.scanned is None:
        return None
    # 上一交易日的信号只能在下一交易日 09:15 前生效。研究在盘中完成时，这个窗口
    # 已经过了：此时刷新只会用新策略重算一份已无法执行的历史信号，模拟盘也会
    # 把它按当天开盘价补成交。留到收盘后用户手动刷新（那时信号日推进到今天）。
    cutoff = execution_cutoff(store, session.scanned)
    if cutoff is not None and shanghai_now().replace(tzinfo=None) >= cutoff:
        logger.info(
            "研究完成时 %s 的信号执行窗口（%s 09:15）已过，跳过自动信号刷新",
            session.scanned,
            cutoff.date().isoformat(),
        )
        return None
    # Let the runner reuse unchanged versions when composing both complete boards.
    return cast(
        str,
        request.app.state.strategy_job_backend.submit(
            TRACKING_OPERATION,
            {
                "mode": "signals",
                "objective": "annual_return",
                "automatic": True,
                "as_of_date": session.scanned.isoformat(),
                "data_lag": session.lag,
                "research_job_id": job_id,
                # 研究完成后的自动刷新只补当前目标；另一套榜单等用户切过去再刷。
                "dual_objectives": False,
            },
            description="策略更新后刷新信号",
            worker_count=1,
            metadata={"mode": "signals", "phase_label": "排队等待跟踪通道"},
        ),
    )


@router.post("/jobs/{job_id}/complete", dependencies=[Depends(require_worker_token)])
def complete_job(
    job_id: str,
    payload: WorkerResult,
    request: Request,
) -> dict[str, object]:
    try:
        state = _store(request).write_result_from_worker(
            job_id,
            payload.worker_id,
            payload.result,
        )
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    followup = None
    if state["status"] == "completed" and payload.result.get("mode") == "full":
        try:
            followup = _queue_research_signal_refresh(request, job_id)
        except Exception:  # noqa: BLE001 - research is already committed
            logger.exception("策略研究已保存，但自动信号刷新提交失败，任务 %s", job_id)
    return {
        "data": {
            "state": state,
            "cancel_requested": state["cancel_requested"],
            **({"signal_refresh_job_id": followup} if followup else {}),
        }
    }


@router.post("/jobs/{job_id}/fail", dependencies=[Depends(require_worker_token)])
def fail_job(
    job_id: str,
    payload: WorkerFailure,
    request: Request,
) -> dict[str, object]:
    try:
        state = _store(request).fail_from_worker(
            job_id,
            payload.worker_id,
            payload.error,
            payload.error_code,
        )
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"state": state, "cancel_requested": state["cancel_requested"]}}


@router.post("/jobs/{job_id}/cancelled", dependencies=[Depends(require_worker_token)])
def cancel_job(
    job_id: str,
    payload: WorkerCancellation,
    request: Request,
) -> dict[str, object]:
    try:
        state = _store(request).cancel_from_worker(job_id, payload.worker_id, payload.metadata)
    except (MarketDataStoreError, OSError) as exc:
        raise _store_unavailable() from exc
    except ValueError as exc:
        raise _conflict(exc) from exc
    return {"data": {"state": state, "cancel_requested": state["cancel_requested"]}}


__all__ = ["router"]
