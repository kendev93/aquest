"""共享的 PostgreSQL 存储生命周期与数据规范化原语。

公开的存储门面很小；本模块负责连接生命周期、schema 隔离、跨进程会话入口
以及各仓储共用的不变量。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from threading import RLock
from typing import get_args

import numpy as np
import pandas as pd

from .day_format import classify_board
from .models import (
    BacktestHistoryType,
    DataStoreStatus,
    InstrumentBoard,
    InstrumentType,
)
from .postgres_schema import STATE_TABLES as _STATE_TABLE_SCHEMAS
from .postgres_state import (
    PostgresStateSession,
    PostgresStateStore,
    resolve_postgres_dsn,
    schema_for_database,
)

# 版本号保留给导出清单与状态接口；PostgreSQL 运行期结构由 postgres_schema 幂等初始化。
SCHEMA_VERSION = 18
SCREEN_HISTORY_LIMIT = 10
STRATEGY_DISCOVERY_HISTORY_LIMIT = 20
# 每种类型最多保留这么多条，超出的最旧记录会被删掉。
# ⚠️ 这条限制有个容易被忽略的连带影响：想统计「这个库累计跑过多少次研究」时不能数
# 这张表——数出来最多就是这个数。跨运行的试验次数校正（候选池 #20）要的是累计值，
# 单独记在 condition_research_trials（save_research_trial），它**不跟着这里截断**：
# 历史记录被淘汰不会撤销用户当时看过最好结果这件事，K 少算会让校正不足。
BACKTEST_HISTORY_LIMIT = 20
# 从 BacktestHistoryType 派生，而不是再抄一份字面量：抄一份就会漏更新。
_BACKTEST_HISTORY_TYPES = set(get_args(BacktestHistoryType))
_APP_DATA_DIR_NAME = ".aquest"
#: 行情统一口径：**不复权（raw）**。
#:
#: 库里只存已经发生过的事实。前复权和后复权都会把"历次除权的累积影响"写进价格，
#: 于是每发生一次分红除权，全部历史 bar 的数值都会跟着变 —— 明年重新下载同一区间
#: 得到的数字和今天不同，回测结果无法长期对齐。raw 永不变化，因此能和增量同步
#: （只回补 ``_INCREMENTAL_OVERLAP_DAYS`` 天）根本共存：五年后历史段仍是当年那份，
#: 不会和近期段拼出两个不同基准。
#:
#: 除权日的价格跳空由 ``market_data.adjustment`` 在**计算期**消除，绝不落盘：指标
#: 计算用事件表派生出的复权价，成交、股数、整手、涨跌停与实时对齐一律用真实价。
DEFAULT_PRICE_BASIS = "raw"

#: 行情保留的统一起点，下载、本地导入与"全历史"预设共用一个值。
HISTORY_START = date(2015, 1, 1)

#: 研究窗口的统一起点：回测、寻优、基准都从这里起跑。
RESEARCH_START = date(HISTORY_START.year + 1, HISTORY_START.month, HISTORY_START.day)
_BAR_COLUMNS = [
    "market",
    "code",
    "instrument_type",
    "board",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "source",
    "provider",
    "price_basis",
    "bar_status",
    "imported_at",
]
_FRAME_COLUMNS = ["date", "open", "high", "low", "close", "volume", "amount", "bar_status"]
_BAR_INDICATOR_COLUMNS = [
    "trade_date",
    "instrument_type",
    "board",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "price_basis",
    "bar_status",
]
_WRITE_LOCK = RLock()
#: 状态库的写锁：进程内保护池、跟踪与任务写事务。
STATE_WRITE_LOCK = RLock()
#: 状态表清单：用户资产里写得最频繁、和日线合并没有关系的那几张。
STATE_TABLES = tuple(_STATE_TABLE_SCHEMAS)
# 本系统只研究股票；基金、债券、指数都不入库。
_INSTRUMENT_TYPES = {"stock"}
_INSTRUMENT_BOARDS = {"main", "star", "chinext"}


class MarketDataStoreError(RuntimeError):
    """Safe, user-facing storage failure without exposing database internals."""


def default_data_dir() -> Path:
    configured = os.getenv("AQUEST_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / _APP_DATA_DIR_NAME


def default_database_path() -> Path:
    """返回当前部署的逻辑数据库标识路径。

    PostgreSQL 模式下不再存在对应的数据库文件；该路径用于：
    - 确定本地分片目录（其父目录）与旧 JSON 任务根目录；
    - 在测试会话中作为 schema 隔离键。
    """

    return default_data_dir() / "aquest-primary"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _date_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return None if text in {"NaT", "nan", "None"} else text[:10]


def _timestamp_text(value: object) -> str | None:
    return None if value is None else str(value)


def _clean_name(value: object) -> str | None:
    if value is None:
        return None
    missing = pd.isna(value)
    if isinstance(missing, (bool, np.bool_)) and bool(missing):
        return None
    text = str(value).strip()
    return text or None


def _append_filter(
    conditions: list[str],
    parameters: list[object],
    column: str,
    values: Iterable[str] | None,
) -> None:
    selected = tuple(str(value) for value in values or ())
    if not selected:
        return
    placeholders = ", ".join("?" for _ in selected)
    conditions.append(f"{column} IN ({placeholders})")
    parameters.extend(selected)


class _StoreBase:
    """持有 PostgreSQL 会话入口与全部存储仓储共用的不变量。"""

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        read_only: bool = False,
        pool_read_connections: bool = False,
    ) -> None:
        self.database_path = Path(database_path or default_database_path()).expanduser()
        self.read_only = read_only
        # 保留参数供并行研究显式声明只读连接；PostgreSQL 连接池天然复用连接，
        # 不再需要按线程缓存句柄。
        self.pool_read_connections = pool_read_connections
        self._postgres_state: PostgresStateStore | None = None
        self._postgres_state_lock = RLock()

    def _postgres_store(self) -> PostgresStateStore:
        """懒创建并复用当前 schema 的 PostgreSQL 连接池。"""

        with self._postgres_state_lock:
            if self._postgres_state is None:
                self._postgres_state = PostgresStateStore(
                    resolve_postgres_dsn(),
                    schema=schema_for_database(self.database_path),
                    read_only=self.read_only,
                )
            return self._postgres_state

    @contextmanager
    def _postgres_state_session(self, *, write: bool) -> Iterator[PostgresStateSession]:
        store = self._postgres_store()
        with store.session(write=write) as connection:
            yield connection

    @contextmanager
    def _connect(self, *, read_only: bool | None = None) -> Iterator[PostgresStateSession]:
        """兼容旧调用方的自动提交会话入口。"""

        del read_only
        with self._postgres_state_session(write=False) as connection:
            yield connection

    @contextmanager
    def history_read_session(self) -> Iterator[PostgresStateSession]:
        with self._postgres_state_session(write=False) as connection:
            yield connection

    @contextmanager
    def history_write_connection(self) -> Iterator[PostgresStateSession]:
        """自动提交写连接：调用方自行用 BEGIN/COMMIT 控制事务边界。"""

        self._require_writer()
        with self._postgres_state_session(write=False) as connection:
            yield connection

    def close_postgres_state(self) -> None:
        with self._postgres_state_lock:
            if self._postgres_state is not None:
                self._postgres_state.close()
                self._postgres_state = None

    @contextmanager
    def read_session(self) -> Iterator[PostgresStateSession]:
        with self._postgres_state_session(write=False) as connection:
            yield connection

    @contextmanager
    def write_transaction(self) -> Iterator[PostgresStateSession]:
        """一个显式写事务；异常时自动回滚。"""

        self._require_writer()
        with self._postgres_state_session(write=True) as connection:
            yield connection

    @contextmanager
    def locked_write_connection(self) -> Iterator[PostgresStateSession]:
        """进程内互斥的自动提交写连接；调用方自行控制 BEGIN/COMMIT。"""

        self._require_writer()
        with _WRITE_LOCK, self._connect() as connection:
            yield connection

    @contextmanager
    def locked_write_transaction(self) -> Iterator[PostgresStateSession]:
        """进程内互斥 + 显式写事务；异常时回滚。"""

        with _WRITE_LOCK:
            with self.write_transaction() as connection:
                yield connection

    @contextmanager
    def locked_read_session(self) -> Iterator[PostgresStateSession]:
        """需要和进程内写者互斥的读。"""

        with _WRITE_LOCK:
            with self.read_session() as connection:
                yield connection

    @contextmanager
    def state_read_session(self) -> Iterator[PostgresStateSession]:
        with self._postgres_state_session(write=False) as connection:
            yield connection

    @contextmanager
    def state_write_transaction(
        self, *, operation: str = "其他状态写入"
    ) -> Iterator[PostgresStateSession]:
        """状态表写事务；operation 仅用于兼容调用方签名。"""

        del operation
        if self.read_only:
            raise MarketDataStoreError("只读进程不能写入 PostgreSQL 状态库")
        with self._postgres_state_session(write=True) as connection:
            yield connection

    def _ensure_initialized(self) -> None:
        """触发一次只读会话，确保目标 schema 已完成初始化。"""

        with self._postgres_state_session(write=False):
            pass

    def _require_writer(self) -> None:
        if self.read_only:
            raise RuntimeError("只读行情连接不能写入")

    @staticmethod
    def _normalize_frame(
        frame: pd.DataFrame,
        *,
        market: str,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard | None = None,
        source: str,
        provider: str | None = None,
        price_basis: str | None = None,
    ) -> pd.DataFrame:
        normalized_market = market.strip().upper()
        normalized_code = code.strip()
        if normalized_market not in {"SH", "SZ"}:
            raise ValueError(f"行情市场无效: {market}")
        if re.fullmatch(r"\d{6}", normalized_code) is None:
            raise ValueError(f"行情代码无效: {code}")
        if instrument_type not in _INSTRUMENT_TYPES:
            raise ValueError(f"证券类型无效: {instrument_type}")
        resolved_board = board or classify_board(normalized_market, normalized_code)
        if resolved_board is None or resolved_board not in _INSTRUMENT_BOARDS:
            raise ValueError(f"证券板块无效: {normalized_market} {normalized_code}")
        missing = [column for column in _FRAME_COLUMNS if column not in frame.columns]
        if missing:
            raise ValueError(f"行情数据缺少字段: {', '.join(missing)}")
        normalized = frame.loc[:, _FRAME_COLUMNS].copy()
        normalized["date"] = pd.to_datetime(normalized["date"], errors="coerce")
        if normalized["date"].isna().any():
            raise ValueError("行情数据包含无效日期")
        for column in ("open", "high", "low", "close", "volume", "amount"):
            normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
        numeric_columns = ["open", "high", "low", "close", "volume", "amount"]
        numeric_values = normalized[numeric_columns].to_numpy(dtype=float)
        if not np.isfinite(numeric_values).all():
            raise ValueError("行情数据包含无效数值")
        if not normalized["bar_status"].isin(["completed", "provisional"]).all():
            raise ValueError("行情数据包含无效 K 线状态")
        normalized = normalized.sort_values("date", kind="stable").drop_duplicates(
            subset=["date"], keep="last"
        )
        imported_at = _now()
        result = pd.DataFrame(
            {
                "market": normalized_market,
                "code": normalized_code,
                "instrument_type": instrument_type,
                "board": resolved_board,
                "trade_date": normalized["date"].dt.date,
                "open": normalized["open"].astype(float),
                "high": normalized["high"].astype(float),
                "low": normalized["low"].astype(float),
                "close": normalized["close"].astype(float),
                "volume": normalized["volume"].astype(float),
                "amount": normalized["amount"].astype(float),
                "source": source,
                "provider": provider or ("local" if source == "local" else "tdx"),
                # 口径默认统一为 raw（不复权）。在线下载与本地 vipdoc 导入现在同
                # 口径，所以测试/工具播种的数据也能被默认读取路径看到；确有其它口
                # 径的本地文件时可显式传 price_basis。复权不在这里做，也不落盘。
                "price_basis": price_basis or DEFAULT_PRICE_BASIS,
                "bar_status": normalized["bar_status"].astype(str),
                "imported_at": imported_at,
            }
        )
        return result[_BAR_COLUMNS].reset_index(drop=True)

    @staticmethod
    def _frame_from_query(result: pd.DataFrame) -> pd.DataFrame:
        if result.empty:
            return pd.DataFrame(
                columns=[
                    "market",
                    "code",
                    "instrument_type",
                    "board",
                    "date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "amount",
                    "source",
                    "provider",
                    "price_basis",
                    "bar_status",
                    "imported_at",
                ]
            )
        result = result.rename(columns={"trade_date": "date"})
        result["date"] = pd.to_datetime(result["date"])
        return result

    def _refresh_instrument(
        self,
        connection: PostgresStateSession,
        market: str,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None = None,
        source_path: str | None = None,
        source_state: str = "active",
        provider: str | None = None,
        force_updated_at: bool = True,
    ) -> None:
        connection.execute(
            """
            INSERT INTO instruments (
                market, code, name, instrument_type, board, source_path, first_date, last_date,
                bar_count, source_state, last_provider, updated_at
            )
            SELECT ?, ?, ?, ?, ?, ?, MIN(trade_date), MAX(trade_date), COUNT(*), ?, ?, ?
            FROM daily_bars
            WHERE market = ? AND code = ? AND price_basis = ?
            ON CONFLICT (market, code) DO UPDATE SET
                name = COALESCE(excluded.name, instruments.name),
                instrument_type = excluded.instrument_type,
                board = excluded.board,
                source_path = COALESCE(excluded.source_path, instruments.source_path),
                first_date = excluded.first_date,
                last_date = excluded.last_date,
                bar_count = excluded.bar_count,
                source_state = excluded.source_state,
                last_provider = COALESCE(excluded.last_provider, instruments.last_provider),
                updated_at = CASE
                    WHEN ?
                      OR instruments.name IS DISTINCT FROM
                             COALESCE(excluded.name, instruments.name)
                      OR instruments.instrument_type IS DISTINCT FROM excluded.instrument_type
                      OR instruments.board IS DISTINCT FROM excluded.board
                      OR (excluded.source_path IS NOT NULL AND
                          instruments.source_path IS DISTINCT FROM excluded.source_path)
                      OR instruments.first_date IS DISTINCT FROM excluded.first_date
                      OR instruments.last_date IS DISTINCT FROM excluded.last_date
                      OR instruments.bar_count IS DISTINCT FROM excluded.bar_count
                      OR instruments.source_state IS DISTINCT FROM excluded.source_state
                      OR (excluded.last_provider IS NOT NULL AND
                          instruments.last_provider IS DISTINCT FROM excluded.last_provider)
                    THEN excluded.updated_at
                    ELSE instruments.updated_at
                END
            """,
            [
                market,
                code,
                _clean_name(name),
                instrument_type,
                board,
                source_path,
                source_state,
                provider,
                _now(),
                market,
                code,
                DEFAULT_PRICE_BASIS,
                force_updated_at,
            ],
        )

    def _refresh_instruments_batch(
        self,
        connection: PostgresStateSession,
        entries: Sequence[
            tuple[
                str,
                str,
                str,
                str,
                str | None,
                str | None,
                str | None,
                str,
                bool,
            ]
        ],
    ) -> None:
        """一批标的的覆盖区间合成两条语句刷新（单只版本见 ``_refresh_instrument``）。"""

        if not entries:
            return
        updated_at = _now()
        values = ",".join("(?,?,?,?,?,?,?,?,?)" for _ in entries)
        params: list[object] = []
        for (
            market,
            code,
            instrument_type,
            board,
            name,
            provider,
            source_path,
            source_state,
            _force,
        ) in entries:
            params.extend(
                [
                    market,
                    code,
                    _clean_name(name),
                    instrument_type,
                    board,
                    source_path,
                    provider,
                    source_state,
                    updated_at,
                ]
            )
        keys = ",".join("(?,?)" for _ in entries)
        key_params = [value for entry in entries for value in (entry[0], entry[1])]
        connection.execute(
            f"""
            INSERT INTO instruments (
                market, code, name, instrument_type, board, source_path, first_date, last_date,
                bar_count, source_state, last_provider, updated_at
            )
            SELECT meta.market, meta.code, meta.name, meta.instrument_type, meta.board,
                   meta.source_path, agg.first_date, agg.last_date, agg.bar_count,
                   meta.source_state, meta.provider, meta.updated_at
            FROM (VALUES {values})
                 AS meta(market, code, name, instrument_type, board, source_path, provider,
                         source_state, updated_at)
            JOIN (
                SELECT bars.market, bars.code, MIN(bars.trade_date) AS first_date,
                       MAX(bars.trade_date) AS last_date, COUNT(*) AS bar_count
                FROM daily_bars AS bars
                JOIN (VALUES {keys}) AS wanted(market, code)
                  ON bars.market = wanted.market AND bars.code = wanted.code
                WHERE bars.price_basis = ?
                GROUP BY bars.market, bars.code
            ) AS agg
              ON agg.market = meta.market AND agg.code = meta.code
            ON CONFLICT (market, code) DO UPDATE SET
                name = COALESCE(excluded.name, instruments.name),
                instrument_type = excluded.instrument_type,
                board = excluded.board,
                source_path = COALESCE(excluded.source_path, instruments.source_path),
                first_date = excluded.first_date,
                last_date = excluded.last_date,
                bar_count = excluded.bar_count,
                source_state = excluded.source_state,
                last_provider = COALESCE(excluded.last_provider, instruments.last_provider),
                updated_at = CASE
                    WHEN instruments.name IS DISTINCT FROM
                             COALESCE(excluded.name, instruments.name)
                      OR instruments.instrument_type IS DISTINCT FROM excluded.instrument_type
                      OR instruments.board IS DISTINCT FROM excluded.board
                      OR (excluded.source_path IS NOT NULL AND
                          instruments.source_path IS DISTINCT FROM excluded.source_path)
                      OR instruments.first_date IS DISTINCT FROM excluded.first_date
                      OR instruments.last_date IS DISTINCT FROM excluded.last_date
                      OR instruments.bar_count IS DISTINCT FROM excluded.bar_count
                      OR instruments.source_state IS DISTINCT FROM excluded.source_state
                      OR (excluded.last_provider IS NOT NULL AND
                          instruments.last_provider IS DISTINCT FROM excluded.last_provider)
                    THEN excluded.updated_at
                    ELSE instruments.updated_at
                END
            """,
            [*params, *key_params, DEFAULT_PRICE_BASIS],
        )
        forced = [(entry[0], entry[1]) for entry in entries if entry[8]]
        if not forced:
            return
        forced_values = ",".join("(?,?)" for _ in forced)
        forced_params = [value for pair in forced for value in pair]
        connection.execute(
            f"""
            UPDATE instruments SET updated_at = ?
            WHERE (market, code) IN (SELECT * FROM (VALUES {forced_values}))
            """,
            [updated_at, *forced_params],
        )

    def _refresh_instrument_coverage(
        self,
        connection: PostgresStateSession,
        refs: Sequence[tuple[str, str]],
    ) -> None:
        """按剩余日线重算 ``instruments`` 的覆盖区间。"""

        normalized = list(
            dict.fromkeys(
                (str(market).strip().upper(), str(code).strip())
                for market, code in refs
                if str(market).strip() and str(code).strip()
            )
        )
        if not normalized:
            return
        values = ", ".join(["(?, ?)"] * len(normalized))
        ref_params = [item for ref in normalized for item in ref]
        now = _now()
        connection.execute(
            f"""
            UPDATE instruments SET
                first_date = agg.first_date,
                last_date = agg.last_date,
                bar_count = agg.bar_count,
                updated_at = ?
            FROM (
                SELECT market, code, MIN(trade_date) AS first_date,
                       MAX(trade_date) AS last_date, COUNT(*) AS bar_count
                FROM daily_bars
                WHERE price_basis = ?
                  AND (market, code) IN (SELECT * FROM (VALUES {values}))
                GROUP BY market, code
            ) AS agg
            WHERE instruments.market = agg.market AND instruments.code = agg.code
            """,
            [now, DEFAULT_PRICE_BASIS, *ref_params],
        )
        connection.execute(
            f"""
            UPDATE instruments SET
                first_date = NULL, last_date = NULL, bar_count = 0, updated_at = ?
            WHERE (market, code) IN (SELECT * FROM (VALUES {values}))
              AND NOT EXISTS (
                SELECT 1 FROM daily_bars AS bars
                WHERE bars.market = instruments.market AND bars.code = instruments.code
                  AND bars.price_basis = ?
            )
            """,
            [now, *ref_params, DEFAULT_PRICE_BASIS],
        )

    def status(self) -> DataStoreStatus:
        with self.locked_read_session() as connection:
            instrument_row = connection.execute("SELECT COUNT(*) FROM instruments").fetchone()
            # 只数 DEFAULT_PRICE_BASIS 的行：这个数既是 store 面板上的「行情根数」，也是
            # ``should_defer_precompute`` 的输入。库里同时存在 hfq 行时，全表计数会把它
            # 直接翻倍，指标预计算就被提前判成「数据量过大」而改成按需计算 —— 而
            # ``instruments.bar_count`` 也是只按默认口径聚合的，两边必须同一把尺子。
            bar_row = connection.execute(
                "SELECT COUNT(*) FROM daily_bars WHERE price_basis = ?",
                [DEFAULT_PRICE_BASIS],
            ).fetchone()
            date_row = connection.execute(
                "SELECT MIN(trade_date), MAX(trade_date) "
                "FROM daily_bars WHERE bar_status = 'completed'"
            ).fetchone()
            instrument_count = int(instrument_row[0]) if instrument_row else 0
            bar_count = int(bar_row[0]) if bar_row else 0
            first, last = date_row if date_row else (None, None)
            online_sync = connection.execute(
                "SELECT value FROM data_meta WHERE key = 'last_online_sync_at'"
            ).fetchone()
            online_provider = connection.execute(
                "SELECT value FROM data_meta WHERE key = 'last_online_provider'"
            ).fetchone()
            online_provider_version = connection.execute(
                "SELECT value FROM data_meta WHERE key = 'last_online_provider_version'"
            ).fetchone()
            calendar_row = connection.execute(
                """
                SELECT trade_date, source, fetched_at
                FROM market_trading_calendar
                ORDER BY trade_date DESC
                LIMIT 1
                """
            ).fetchone()
            auto_calendar_check = connection.execute(
                "SELECT value FROM data_meta WHERE key = 'last_auto_sync_check_date'"
            ).fetchone()
            auto_calendar_session = connection.execute(
                "SELECT value FROM data_meta WHERE key = 'last_auto_sync_check_session'"
            ).fetchone()
        return DataStoreStatus(
            database_path=str(self.database_path),
            schema_version=SCHEMA_VERSION,
            instrument_count=instrument_count,
            bar_count=bar_count,
            data_start=_date_text(first),
            data_end=_date_text(last),
            last_online_sync_at=str(online_sync[0]) if online_sync else None,
            last_online_provider=str(online_provider[0]) if online_provider else None,
            last_online_provider_version=(
                str(online_provider_version[0]) if online_provider_version else None
            ),
            market_calendar_latest_date=(
                _date_text(calendar_row[0]) if calendar_row is not None else None
            ),
            market_calendar_source=str(calendar_row[1]) if calendar_row is not None else None,
            market_calendar_updated_at=(
                _timestamp_text(calendar_row[2]) if calendar_row is not None else None
            ),
            last_auto_sync_check_date=(
                str(auto_calendar_check[0]) if auto_calendar_check else None
            ),
            last_auto_sync_check_session=(
                str(auto_calendar_session[0]) if auto_calendar_session else None
            ),
        )

    def get_store_status(self) -> DataStoreStatus:
        """Protocol-friendly alias for the public store status snapshot."""

        return self.status()

    def set_meta(self, key: str, value: str) -> None:
        self._require_writer()
        with self.locked_write_connection() as connection:
            connection.execute(
                """
                INSERT INTO data_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                [key, value, _now()],
            )

    def get_meta(self, key: str) -> str | None:
        """Read one metadata value without exposing the database connection."""

        with self.read_session() as connection:
            row = connection.execute(
                "SELECT value FROM data_meta WHERE key = ?",
                [key],
            ).fetchone()
        return str(row[0]) if row else None


__all__ = [
    "SCHEMA_VERSION",
    "SCREEN_HISTORY_LIMIT",
    "STRATEGY_DISCOVERY_HISTORY_LIMIT",
    "BACKTEST_HISTORY_LIMIT",
    "_BACKTEST_HISTORY_TYPES",
    "BacktestHistoryType",
    "MarketDataStoreError",
    "_BAR_COLUMNS",
    "_WRITE_LOCK",
    "STATE_WRITE_LOCK",
    "STATE_TABLES",
    "_StoreBase",
    "_append_filter",
    "_clean_name",
    "_date_text",
    "_now",
    "_timestamp_text",
    "default_data_dir",
    "default_database_path",
]
