"""PostgreSQL-backed strategy task records, written only by the API process."""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import cast

from aquest.market_data.pool_simulation_schema import ARCHIVE_DDL
from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore
from aquest.strategy_pool.simulation_archive import (
    archive_simulation_signals,
    backfill_simulation_signals,
    enrich_archive_holdings,
)

from .job_store import (
    DEFAULT_STALE_AFTER_SECONDS,
    JobOperation,
    JobStatus,
    StrategyJobStore,
    _initial_state,
    is_job_operation,
)
from .job_store_codec import (
    _TERMINAL_STATUSES as _TERMINAL_STATUSES,
)
from .job_store_codec import (
    _VALID_STATUSES as _VALID_STATUSES,
)
from .job_store_codec import (
    _WORKER_PROGRESS_FIELDS as _WORKER_PROGRESS_FIELDS,
)
from .job_store_codec import (
    MAX_CLAIM_REQUEUES as MAX_CLAIM_REQUEUES,
)
from .job_store_codec import (
    POOL_SIGNAL_HISTORY_DAYS as POOL_SIGNAL_HISTORY_DAYS,
)
from .job_store_codec import (
    POOL_STATS_MODES as POOL_STATS_MODES,
)
from .job_store_codec import (
    POOL_STATS_SAMPLE_LIMIT as POOL_STATS_SAMPLE_LIMIT,
)
from .job_store_codec import (
    _candidate_metric as _candidate_metric,
)
from .job_store_codec import (
    _dump_json as _dump_json,
)
from .job_store_codec import (
    _duration_between as _duration_between,
)
from .job_store_codec import (
    _iso_timestamp as _iso_timestamp,
)
from .job_store_codec import (
    _load_object as _load_object,
)
from .job_store_codec import (
    _mapping_or_empty as _mapping_or_empty,
)
from .job_store_codec import (
    _number as _number,
)
from .job_store_codec import (
    _optional_float as _optional_float,
)
from .job_store_codec import (
    _optional_int as _optional_int,
)
from .job_store_codec import (
    _sequence_of_mappings as _sequence_of_mappings,
)
from .job_store_codec import (
    _validate_worker_id as _validate_worker_id,
)
from .job_store_pool_queries import _JobPoolQueriesMixin
from .job_store_summaries import (
    _pool_history_summary as _pool_history_summary,
)
from .job_store_summaries import (
    _pool_mode_stats as _pool_mode_stats,
)
from .job_store_summaries import (
    _risk_optimization_history_summary as _risk_optimization_history_summary,
)
from .job_store_summaries import (
    _round_mean as _round_mean,
)
from .job_store_summaries import (
    _round_median as _round_median,
)
from .job_store_summaries import (
    _round_weighted_mean as _round_weighted_mean,
)
from .job_store_summaries import (
    _round_weighted_median as _round_weighted_median,
)


class PostgresStrategyJobStore(_JobPoolQueriesMixin):
    """Persist job envelopes, progress, cancellation and results in the app DB."""

    def __init__(self, store: MarketDataStore) -> None:
        self._store = store

    def initialize(self, legacy_root: str | Path | None = None) -> int:
        """Initialize the schema and idempotently import legacy JSON jobs."""

        with self._transaction() as connection:
            connection.execute(ARCHIVE_DDL)
            columns = connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'strategy_jobs' AND table_schema = current_schema()"
            ).fetchall()
            if not any(row[0] == "has_result" for row in columns):
                connection.execute(
                    "ALTER TABLE strategy_jobs ADD COLUMN has_result BOOLEAN DEFAULT FALSE"
                )
                connection.execute(
                    "UPDATE strategy_jobs SET has_result = TRUE WHERE result_json IS NOT NULL"
                )
            backfill_simulation_signals(connection)
            enrich_archive_holdings(connection)
        if legacy_root is None:
            return 0
        return self.import_legacy_jobs(legacy_root)

    def create(
        self,
        job_id: str,
        *,
        operation: JobOperation,
        payload: Mapping[str, object],
        description: str,
        worker_count: int | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        StrategyJobStore._validate_job_id(job_id)
        if not is_job_operation(operation):
            raise ValueError("策略任务类型无效")
        now = time.time()
        request = {
            "job_id": job_id,
            "operation": operation,
            "payload": dict(payload),
            "description": description,
        }
        state = _initial_state(
            job_id,
            description=description,
            worker_count=worker_count,
            created_at=now,
            metadata=metadata,
        )
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM strategy_jobs WHERE job_id = ?", [job_id]
            ).fetchone()
            if existing is not None:
                raise ValueError("策略任务 ID 已存在")
            connection.execute(
                """
                INSERT INTO strategy_jobs (
                    job_id, operation, request_json, state_json, status,
                    cancel_requested, created_at, heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', FALSE, ?, ?, ?)
                """,
                [
                    job_id,
                    operation,
                    _dump_json(request),
                    _dump_json(state),
                    now,
                    now,
                    now,
                ],
            )

    def read_request(self, job_id: str) -> dict[str, object] | None:
        StrategyJobStore._validate_job_id(job_id)
        with self._read_connection() as connection:
            row = connection.execute(
                "SELECT request_json FROM strategy_jobs WHERE job_id = ?", [job_id]
            ).fetchone()
        return _load_object(row[0]) if row else None

    def read_state(self, job_id: str) -> dict[str, object] | None:
        StrategyJobStore._validate_job_id(job_id)
        with self._read_connection() as connection:
            row = connection.execute(
                "SELECT state_json, cancel_requested FROM strategy_jobs WHERE job_id = ?",
                [job_id],
            ).fetchone()
        if row is None:
            return None
        state = _load_object(row[0])
        metadata = state.get("metadata")
        state["metadata"] = dict(metadata) if isinstance(metadata, Mapping) else {}
        state["cancel_requested"] = bool(row[1])
        return state

    def list_snapshots(self) -> list[dict[str, object]]:
        """Return all job states for migration checks and operator diagnostics."""

        with self._read_connection() as connection:
            rows = connection.execute(
                "SELECT operation, state_json, cancel_requested "
                "FROM strategy_jobs ORDER BY created_at, job_id"
            ).fetchall()
        snapshots: list[dict[str, object]] = []
        for operation, raw_state, cancel_requested in rows:
            state = _load_object(raw_state)
            state["operation"] = operation
            state["cancel_requested"] = bool(cancel_requested)
            snapshots.append(state)
        return snapshots

    def active_snapshots(
        self,
        descriptions: Iterable[str] | None = None,
    ) -> list[dict[str, object]]:
        allowed = frozenset(descriptions) if descriptions is not None else None
        with self._read_connection() as connection:
            rows = connection.execute(
                """
                SELECT operation, state_json, cancel_requested
                FROM strategy_jobs
                WHERE status IN ('queued', 'running')
                ORDER BY created_at, job_id
                """
            ).fetchall()
        snapshots: list[dict[str, object]] = []
        for operation, raw_state, cancel_requested in rows:
            state = _load_object(raw_state)
            if allowed is not None and state.get("description") not in allowed:
                continue
            state["operation"] = operation
            state["cancel_requested"] = bool(cancel_requested)
            snapshots.append(state)
        return snapshots

    def read_result(self, job_id: str) -> dict[str, object] | None:
        StrategyJobStore._validate_job_id(job_id)
        with self._read_connection() as connection:
            row = connection.execute(
                "SELECT result_json FROM strategy_jobs WHERE job_id = ?", [job_id]
            ).fetchone()
        return _load_object(row[0]) if row and row[0] is not None else None

    def claim_next(
        self, worker_id: str | None = None, operations: list[str] | None = None
    ) -> str | None:
        selected_worker = _validate_worker_id(worker_id or "local-worker")
        self.recover_stale_running(stale_after_seconds=DEFAULT_STALE_AFTER_SECONDS)
        now = time.time()
        with self._transaction() as connection:
            operation_clause = (
                (" AND operation IN (" + ",".join("?" for _ in operations) + ")")
                if operations
                else ""
            )
            # 先把"认领响应丢失"的那一次重放出去：worker 只在空闲时才 claim，所以绑在它
            # 名下、状态还是 running 且**从未续租**的任务必然是后端已提交认领、响应没回到
            # worker 的那一次。不先把它交回去，这个任务就永远没人执行（后续 claim 只找 queued），
            # 最后被 stale 扫描判成「worker 已停止」，用户看到的是一次几分钟的空等加一次手动重试。
            # 只认"从未续租"的：同一个容器里可能跑着多个共用 hostname 的 worker 进程，正在被
            # 正常执行的任务（已经续过租）不能重复发给第二个进程。已被要求取消的也不重放——
            # 它注定要结束，占着一次 claim 会把队列里真正的任务饿住（取消由 stale 回收退回队列
            # 后，领到它的人按普通任务一样收尾）。
            replay_rows = connection.execute(
                "SELECT job_id, state_json FROM strategy_jobs "
                "WHERE status='running' AND worker_id=? AND NOT cancel_requested"
                + operation_clause
                + " ORDER BY heartbeat_at,job_id",
                [selected_worker, *(operations or [])],
            ).fetchall()
            for replay_row in replay_rows:
                replay_state = _load_object(replay_row[1])
                if replay_state.get("renewed_at") is None:
                    return str(replay_row[0])
            claimed = connection.execute(
                "SELECT aquest_claim_strategy_job(?, ?, ?)",
                [selected_worker, operations or [], now],
            ).fetchone()
            return str(claimed[0]) if claimed and claimed[0] else None

    def read_claimed_job(self, job_id: str, worker_id: str) -> dict[str, object]:
        StrategyJobStore._validate_job_id(job_id)
        selected_worker = _validate_worker_id(worker_id)
        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT request_json, state_json, cancel_requested, worker_id
                FROM strategy_jobs WHERE job_id = ?
                """,
                [job_id],
            ).fetchone()
        if row is None or row[3] != selected_worker:
            raise ValueError("策略任务 worker 不匹配")
        request = _load_object(row[0])
        state = _load_object(row[1])
        state["cancel_requested"] = bool(row[2])
        return {"job_id": job_id, "request": request, "state": state}

    def update(
        self,
        job_id: str,
        fields: Mapping[str, object] | None = None,
        **updates: object,
    ) -> None:
        StrategyJobStore._validate_job_id(job_id)
        explicit = {**dict(fields or {}), **updates}
        with self._transaction() as connection:
            row = self._select_state(connection, job_id)
            if row is None:
                raise ValueError("策略任务不存在")
            self._save_state(connection, job_id, row, explicit)

    def update_from_worker(
        self,
        job_id: str,
        worker_id: str,
        fields: Mapping[str, object] | None = None,
        **updates: object,
    ) -> dict[str, object]:
        explicit = {**dict(fields or {}), **updates}
        if not explicit.keys() <= _WORKER_PROGRESS_FIELDS:
            raise ValueError("策略 worker 进度字段无效")
        if explicit.get("status", "running") != "running":
            raise ValueError("终态必须通过对应的 worker 操作提交")
        now = time.time()
        explicit["status"] = "running"
        explicit["heartbeat_at"] = now
        return self._update_from_worker(job_id, worker_id, explicit)

    def heartbeat(self, job_id: str, worker_id: str) -> dict[str, object]:
        return self._update_from_worker(job_id, worker_id, {"heartbeat_at": time.time()})

    def request_cancel(self, job_id: str) -> bool:
        StrategyJobStore._validate_job_id(job_id)
        now = time.time()
        with self._transaction() as connection:
            row = self._select_state(connection, job_id)
            if row is None or str(row[1]) in _TERMINAL_STATUSES:
                return False
            state = _load_object(row[0])
            state.update(phase="cancelling", cancel_requested=True)
            connection.execute(
                """
                UPDATE strategy_jobs
                SET state_json = ?, cancel_requested = TRUE, updated_at = ?
                WHERE job_id = ?
                """,
                [_dump_json(state), now, job_id],
            )
            return True

    def is_cancel_requested(self, job_id: str) -> bool:
        StrategyJobStore._validate_job_id(job_id)
        with self._read_connection() as connection:
            row = connection.execute(
                "SELECT cancel_requested FROM strategy_jobs WHERE job_id = ?", [job_id]
            ).fetchone()
        return bool(row[0]) if row else False

    def write_result(self, job_id: str, result: Mapping[str, object]) -> None:
        StrategyJobStore._validate_job_id(job_id)
        self._complete(job_id, result, worker_id=None)

    def write_result_from_worker(
        self,
        job_id: str,
        worker_id: str,
        result: Mapping[str, object],
    ) -> dict[str, object]:
        state = self._complete(job_id, result, worker_id=worker_id)
        if state is None:
            raise RuntimeError("策略任务结果未提交")
        return state

    def fail_from_worker(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        error_code: str,
    ) -> dict[str, object]:
        now = time.time()
        return self._finish_from_worker(
            job_id,
            worker_id,
            status="failed",
            fields={"error": error[:500], "error_code": error_code[:80]},
            now=now,
        )

    def cancel_from_worker(
        self, job_id: str, worker_id: str, metadata: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        return self._finish_from_worker(
            job_id,
            worker_id,
            status="cancelled",
            fields={
                "error": "策略实验已取消",
                "error_code": "cancelled",
                **({"metadata": dict(metadata)} if metadata is not None else {}),
            },
            now=time.time(),
        )

    def recover_stale_running(self, *, stale_after_seconds: float) -> list[str]:
        if stale_after_seconds <= 0:
            raise ValueError("策略任务 stale 时间必须大于 0")
        now = time.time()
        cutoff = now - stale_after_seconds
        with self._read_connection() as connection:
            # 只问「有没有过期行」，不把全部 running 的 heartbeat 读回 Python：
            # 判定交给 SQL，续租中的任务连候选集都进不去。
            expired = connection.execute(
                "SELECT 1 FROM strategy_jobs WHERE status = 'running' AND heartbeat_at < ? LIMIT 1",
                [cutoff],
            ).fetchone()
        if expired is None:
            return []

        recovered: list[str] = []
        with self._transaction() as connection:
            rows = connection.execute(
                "SELECT job_id, state_json, heartbeat_at FROM strategy_jobs "
                "WHERE status = 'running' AND heartbeat_at < ? "
                "ORDER BY created_at, job_id FOR UPDATE SKIP LOCKED",
                [cutoff],
            ).fetchall()
            for raw_job_id, raw_state, heartbeat_at in rows:
                if not isinstance(heartbeat_at, (int, float)):
                    continue
                if now - float(heartbeat_at) <= stale_after_seconds:
                    continue
                job_id = str(raw_job_id)
                state = _load_object(raw_state)
                requeues = int(_number(state.get("claim_requeues"), 0.0))
                # 认领后一次都没续租：这不是"跑一半死了"，而是认领的响应丢在网络上——后端已经
                # 把任务标成 running 并绑了 worker_id，worker 却没拿到 job_id，于是这个任务永远
                # 没人执行（后续 claim 只找 queued），到点被判死，用户白等几分钟再手动重提。
                # 退回队列让任何 worker 重新领走；超过上限才判死，避免网络持续故障时的无限循环。
                if state.get("renewed_at") is None and requeues < MAX_CLAIM_REQUEUES:
                    state.update(
                        status="queued",
                        phase="queued",
                        claimed_at=None,
                        heartbeat_at=now,
                        finished_at=None,
                        claim_requeues=requeues + 1,
                        note="上一次认领的响应没有回到 worker，任务已退回队列重新排队",
                    )
                    connection.execute(
                        "UPDATE strategy_jobs SET status = 'queued', worker_id = NULL, "
                        "state_json = ?, heartbeat_at = ?, updated_at = ? "
                        "WHERE job_id = ? AND status = 'running'",
                        [_dump_json(state), now, now, job_id],
                    )
                    recovered.append(job_id)
                    continue
                state.update(
                    status="failed",
                    phase="failed",
                    error="策略实验 worker 已停止，任务未自动重试",
                    error_code="worker_stale",
                    finished_at=now,
                )
                connection.execute(
                    "UPDATE strategy_jobs SET status = 'failed', state_json = ?, updated_at = ? "
                    "WHERE job_id = ? AND status = 'running'",
                    [_dump_json(state), now, job_id],
                )
                recovered.append(job_id)
        return recovered

    def import_legacy_jobs(self, legacy_root: str | Path) -> int:
        root = Path(legacy_root).expanduser()
        if not root.is_dir():
            return 0
        legacy_store = StrategyJobStore(root)
        records = legacy_store.iter_records()
        prepared: list[tuple[object, ...]] = []
        for job_id, request, state, result in records:
            operation = request.get("operation")
            status = state.get("status")
            if not is_job_operation(operation) or status not in _VALID_STATUSES:
                raise ValueError(f"旧策略任务记录无效: {job_id}")
            if request.get("job_id") != job_id or state.get("job_id") != job_id:
                raise ValueError(f"旧策略任务 ID 不一致: {job_id}")
            created_at = _number(state.get("created_at"), time.time())
            heartbeat_at = _number(state.get("heartbeat_at"), created_at)
            prepared.append(
                (
                    job_id,
                    operation,
                    _dump_json(request),
                    _dump_json(state),
                    _dump_json(result) if result is not None else None,
                    result is not None,
                    status,
                    bool(state.get("cancel_requested")),
                    None,
                    created_at,
                    heartbeat_at,
                    time.time(),
                )
            )
        if not prepared:
            return 0
        with self._transaction() as connection:
            before_row = connection.execute("SELECT COUNT(*) FROM strategy_jobs").fetchone()
            if before_row is None:
                raise RuntimeError("策略任务计数查询失败")
            before = int(before_row[0])
            connection.executemany(
                """
                INSERT INTO strategy_jobs (
                    job_id, operation, request_json, state_json, result_json, has_result,
                    status, cancel_requested, worker_id, created_at, heartbeat_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (job_id) DO NOTHING
                """,
                prepared,
            )
            after_row = connection.execute("SELECT COUNT(*) FROM strategy_jobs").fetchone()
            if after_row is None:
                raise RuntimeError("策略任务计数查询失败")
            after = int(after_row[0])
        return after - before

    def _update_from_worker(
        self,
        job_id: str,
        worker_id: str,
        fields: Mapping[str, object],
    ) -> dict[str, object]:
        StrategyJobStore._validate_job_id(job_id)
        selected_worker = _validate_worker_id(worker_id)
        now = time.time()
        with self._store.state_write_transaction(operation="策略任务进度或心跳") as connection:
            progress = {
                key: value for key, value in fields.items() if key not in {"status", "heartbeat_at"}
            }
            updated = connection.execute(
                "SELECT state_json FROM aquest_update_strategy_progress(?, ?, ?::jsonb, ?)",
                [job_id, selected_worker, _dump_json(progress), now],
            ).fetchone()
            if updated is None:
                raise ValueError("策略任务 worker（owner）不匹配或状态已变化，已丢弃本次心跳")
            return _load_object(updated[0])

    def _finish_from_worker(
        self,
        job_id: str,
        worker_id: str,
        *,
        status: JobStatus,
        fields: Mapping[str, object],
        now: float,
    ) -> dict[str, object]:
        StrategyJobStore._validate_job_id(job_id)
        selected_worker = _validate_worker_id(worker_id)
        with self._transaction() as connection:
            row = self._select_state(connection, job_id)
            if row is None or row[3] != selected_worker or row[1] != "running":
                raise ValueError("策略任务 worker 不匹配或任务已结束")
            cancelled_during_failure = status == "failed" and bool(row[2])
            final_status: JobStatus = "cancelled" if cancelled_during_failure else status
            final_fields = (
                {"error": "策略实验已取消", "error_code": "cancelled"}
                if cancelled_during_failure
                else dict(fields)
            )
            updates = {
                **final_fields,
                "status": final_status,
                "phase": final_status,
                "finished_at": now,
            }
            self._save_state(connection, job_id, row, updates, guarded=True)
        state = self.read_state(job_id)
        if state is None:
            raise ValueError("策略任务不存在")
        return state

    def _complete(
        self,
        job_id: str,
        result: Mapping[str, object],
        *,
        worker_id: str | None,
    ) -> dict[str, object] | None:
        now = time.time()
        with self._transaction() as connection:
            row = self._select_state(connection, job_id)
            if row is None:
                raise ValueError("策略任务不存在")
            if worker_id is not None and (
                row[3] != _validate_worker_id(worker_id) or row[1] != "running"
            ):
                raise ValueError("策略任务 worker 不匹配或任务已结束")
            state = _load_object(row[0])
            cancel_requested = bool(row[2])
            final_status = "cancelled" if cancel_requested else "completed"
            state.update(
                status=final_status,
                phase=final_status,
                cancel_requested=cancel_requested,
                error=None,
                error_code=None,
                finished_at=state.get("finished_at") or now,
            )
            if not cancel_requested:
                state["progress"] = 1.0
                if row[4] == "market_strategy_pool_tracking":
                    envelope = connection.execute(
                        "SELECT request_json FROM strategy_jobs WHERE job_id = ?", [job_id]
                    ).fetchone()
                    if envelope:
                        archive_simulation_signals(
                            connection,
                            job_id,
                            _load_object(envelope[0]),
                            result,
                            market_store=self._store,
                        )
            changes = result.get("strategy_changes")
            if row[4] == "market_strategy_pool" and isinstance(changes, Mapping):
                # 随结果一起提交，避免最终进度上报超时时历史缺少已落库成果。
                state["metadata"] = {
                    **_mapping_or_empty(state.get("metadata")),
                    "strategy_changes": dict(changes),
                    "unpersisted_entries": result.get("unpersisted_entries"),
                }
            # worker 提交结果时同样用条件 UPDATE 兜住 owner 变化：即便 SELECT
            # 之后任务被 stale 回收/重新认领，旧 worker 的结果也不能覆盖新属主。
            guard_sql = " AND status = 'running' AND worker_id = ?" if worker_id is not None else ""
            guard_params: list[object] = (
                [_validate_worker_id(worker_id)] if worker_id is not None else []
            )
            returning_sql = " RETURNING job_id" if worker_id is not None else ""
            cursor = connection.execute(
                f"""
                UPDATE strategy_jobs
                SET status = ?, state_json = ?, result_json = ?, has_result = ?, updated_at = ?
                WHERE job_id = ?{guard_sql}{returning_sql}
                """,
                [
                    final_status,
                    _dump_json(state),
                    None if cancel_requested else _dump_json(result),
                    not cancel_requested,
                    now,
                    job_id,
                    *guard_params,
                ],
            )
            if worker_id is not None and cursor.fetchone() is None:
                raise ValueError("策略任务 owner 或状态已变化，已丢弃本次结果")
        if final_status == "completed" and row[4] == "market_strategy_pool_tracking":
            self._prune_signal_results(job_id)
        return self.read_state(job_id) if worker_id is not None else None

    def _select_state(
        self,
        connection: PostgresStateSession,
        job_id: str,
    ) -> tuple[object, ...] | None:
        row = connection.execute(
            "SELECT state_json, status, cancel_requested, worker_id, operation "
            "FROM strategy_jobs WHERE job_id = ? FOR UPDATE",
            [job_id],
        ).fetchone()
        return cast(tuple[object, ...] | None, row)

    @staticmethod
    def _save_state(
        connection: PostgresStateSession,
        job_id: str,
        row: tuple[object, ...],
        updates: Mapping[str, object],
        *,
        guarded: bool = False,
    ) -> None:
        state = _load_object(row[0])
        metadata = updates.get("metadata")
        merged = {**state, **dict(updates)}
        if isinstance(metadata, Mapping):
            previous = state.get("metadata")
            merged["metadata"] = {
                **(dict(previous) if isinstance(previous, Mapping) else {}),
                **dict(metadata),
            }
        status = str(merged.get("status") or row[1])
        if status not in _VALID_STATUSES:
            raise ValueError("策略任务状态无效")
        now = time.time()
        if status in _TERMINAL_STATUSES:
            merged["finished_at"] = merged.get("finished_at") or now
        elif status == "running":
            if merged.get("started_at") is None:
                merged["started_at"] = now
            if "heartbeat_at" not in updates:
                merged["heartbeat_at"] = now
        cancel_requested = bool(row[2])
        merged["cancel_requested"] = cancel_requested
        heartbeat_at = _number(merged.get("heartbeat_at"), now)
        # worker 写入必须带上 SELECT 时看到的 owner/状态：stale 回收可以在
        # 「读到旧行」与「写回」之间把任务交给别人，只有条件 UPDATE + 影响行数
        # 才能挡住这种 TOCTOU；否则旧 worker 会把 completed 改回 running。
        guard_sql = " AND status = ? AND worker_id = ?" if guarded else ""
        guard_params: list[object] = [str(row[1]), row[3]] if guarded else []
        returning_sql = " RETURNING job_id" if guarded else ""
        cursor = connection.execute(
            f"""
            UPDATE strategy_jobs
            SET state_json = ?, status = ?, heartbeat_at = ?, updated_at = ?
            WHERE job_id = ?{guard_sql}{returning_sql}
            """,
            [_dump_json(merged), status, heartbeat_at, now, job_id, *guard_params],
        )
        if guarded and cursor.fetchone() is None:
            raise ValueError("策略任务 owner 或状态已变化，已丢弃本次写入")


__all__ = ["PostgresStrategyJobStore"]
