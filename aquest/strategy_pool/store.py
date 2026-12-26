"""Durable per-symbol automatic strategies and objective-specific overrides."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from threading import Lock
from typing import Literal, cast

from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore

from .tracking_store import PoolTrackingStore, launch_data_date, launch_data_dates

Objective = Literal["annual_return", "sharpe"]

#: 研究范围偏好只有一行，固定主键。
RESEARCH_SETTINGS_ROW_ID = 1

#: 特别关注上限：面板要一眼看得完，不能退化成第二个全市场列表。
FOCUS_LIMIT = 100
#: 关注名单里的名称只是策略池暂时无此标的时的展示用快照，与股票组成员同规格截断。
FOCUS_NAME_MAX_LENGTH = 60


class StrategyPoolStore:
    """Store compact winners, hand edits, and per-symbol research status."""

    def __init__(self, store: MarketDataStore) -> None:
        self._store = store
        self._entries_cache_lock = Lock()
        self._entries_cache: (
            tuple[str | None, tuple[int, object], list[dict[str, object]]] | None
        ) = None

    def initialize(self) -> None:
        # Main database initialization creates the table; this additive DDL upgrades old pools.
        with self._transaction() as connection:
            connection.execute("SELECT 1 FROM strategy_pool_entries LIMIT 0")
            connection.execute(
                "ALTER TABLE strategy_pool_entries ADD COLUMN IF NOT EXISTS benchmark_json VARCHAR"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_pool_research_settings (
                    id INTEGER NOT NULL,
                    boards_json VARCHAR NOT NULL,
                    exclude_st BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_pool_focus (
                    market VARCHAR NOT NULL,
                    code VARCHAR NOT NULL,
                    name VARCHAR NOT NULL DEFAULT '',
                    created_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (market, code)
                )
                """
            )

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_pool_focus_groups (
                    group_id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL UNIQUE,
                    created_at TIMESTAMP NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS strategy_pool_focus_members (
                    group_id VARCHAR NOT NULL, market VARCHAR NOT NULL, code VARCHAR NOT NULL,
                    name VARCHAR NOT NULL DEFAULT '', created_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (group_id, market, code)
                )
                """
            )

    def read_research_settings(self) -> dict[str, object] | None:
        """读取保存的研究范围偏好；没有保存过或内容损坏时返回 None。"""

        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT boards_json, exclude_st, updated_at
                FROM strategy_pool_research_settings WHERE id = ?
                """,
                [RESEARCH_SETTINGS_ROW_ID],
            ).fetchone()
        if row is None:
            return None
        try:
            boards = json.loads(str(row[0]))
        except (TypeError, ValueError):
            return None
        if not isinstance(boards, list) or not boards:
            return None
        return {"boards": boards, "exclude_st": bool(row[1])}

    def save_research_settings(
        self, *, boards: Sequence[str], exclude_st: bool
    ) -> dict[str, object]:
        """单行 upsert 保存研究范围偏好，返回规范化后的值。"""

        normalized = sorted(set(boards))
        boards_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO strategy_pool_research_settings
                    (id, boards_json, exclude_st, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    boards_json = excluded.boards_json,
                    exclude_st = excluded.exclude_st,
                    updated_at = excluded.updated_at
                """,
                [RESEARCH_SETTINGS_ROW_ID, boards_json, bool(exclude_st), now],
            )
        return {"boards": normalized, "exclude_st": bool(exclude_st)}

    def read_focus(self) -> list[dict[str, object]]:
        """特别关注名单，按关注时间正序；一只都没关注时返回空列表。"""

        with self._read_connection() as connection:
            rows = connection.execute(
                """
                SELECT market, code, name FROM strategy_pool_focus
                ORDER BY created_at, market, code
                """
            ).fetchall()
        return [{"market": row[0], "code": row[1], "name": row[2]} for row in rows]

    def add_focus(self, market: str, code: str, name: str = "") -> list[dict[str, object]]:
        """关注一只标的；重复关注幂等返回当前名单，超出上限时抛错。"""

        _validate_symbol(market, code)
        clean_name = str(name or "").strip()[:FOCUS_NAME_MAX_LENGTH]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._transaction() as connection:
            already = connection.execute(
                "SELECT 1 FROM strategy_pool_focus WHERE market = ? AND code = ?",
                [market, code],
            ).fetchone()
            if already is None:
                counted = connection.execute("SELECT COUNT(*) FROM strategy_pool_focus").fetchone()
                if int(counted[0] if counted else 0) >= FOCUS_LIMIT:
                    raise ValueError(f"特别关注最多 {FOCUS_LIMIT} 只。")
                connection.execute(
                    """
                    INSERT INTO strategy_pool_focus (market, code, name, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [market, code, clean_name, now],
                )
        return self.read_focus()

    def remove_focus(self, market: str, code: str) -> list[dict[str, object]]:
        """取消关注；没有关注过时同样幂等返回当前名单。"""

        _validate_symbol(market, code)
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM strategy_pool_focus WHERE market = ? AND code = ?",
                [market, code],
            )
        return self.read_focus()

    def read_focus_groups(self) -> list[dict[str, object]]:
        """Return the default group and all custom groups with their members."""
        with self._read_connection() as connection:
            groups = connection.execute(
                "SELECT group_id, name FROM strategy_pool_focus_groups "
                "ORDER BY created_at, group_id"
            ).fetchall()
            members = connection.execute(
                "SELECT group_id, market, code, name FROM strategy_pool_focus_members "
                "ORDER BY created_at, market, code"
            ).fetchall()
        result: list[dict[str, object]] = [
            {"id": "default", "name": "默认分组", "items": self.read_focus()}
        ]
        for group_id, name in groups:
            result.append(
                {
                    "id": group_id,
                    "name": name,
                    "items": [
                        {"market": row[1], "code": row[2], "name": row[3]}
                        for row in members
                        if row[0] == group_id
                    ],
                }
            )
        return result

    def create_focus_group(self, name: str) -> dict[str, object]:
        clean = self._validate_focus_group_name(name)
        group_id = uuid.uuid4().hex
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM strategy_pool_focus_groups WHERE name = ?", [clean]
            ).fetchone():
                raise ValueError("分组名称已存在")
            connection.execute(
                "INSERT INTO strategy_pool_focus_groups VALUES (?, ?, ?)",
                [group_id, clean, datetime.now(timezone.utc).replace(tzinfo=None)],
            )
        return {"id": group_id, "name": clean, "items": []}

    @staticmethod
    def _validate_focus_group_name(name: str) -> str:
        clean = name.strip()
        if not clean or len(clean) > 60:
            raise ValueError("分组名称须为 1 至 60 个字符")
        if clean == "默认分组":
            raise ValueError("分组名称已存在")
        return clean

    def rename_focus_group(self, group_id: str, name: str) -> None:
        clean = self._validate_focus_group_name(name)
        with self._transaction() as connection:
            if (
                group_id == "default"
                or not connection.execute(
                    "SELECT 1 FROM strategy_pool_focus_groups WHERE group_id = ?", [group_id]
                ).fetchone()
            ):
                raise ValueError("分组不存在或不可修改")
            if connection.execute(
                "SELECT 1 FROM strategy_pool_focus_groups WHERE name = ? AND group_id != ?",
                [clean, group_id],
            ).fetchone():
                raise ValueError("分组名称已存在")
            connection.execute(
                "UPDATE strategy_pool_focus_groups SET name = ? WHERE group_id = ?",
                [clean, group_id],
            )

    def delete_focus_group(self, group_id: str) -> None:
        with self._transaction() as connection:
            if (
                group_id == "default"
                or not connection.execute(
                    "SELECT 1 FROM strategy_pool_focus_groups WHERE group_id = ?", [group_id]
                ).fetchone()
            ):
                raise ValueError("分组不存在或不可删除")
            connection.execute(
                "DELETE FROM strategy_pool_focus_members WHERE group_id = ?", [group_id]
            )
            connection.execute(
                "DELETE FROM strategy_pool_focus_groups WHERE group_id = ?", [group_id]
            )

    def set_focus_groups(
        self, market: str, code: str, name: str, group_ids: Sequence[str]
    ) -> list[dict[str, object]]:
        """Atomically replace this symbol's group membership."""
        _validate_symbol(market, code)
        selected = set(group_ids)
        clean_name = str(name or "").strip()[:FOCUS_NAME_MAX_LENGTH]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._transaction() as connection:
            valid = {"default"} | {
                str(row[0])
                for row in connection.execute(
                    "SELECT group_id FROM strategy_pool_focus_groups"
                ).fetchall()
            }
            if not selected <= valid:
                raise ValueError("分组不存在")
            current = {
                str(row[0])
                for row in connection.execute(
                    "SELECT group_id FROM strategy_pool_focus_members "
                    "WHERE market = ? AND code = ?",
                    [market, code],
                ).fetchall()
            }
            default_exists = (
                connection.execute(
                    "SELECT 1 FROM strategy_pool_focus WHERE market = ? AND code = ?",
                    [market, code],
                ).fetchone()
                is not None
            )
            if default_exists:
                current.add("default")
            for group_id in selected - current:
                if group_id == "default":
                    count = connection.execute(
                        "SELECT COUNT(*) FROM strategy_pool_focus"
                    ).fetchone()
                else:
                    count = connection.execute(
                        "SELECT COUNT(*) FROM strategy_pool_focus_members WHERE group_id = ?",
                        [group_id],
                    ).fetchone()
                if count and int(count[0]) >= FOCUS_LIMIT:
                    raise ValueError(f"特别关注最多 {FOCUS_LIMIT} 只。")
            for group_id in current - selected:
                if group_id == "default":
                    connection.execute(
                        "DELETE FROM strategy_pool_focus WHERE market = ? AND code = ?",
                        [market, code],
                    )
                else:
                    connection.execute(
                        "DELETE FROM strategy_pool_focus_members "
                        "WHERE group_id = ? AND market = ? AND code = ?",
                        [group_id, market, code],
                    )
            for group_id in selected - current:
                if group_id == "default":
                    connection.execute(
                        "INSERT INTO strategy_pool_focus VALUES (?, ?, ?, ?)",
                        [market, code, clean_name, now],
                    )
                else:
                    connection.execute(
                        "INSERT INTO strategy_pool_focus_members VALUES (?, ?, ?, ?, ?)",
                        [group_id, market, code, clean_name, now],
                    )
        return self.read_focus_groups()

    def get(self, market: str, code: str) -> dict[str, object] | None:
        with self._read_connection() as connection:
            row = connection.execute(
                """
                SELECT market, code, name, annual_candidate_json, sharpe_candidate_json,
                       manual_annual_json, manual_sharpe_json, status, last_error,
                       data_fingerprint, market_fingerprint, config_fingerprint,
                       source_job_id, updated_at, benchmark_json
                FROM strategy_pool_entries WHERE market = ? AND code = ?
                """,
                [market, code],
            ).fetchone()
        return _row_to_entry(row) if row else None

    def has_entries(self) -> bool:
        with self._read_connection() as connection:
            row = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM strategy_pool_entries)"
            ).fetchone()
        return bool(row and row[0])

    def list_entries(self, *, objective: str | None = None) -> list[dict[str, object]]:
        annual, sharpe = "annual_candidate_json", "sharpe_candidate_json"
        manual_annual, manual_sharpe = "manual_annual_json", "manual_sharpe_json"
        # 列表只读当前目标；候选引用另一目标时才读取被引用的候选。
        if objective == "annual_return":
            sharpe = """CASE WHEN 'sharpe' IN (
                json_extract_string(TRY_CAST(manual_annual_json AS JSON), '$.candidate_ref'),
                json_extract_string(TRY_CAST(annual_candidate_json AS JSON), '$.candidate_ref')
            ) THEN sharpe_candidate_json END"""
            manual_sharpe = "NULL"
        elif objective == "sharpe":
            annual = """CASE WHEN 'annual_return' IN (
                json_extract_string(TRY_CAST(manual_sharpe_json AS JSON), '$.candidate_ref'),
                json_extract_string(TRY_CAST(sharpe_candidate_json AS JSON), '$.candidate_ref')
            ) THEN annual_candidate_json END"""
            manual_annual = "NULL"
        with self._read_connection() as connection:
            signature_row = connection.execute(
                "SELECT COUNT(*), MAX(updated_at) FROM strategy_pool_entries"
            ).fetchone()
            signature = (
                int(signature_row[0]) if signature_row and signature_row[0] is not None else 0,
                signature_row[1] if signature_row else None,
            )
            with self._entries_cache_lock:
                cached = self._entries_cache
            if cached is not None and cached[0] == objective and cached[1] == signature:
                return _clone_entries(cached[2])
            rows = connection.execute(
                f"""
                SELECT market, code, name, {annual}, {sharpe},
                       {manual_annual}, {manual_sharpe}, status, last_error,
                       data_fingerprint, market_fingerprint, config_fingerprint,
                       source_job_id, updated_at, benchmark_json
                FROM strategy_pool_entries ORDER BY market, code
                """
            ).fetchall()
        entries = [_row_to_entry(row) for row in rows]
        with self._entries_cache_lock:
            self._entries_cache = (objective, signature, entries)
        return _clone_entries(entries)

    def upsert_automatic(
        self,
        *,
        market: str,
        code: str,
        name: str,
        annual_candidate: Mapping[str, object] | None,
        sharpe_candidate: Mapping[str, object] | None,
        data_fingerprint: str,
        config_fingerprint: str,
        source_job_id: str,
        market_fingerprint: str = "",
        benchmark: Mapping[str, object] | None = None,
        _connection: PostgresStateSession | None = None,
        _data_date: str | None = None,
    ) -> None:
        _validate_symbol(market, code)
        candidates = [annual_candidate, sharpe_candidate]
        status = (
            "ready"
            if all(candidate is not None for candidate in candidates)
            else "partial"
            if any(candidate is not None for candidate in candidates)
            else "no_strategy"
        )
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # 上线首日要在写事务**之外**算：这条查询扫 4.8 GB 的日线表，留在事务里就等于
        # 把整库排他锁按扫描时长举着，全市场研究的只读读者会一起等到超时。
        data_date = (
            launch_data_date(self._store, market, code) if _connection is None else _data_date
        )
        with self._transaction() if _connection is None else nullcontext(_connection) as connection:
            connection.execute(
                """
                INSERT INTO strategy_pool_entries (
                    market, code, name, annual_candidate_json, sharpe_candidate_json,
                    status, last_error, data_fingerprint, market_fingerprint, config_fingerprint,
                    source_job_id, updated_at, benchmark_json
                ) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                ON CONFLICT (market, code) DO UPDATE SET
                    name = excluded.name,
                    annual_candidate_json = excluded.annual_candidate_json,
                    sharpe_candidate_json = excluded.sharpe_candidate_json,
                    status = excluded.status,
                    last_error = '',
                    data_fingerprint = excluded.data_fingerprint,
                    market_fingerprint = excluded.market_fingerprint,
                    config_fingerprint = excluded.config_fingerprint,
                    source_job_id = excluded.source_job_id,
                    updated_at = excluded.updated_at,
                    benchmark_json = excluded.benchmark_json
                """,
                [
                    market,
                    code,
                    name,
                    _dump_json(annual_candidate),
                    _dump_json(sharpe_candidate),
                    status,
                    data_fingerprint,
                    market_fingerprint,
                    config_fingerprint,
                    source_job_id,
                    now,
                    _dump_json(benchmark),
                ],
            )
            PoolTrackingStore.sync_entry(connection, market, code, data_date=data_date)

    def update_benchmark(
        self,
        market: str,
        code: str,
        benchmark: Mapping[str, object],
        *,
        _connection: PostgresStateSession | None = None,
    ) -> None:
        """Backfill benchmark metrics without rewriting saved strategy choices."""

        _validate_symbol(market, code)
        with self._transaction() if _connection is None else nullcontext(_connection) as connection:
            connection.execute(
                "UPDATE strategy_pool_entries SET benchmark_json = ?, updated_at = ? "
                "WHERE market = ? AND code = ?",
                [
                    _dump_json(benchmark),
                    datetime.now(timezone.utc).replace(tzinfo=None),
                    market,
                    code,
                ],
            )

    def record_symbol_error(
        self,
        market: str,
        code: str,
        error: str,
        *,
        source_job_id: str,
        status: str = "failed",
        data_fingerprint: str | None = None,
        market_fingerprint: str | None = None,
        config_fingerprint: str | None = None,
        _connection: PostgresStateSession | None = None,
        _data_date: str | None = None,
    ) -> None:
        _validate_symbol(market, code)
        if status not in {"failed", "insufficient_history"}:
            raise ValueError("策略池标的错误状态无效")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        # 上线首日要在写事务**之外**算：这条查询扫 4.8 GB 的日线表，留在事务里就等于
        # 把整库排他锁按扫描时长举着，全市场研究的只读读者会一起等到超时。
        data_date = (
            launch_data_date(self._store, market, code) if _connection is None else _data_date
        )
        with self._transaction() if _connection is None else nullcontext(_connection) as connection:
            connection.execute(
                """
                INSERT INTO strategy_pool_entries (
                    market, code, name, status, last_error, source_job_id, updated_at
                    , data_fingerprint, market_fingerprint, config_fingerprint
                ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (market, code) DO UPDATE SET
                    status = excluded.status, last_error = excluded.last_error,
                    source_job_id = excluded.source_job_id, updated_at = excluded.updated_at,
                    data_fingerprint = COALESCE(
                        NULLIF(excluded.data_fingerprint, ''),
                        strategy_pool_entries.data_fingerprint
                    ),
                    market_fingerprint = COALESCE(
                        NULLIF(excluded.market_fingerprint, ''),
                        strategy_pool_entries.market_fingerprint
                    ),
                    config_fingerprint = COALESCE(
                        NULLIF(excluded.config_fingerprint, ''),
                        strategy_pool_entries.config_fingerprint
                    ),
                    annual_candidate_json = CASE
                        WHEN excluded.status = 'insufficient_history'
                          OR (
                              excluded.config_fingerprint <> ''
                              AND excluded.config_fingerprint
                                  <> strategy_pool_entries.config_fingerprint
                          )
                        THEN NULL ELSE strategy_pool_entries.annual_candidate_json END,
                    sharpe_candidate_json = CASE
                        WHEN excluded.status = 'insufficient_history'
                          OR (
                              excluded.config_fingerprint <> ''
                              AND excluded.config_fingerprint
                                  <> strategy_pool_entries.config_fingerprint
                          )
                        THEN NULL ELSE strategy_pool_entries.sharpe_candidate_json END
                """,
                [
                    market,
                    code,
                    status,
                    error[:500],
                    source_job_id,
                    now,
                    data_fingerprint or "",
                    market_fingerprint or "",
                    config_fingerprint or "",
                ],
            )
            PoolTrackingStore.sync_entry(connection, market, code, data_date=data_date)

    def persist_worker_entry(
        self,
        entry: Mapping[str, object],
        *,
        source_job_id: str,
        _connection: PostgresStateSession | None = None,
        _data_date: str | None = None,
    ) -> None:
        if entry.get("reset") is True:
            with self._transaction() as connection:
                PoolTrackingStore.archive_all(connection)
                connection.execute("DELETE FROM strategy_pool_entries")
            return
        market = str(entry.get("market") or "").upper()
        code = str(entry.get("code") or "")
        name = str(entry.get("name") or "")
        error = entry.get("error")
        if isinstance(error, str) and error:
            self.record_symbol_error(
                market,
                code,
                error,
                source_job_id=source_job_id,
                _connection=_connection,
                _data_date=_data_date,
                status=str(entry.get("status") or "failed"),
                data_fingerprint=(
                    str(entry["data_fingerprint"])
                    if entry.get("data_fingerprint") is not None
                    else None
                ),
                market_fingerprint=(
                    str(entry["market_fingerprint"])
                    if entry.get("market_fingerprint") is not None
                    else None
                ),
                config_fingerprint=(
                    str(entry["config_fingerprint"])
                    if entry.get("config_fingerprint") is not None
                    else None
                ),
            )
            return
        if entry.get("benchmark_only"):
            benchmark = entry.get("benchmark")
            if isinstance(benchmark, Mapping):
                self.update_benchmark(market, code, benchmark, _connection=_connection)
            return
        annual = entry.get("annual_candidate")
        sharpe = entry.get("sharpe_candidate")
        benchmark = entry.get("benchmark")
        self.upsert_automatic(
            market=market,
            code=code,
            name=name,
            annual_candidate=annual if isinstance(annual, Mapping) else None,
            sharpe_candidate=sharpe if isinstance(sharpe, Mapping) else None,
            data_fingerprint=str(entry.get("data_fingerprint") or ""),
            market_fingerprint=str(entry.get("market_fingerprint") or ""),
            config_fingerprint=str(entry.get("config_fingerprint") or ""),
            source_job_id=source_job_id,
            _connection=_connection,
            _data_date=_data_date,
            benchmark=benchmark if isinstance(benchmark, Mapping) else None,
        )

    def persist_worker_entries(
        self, entries: Sequence[Mapping[str, object]], *, source_job_id: str
    ) -> None:
        if any(entry.get("reset") for entry in entries):
            raise ValueError("清空重建须单独提交")
        symbols = [
            (str(entry.get("market") or "").upper(), str(entry.get("code") or ""))
            for entry in entries
        ]
        for market, code in symbols:
            _validate_symbol(market, code)
        dates = launch_data_dates(self._store, symbols)
        with self._transaction() as connection:
            for entry, symbol in zip(entries, symbols, strict=True):
                self.persist_worker_entry(
                    entry,
                    source_job_id=source_job_id,
                    _connection=connection,
                    _data_date=dates.get(symbol),
                )

    def set_manual_override(
        self,
        market: str,
        code: str,
        objective: Objective,
        candidate: Mapping[str, object],
        benchmark: Mapping[str, object] | None = None,
    ) -> None:
        _validate_symbol(market, code)
        _validate_objective(objective)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        column = "manual_annual_json" if objective == "annual_return" else "manual_sharpe_json"
        # 上线首日要在写事务**之外**算：这条查询扫 4.8 GB 的日线表，留在事务里就等于
        # 把整库排他锁按扫描时长举着，全市场研究的只读读者会一起等到超时。
        data_date = launch_data_date(self._store, market, code)
        with self._transaction() as connection:
            connection.execute(
                f"""
                INSERT INTO strategy_pool_entries (
                    market, code, name, {column}, benchmark_json, status, updated_at
                ) VALUES (?, ?, '', ?, ?, 'partial', ?)
                ON CONFLICT (market, code) DO UPDATE SET
                    {column} = excluded.{column},
                    benchmark_json = COALESCE(
                        excluded.benchmark_json, strategy_pool_entries.benchmark_json
                    ),
                    updated_at = excluded.updated_at
                """,
                [market, code, _dump_json(candidate), _dump_json(benchmark), now],
            )

            PoolTrackingStore.sync_entry(connection, market, code, data_date=data_date)

    def clear_manual_override(self, market: str, code: str, objective: Objective) -> None:
        _validate_symbol(market, code)
        _validate_objective(objective)
        column = "manual_annual_json" if objective == "annual_return" else "manual_sharpe_json"
        # 上线首日要在写事务**之外**算：这条查询扫 4.8 GB 的日线表，留在事务里就等于
        # 把整库排他锁按扫描时长举着，全市场研究的只读读者会一起等到超时。
        data_date = launch_data_date(self._store, market, code)
        with self._transaction() as connection:
            connection.execute(
                f"UPDATE strategy_pool_entries SET {column} = NULL, updated_at = ? "
                "WHERE market = ? AND code = ?",
                [datetime.now(timezone.utc).replace(tzinfo=None), market, code],
            )
            PoolTrackingStore.sync_entry(connection, market, code, data_date=data_date)

    def active_candidate(
        self, market: str, code: str, objective: Objective
    ) -> dict[str, object] | None:
        _validate_objective(objective)
        item = self.get(market, code)
        if item is None:
            return None
        overrides = cast(Mapping[str, object], item["manual_overrides"])
        automatic = cast(Mapping[str, object], item["automatic_candidates"])
        candidate = overrides.get(objective) or automatic.get(objective)
        if isinstance(candidate, Mapping) and isinstance(candidate.get("candidate_ref"), str):
            reference = candidate["candidate_ref"]
            candidate = automatic.get(reference)
        return dict(candidate) if isinstance(candidate, Mapping) else None

    @contextmanager
    def _read_connection(self) -> Iterator[PostgresStateSession]:
        """读策略只有一份：市场库的 `read_session`（只读优先 + 被自己打回就退回读写）。

        这里以前自己决定退路，而任务表的同名方法只重试、不退路——同一个锁压力下
        一个能读一个硬失败。策略收口到 `store_base` 之后，卫星仓储不再各自理解底层锁
        的锁语义。
        """

        with self._store.state_read_session() as connection:
            yield connection

    @contextmanager
    def _transaction(self) -> Iterator[PostgresStateSession]:
        with self._store.state_write_transaction() as connection:
            yield connection


def _clone_entries(entries: list[dict[str, object]]) -> list[dict[str, object]]:
    """拷贝每条记录的顶层与候选映射容器，避免调用方改写污染进程内缓存。"""

    return [
        {
            **item,
            "automatic_candidates": dict(cast(Mapping[str, object], item["automatic_candidates"])),
            "manual_overrides": dict(cast(Mapping[str, object], item["manual_overrides"])),
        }
        for item in entries
    ]


def _row_to_entry(row: object) -> dict[str, object]:
    if not isinstance(row, tuple):
        raise ValueError("个股策略池记录格式无效")
    return {
        "market": row[0],
        "code": row[1],
        "name": row[2],
        "automatic_candidates": {
            "annual_return": _load_json(row[3]),
            "sharpe": _load_json(row[4]),
        },
        "manual_overrides": {
            "annual_return": _load_json(row[5]),
            "sharpe": _load_json(row[6]),
        },
        "status": row[7],
        "last_error": row[8],
        "data_fingerprint": row[9],
        "market_fingerprint": row[10],
        "config_fingerprint": row[11],
        "source_job_id": row[12],
        "updated_at": str(row[13]) if row[13] is not None else None,
        "benchmark": _load_json(row[14]),
    }


def _dump_json(value: Mapping[str, object] | None) -> str | None:
    if value is None:
        return None
    try:
        return json.dumps(dict(value), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("个股策略候选无法序列化") from exc


def _load_json(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    try:
        payload = json.loads(str(value))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("个股策略候选 JSON 无效") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("个股策略候选必须是对象")
    return {str(key): cast(object, item) for key, item in payload.items()}


def _validate_symbol(market: str, code: str) -> None:
    if market not in {"SH", "SZ"} or len(code) != 6 or not code.isdigit():
        raise ValueError("策略池证券代码无效")


def _validate_objective(objective: str) -> None:
    if objective not in {"annual_return", "sharpe"}:
        raise ValueError("策略池优化目标无效")


__all__ = ["StrategyPoolStore", "Objective"]
