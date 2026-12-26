"""Repository operations for instruments and daily bars."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import cast

import pandas as pd

from .adjustment import CorporateAction
from .classification import classify_board
from .models import InstrumentBoard, InstrumentRef, InstrumentType, MarketCode, StockRef
from .postgres_state import PostgresStateSession
from .staging import StageMergeReport
from .store_base import (
    _BAR_COLUMNS,
    _BAR_INDICATOR_COLUMNS,
    _FRAME_COLUMNS,
    DEFAULT_PRICE_BASIS,
    _append_filter,
    _clean_name,
    _now,
    _StoreBase,
)

# Snapshot builds request 64 symbols at a time. Small explicit reads keep the
# direct cursor path, where CSV setup would dominate the row conversion.
_BATCH_COPY_MIN_SYMBOLS = 32
#: 显式标的数不超过这个量级时，用逐标的 LATERAL + 索引扫描取行情。临时表没有
#: 统计信息，普通 JOIN 会被规划成全表顺序扫描 + 哈希连接，200 只标的读三年日线
#: 也要扫完整张表（实测 2.4 秒）；LATERAL 强制走 (market, code, trade_date) 索引
#: 后同一批降到约 0.3 秒。超过阈值（如全市场扫描）仍走普通 JOIN，避免上万次索引
#: 随机回表。
_BATCH_LATERAL_MAX_SYMBOLS = 1000
_DAILY_BAR_FLOAT_COLUMNS = frozenset(("open", "high", "low", "close", "volume", "amount"))
# Match pandas' inference for the native date and datetime objects from psycopg.
_DAILY_BAR_DATE_DTYPE = pd.to_datetime([date(2000, 1, 1)]).dtype
_DAILY_BAR_TIMESTAMP_DTYPE = pd.Series([datetime(2000, 1, 1)]).dtype


def _copy_daily_bars_frame(
    connection: PostgresStateSession, query: str, parameters: Sequence[object]
) -> pd.DataFrame:
    # A large history can exceed the size of the decoded frame on the wire.
    # Spill the encoded data to disk instead of retaining both in memory.
    dtypes = {
        name: "float64" if name in _DAILY_BAR_FLOAT_COLUMNS else "str" for name in _BAR_COLUMNS
    }
    pandas_version = tuple(int(part) for part in pd.__version__.split(".")[:2])
    with SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b") as stream:
        connection.copy_query_csv(query, parameters, stream)
        stream.seek(0)
        result = pd.read_csv(
            stream,
            names=_BAR_COLUMNS,
            header=None,
            dtype=dtypes,
            keep_default_na=False,
            na_values={name: ["NaN"] for name in _DAILY_BAR_FLOAT_COLUMNS},
            float_precision="round_trip" if pandas_version < (3, 1) else None,
        )
    if not result.empty:
        result["trade_date"] = pd.to_datetime(result["trade_date"], format="%Y-%m-%d").astype(
            _DAILY_BAR_DATE_DTYPE
        )
        result["imported_at"] = pd.to_datetime(result["imported_at"], format="ISO8601").astype(
            _DAILY_BAR_TIMESTAMP_DTYPE
        )
    return result


def corporate_actions_from_frame(frame: pd.DataFrame) -> list[CorporateAction]:
    """把事件表查询结果转成 :class:`CorporateAction` 列表。

    放在 store 层是因为"行 ↔ 领域对象"的转换是这一层的职责：调用方（回测上下文、
    指标预计算、校验工具）都只该面对领域对象，不该自己拼 dataclass。
    """

    if frame.empty:
        return []
    dates = pd.to_datetime(frame["ex_date"]).dt.date
    return [
        CorporateAction(
            market=str(row.market),
            code=str(row.code),
            ex_date=ex_date,
            share_ratio=float(row.share_ratio),
            cash_per_share=float(row.cash_per_share),
            factor_ratio=float(row.factor_ratio),
            action_type=str(row.action_type),
        )
        for ex_date, row in zip(dates, frame.itertuples(index=False))
    ]


class BarsStore:
    """Read and write instrument metadata and daily bars."""

    def __init__(self, store: _StoreBase) -> None:
        self._store = store

    def update_instrument_names(self, names: Mapping[tuple[str, str], str | None]) -> int:
        """Update names for instruments already present in the repository."""

        self._store._require_writer()
        rows = [
            {
                "market": market.strip().upper(),
                "code": code.strip(),
                "name": _clean_name(name),
            }
            for (market, code), name in names.items()
            if _clean_name(name) is not None
        ]
        if not rows:
            return 0
        frame = pd.DataFrame(rows, columns=["market", "code", "name"])
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_instrument_names", frame)
                matched = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM instruments AS instruments
                    INNER JOIN _instrument_names AS names
                      ON instruments.market = names.market
                     AND instruments.code = names.code
                    """
                ).fetchone()
                connection.execute(
                    """
                    UPDATE instruments
                    SET name = names.name, updated_at = ?
                    FROM _instrument_names AS names
                    WHERE instruments.market = names.market
                      AND instruments.code = names.code
                      AND instruments.name IS DISTINCT FROM names.name
                    """,
                    [_now()],
                )
                connection.unregister("_instrument_names")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return int(matched[0] if matched else 0)

    def instrument_names(self, refs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """按 ``(market, code)`` 批量取证券简称，只查传进来的这几只。

        模拟盘成交记录这类只存了代码的地方要在读取时补名字；不走
        ``list_instruments``，那条 SQL 会为全表聚合最新收盘价，为几十个代码付
        整个 daily_bars 的代价不划算。
        """

        keys = tuple(dict.fromkeys((str(m).upper(), str(c)) for m, c in refs))
        if not keys:
            return {}
        placeholders = ", ".join("(?, ?)" for _ in keys)
        parameters = [value for key in keys for value in key]
        with self._store.locked_read_session() as connection:
            rows = connection.execute(
                f"""
                SELECT market, code, name FROM instruments
                WHERE (market, code) IN ({placeholders}) AND name IS NOT NULL
                """,
                parameters,
            ).fetchall()
        return {
            (str(market), str(code)): str(name) for market, code, name in rows if str(name).strip()
        }

    def ensure_instruments(self, instruments: Iterable[InstrumentRef]) -> int:
        """Register discovered online instruments without discarding existing bars."""

        self._store._require_writer()
        rows = [
            {
                "market": ref.market,
                "code": ref.code,
                "name": _clean_name(ref.name),
                "instrument_type": ref.instrument_type,
                "board": ref.board,
            }
            for ref in instruments
        ]
        if not rows:
            return 0
        frame = pd.DataFrame(rows).drop_duplicates(subset=["market", "code"], keep="last")
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_discovered_instruments", frame)
                matched = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM instruments AS instruments
                    INNER JOIN _discovered_instruments AS discovered
                      ON instruments.market = discovered.market
                     AND instruments.code = discovered.code
                    """
                ).fetchone()
                connection.execute(
                    """
                    INSERT INTO instruments (
                        market, code, name, instrument_type, board, source_path,
                        first_date, last_date, bar_count, source_state, updated_at
                    )
                    SELECT market, code, name, instrument_type, board, NULL,
                           NULL, NULL, 0, 'active', ?
                    FROM _discovered_instruments
                    ON CONFLICT (market, code) DO UPDATE SET
                        name = COALESCE(excluded.name, instruments.name),
                        instrument_type = excluded.instrument_type,
                        board = excluded.board,
                        source_state = 'active',
                        updated_at = CASE
                            WHEN instruments.name IS DISTINCT FROM
                                     COALESCE(excluded.name, instruments.name)
                              OR instruments.instrument_type IS DISTINCT FROM
                                     excluded.instrument_type
                              OR instruments.board IS DISTINCT FROM excluded.board
                              OR instruments.source_state IS DISTINCT FROM 'active'
                            THEN excluded.updated_at
                            ELSE instruments.updated_at
                        END
                    """,
                    [_now()],
                )
                connection.unregister("_discovered_instruments")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        matched_count = int(matched[0] if matched else 0)
        return max(len(frame) - matched_count, 0)

    def replace_local_bars(
        self,
        market: str,
        code: str,
        instrument_type: InstrumentType,
        frame: pd.DataFrame,
        *,
        name: str | None = None,
        source_path: str | None = None,
        board: InstrumentBoard | None = None,
        price_basis: str | None = None,
    ) -> int:
        """Replace one instrument's rows **within one price basis**; local beats online.

        ``price_basis`` 缺省按 source 推断为 raw（不复权）；
        确有后复权本地文件时显式传 ``"hfq"``，否则默认读取路径看不到它。传了哪个
        口径就只替换哪个口径——其它口径的行原样保留。
        """

        self._store._require_writer()
        market = market.strip().upper()
        code = code.strip()
        # 与 ``_normalize_frame`` 同一套推断：本地写入默认 raw。替换的范围必须是这一
        # 个口径，否则给同一个标的写 hfq 会把它来之不易的 raw 全历史静默删掉。
        resolved_basis = price_basis or DEFAULT_PRICE_BASIS
        resolved_board = board or classify_board(market, code)
        if resolved_board is None:
            raise ValueError(f"证券板块无效: {market} {code}")
        incoming = self._store._normalize_frame(
            frame,
            market=market,
            code=code,
            instrument_type=instrument_type,
            board=resolved_board,
            source="local",
            price_basis=price_basis,
        )
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                compare_columns = ", ".join(_BAR_INDICATOR_COLUMNS)
                if incoming.empty:
                    # 空帧等于"删光这个标的在这个口径下的行"：只有本来就没有行才算没变。
                    stored = connection.execute(
                        "SELECT COUNT(*) FROM daily_bars "
                        "WHERE market = ? AND code = ? AND price_basis = ?",
                        [market, code, resolved_basis],
                    ).fetchone()
                    unchanged = int(stored[0] if stored else 0) == 0
                else:
                    connection.register("_incoming_local_bars", incoming)
                    # 这一条路径会删掉该标的在这个口径下的全部行，所以"没变"必须是两侧集合
                    # 互相相等，而不是只比对来行情覆盖的那些日期。必须在 DELETE 之前算。
                    unchanged_row = connection.execute(
                        f"""
                        SELECT (
                            (SELECT COUNT(*) FROM (
                                SELECT {compare_columns} FROM daily_bars
                                WHERE market = ? AND code = ? AND price_basis = ?
                                EXCEPT ALL
                                SELECT {compare_columns} FROM _incoming_local_bars
                            )) + (
                            SELECT COUNT(*) FROM (
                                SELECT {compare_columns} FROM _incoming_local_bars
                                EXCEPT ALL
                                SELECT {compare_columns} FROM daily_bars
                                WHERE market = ? AND code = ? AND price_basis = ?
                            ))
                        ) = 0
                        """,
                        [market, code, resolved_basis, market, code, resolved_basis],
                    ).fetchone()
                    unchanged = bool(unchanged_row and unchanged_row[0])
                connection.execute(
                    "DELETE FROM daily_bars WHERE market = ? AND code = ? AND price_basis = ?",
                    [market, code, resolved_basis],
                )
                if not incoming.empty:
                    columns = ", ".join(_BAR_COLUMNS)
                    connection.execute(
                        f"INSERT INTO daily_bars ({columns}) "
                        f"SELECT {columns} FROM _incoming_local_bars"
                    )
                    connection.unregister("_incoming_local_bars")
                self._store._refresh_instrument(
                    connection,
                    market,
                    code,
                    instrument_type,
                    board=resolved_board,
                    name=name,
                    source_path=source_path,
                    provider="local",
                    force_updated_at=not unchanged,
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(incoming)

    def upsert_local_bars(
        self, frame: pd.DataFrame, *, price_basis: str | None = None
    ) -> tuple[int, int]:
        """Write local rows, overwriting any row on the same date.

        Local data wins over online data: every incoming ``(market, code,
        trade_date, price_basis)`` key replaces whatever already sits there,
        regardless of whether the previous row came from an online sync or an
        earlier local import. Dates absent from ``frame`` are left untouched so
        a partial import cannot silently drop history.

        ``price_basis`` 缺省按 source 推断为 raw；后复权本地文件显式传 ``"hfq"``。

        Returns ``(written_rows, replaced_rows)``.
        """

        self._store._require_writer()
        if frame.empty:
            return (0, 0)
        incoming_frame = frame.copy(deep=True)
        if "board" not in incoming_frame.columns:
            incoming_frame["board"] = [
                classify_board(str(market), str(code))
                for market, code in incoming_frame[["market", "code"]].itertuples(
                    index=False, name=None
                )
            ]
        required = {"market", "code", "instrument_type", "board", *_FRAME_COLUMNS}
        missing = sorted(required - set(incoming_frame.columns))
        if missing:
            raise ValueError(f"本地行情数据缺少字段: {', '.join(missing)}")
        if incoming_frame[["market", "code", "instrument_type", "board"]].isna().any().any():
            raise ValueError("本地行情数据缺少标的身份字段")
        normalized_parts: list[pd.DataFrame] = []
        for (market, code, instrument_type, board), group in incoming_frame.groupby(
            ["market", "code", "instrument_type", "board"], sort=False
        ):
            normalized_parts.append(
                self._store._normalize_frame(
                    group,
                    market=str(market),
                    code=str(code),
                    instrument_type=cast(InstrumentType, str(instrument_type)),
                    board=cast(InstrumentBoard, str(board)),
                    source="local",
                    price_basis=price_basis,
                )
            )
        if not normalized_parts:
            return (0, 0)
        incoming = pd.concat(normalized_parts, ignore_index=True)
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        )
        incoming = incoming.sort_values(
            ["market", "code", "trade_date"], kind="stable"
        ).reset_index(drop=True)
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_incoming_local_upsert", incoming)
                replaced_row = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM _incoming_local_upsert AS incoming
                    INNER JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                    """
                ).fetchone()
                # 哪些标的发生了一次"会影响指标值"的改动。逐列比对的口径与在线写入侧
                # 一致，``imported_at`` / ``source`` / ``provider`` 不参与（见
                # ``_BAR_INDICATOR_COLUMNS``）。
                changed_key_rows = connection.execute(
                    """
                    SELECT DISTINCT incoming.market, incoming.code
                    FROM _incoming_local_upsert AS incoming
                    LEFT JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                    WHERE existing.market IS NULL
                      OR incoming.instrument_type IS DISTINCT FROM existing.instrument_type
                      OR incoming.board IS DISTINCT FROM existing.board
                      OR incoming.open IS DISTINCT FROM existing.open
                      OR incoming.high IS DISTINCT FROM existing.high
                      OR incoming.low IS DISTINCT FROM existing.low
                      OR incoming.close IS DISTINCT FROM existing.close
                      OR incoming.volume IS DISTINCT FROM existing.volume
                      OR incoming.amount IS DISTINCT FROM existing.amount
                      OR incoming.bar_status IS DISTINCT FROM existing.bar_status
                    """
                ).fetchall()
                changed_keys = {
                    (str(market).strip().upper(), str(code).strip())
                    for market, code in changed_key_rows
                }
                connection.execute(
                    """
                    DELETE FROM daily_bars AS existing
                    USING _incoming_local_upsert AS incoming
                    WHERE existing.market = incoming.market
                      AND existing.code = incoming.code
                      AND existing.trade_date = incoming.trade_date
                      AND existing.price_basis = incoming.price_basis
                    """
                )
                connection.execute(
                    f"""
                    INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
                    SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
                    FROM _incoming_local_upsert AS incoming
                    """
                )
                for market, code, instrument_type, board in (
                    incoming[["market", "code", "instrument_type", "board"]]
                    .drop_duplicates()
                    .itertuples(index=False, name=None)
                ):
                    self._store._refresh_instrument(
                        connection,
                        market,
                        code,
                        instrument_type,
                        board,
                        provider="local",
                        force_updated_at=(str(market).strip().upper(), str(code).strip())
                        in changed_keys,
                    )
                connection.unregister("_incoming_local_upsert")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return (len(incoming), int(replaced_row[0] if replaced_row else 0))

    def delete_bars(
        self,
        *,
        source: str | None = None,
        markets: Sequence[str] | None = None,
        codes: Sequence[str] | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> int:
        """Delete stored daily bars, returning how many rows were removed.

        This is the recovery path for a bad import. Rows written by
        ``upsert_local_bars`` outrank online rows forever, so without a way to
        drop them a single wrong import can only be undone by rebuilding the
        database. Pass ``source="local"`` to undo an import while keeping
        everything an online sync produced; omit every filter to clear the
        table outright.
        """

        self._store._require_writer()
        conditions: list[str] = []
        parameters: list[object] = []
        normalized_source = source.strip().lower() if source else ""
        if normalized_source:
            conditions.append("source = ?")
            parameters.append(normalized_source)
        _append_filter(
            conditions,
            parameters,
            "market",
            (item.strip().upper() for item in markets or ()),
        )
        _append_filter(conditions, parameters, "code", (item.strip() for item in codes or ()))
        if start_date is not None:
            conditions.append("trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("trade_date <= ?")
            parameters.append(end_date)
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                row = connection.execute(
                    f"SELECT COUNT(*) FROM daily_bars{where}", parameters
                ).fetchone()
                removed = int(row[0] if row else 0)
                if removed:
                    # 先记下这次真正受影响的标的：覆盖区间只能按它们重算。
                    # 不收敛的话，删 20 只票会把 5000 只票的 updated_at 一起改写，
                    # 而 updated_at 是指标缓存的数据版本号——一次小修复会触发全市场重算。
                    affected = [
                        (str(market).strip().upper(), str(code).strip())
                        for market, code in connection.execute(
                            f"SELECT DISTINCT market, code FROM daily_bars{where}", parameters
                        ).fetchall()
                    ]
                    connection.execute(f"DELETE FROM daily_bars{where}", parameters)
                    # 覆盖元数据不跟着删就会变成"数据没了但库以为自己还有"，
                    # 于是先删后下只补首尾两段，中间那段静默消失。
                    self._store._refresh_instrument_coverage(connection, affected)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return removed

    def reset_instrument_coverage(self, refs: Sequence[tuple[str, str]]) -> int:
        """Zero the coverage columns of the given instruments, returning how many moved.

        先删后下的入口用得上：删除可能一行都没命中（上一次重刷删了没补回来，
        或者标的本来就是空的），此时 ``delete_bars`` 不会重算覆盖，留着旧区间
        会让这次重下又只补首尾两段——而那两段对一只早已上市的票都是空的。
        """

        self._store._require_writer()
        symbols = pd.DataFrame(
            [
                {"market": market.strip().upper(), "code": code.strip()}
                for market, code in refs
                if market.strip() and code.strip()
            ]
        ).drop_duplicates()
        if symbols.empty:
            return 0
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_coverage_reset", symbols)
                try:
                    row = connection.execute(
                        """
                        SELECT COUNT(*)
                        FROM instruments AS instruments
                        INNER JOIN _coverage_reset AS reset
                            ON instruments.market = reset.market
                           AND instruments.code = reset.code
                        WHERE instruments.bar_count > 0
                           OR instruments.first_date IS NOT NULL
                           OR instruments.last_date IS NOT NULL
                        """
                    ).fetchone()
                    affected = int(row[0] if row else 0)
                    if affected:
                        connection.execute(
                            """
                            UPDATE instruments SET
                                first_date = NULL, last_date = NULL,
                                bar_count = 0, updated_at = ?
                            FROM _coverage_reset AS reset
                            WHERE instruments.market = reset.market
                              AND instruments.code = reset.code
                            """,
                            [_now()],
                        )
                finally:
                    connection.unregister("_coverage_reset")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return affected

    def _prepare_online_frame(
        self,
        frame: pd.DataFrame,
        provider: str,
    ) -> tuple[pd.DataFrame, dict[tuple[str, str], str | None]] | None:
        """校验并规范化一只标的的在线日线，返回（待写入帧, 名称映射）。"""

        if provider not in {"tdx", "eastmoney", "tencent"}:
            raise ValueError(f"在线行情数据源无效: {provider}")
        if frame.empty:
            return None
        incoming_frame = frame.copy(deep=True)
        names_by_key: dict[tuple[str, str], str | None] = {}
        if "name" in incoming_frame.columns:
            for market, code, name in (
                incoming_frame[["market", "code", "name"]]
                .drop_duplicates(subset=["market", "code"], keep="last")
                .itertuples(index=False, name=None)
            ):
                names_by_key[(str(market).strip().upper(), str(code).strip())] = _clean_name(name)
        if "board" not in incoming_frame.columns:
            incoming_frame["board"] = [
                classify_board(str(market), str(code))
                for market, code in incoming_frame[["market", "code"]].itertuples(
                    index=False, name=None
                )
            ]
        required = {"market", "code", "instrument_type", "board", *_FRAME_COLUMNS}
        missing = sorted(required - set(incoming_frame.columns))
        if missing:
            raise ValueError(f"在线行情数据缺少字段: {', '.join(missing)}")
        if incoming_frame[["market", "code", "instrument_type", "board"]].isna().any().any():
            raise ValueError("在线行情数据缺少标的身份字段")
        normalized_parts: list[pd.DataFrame] = []
        group_columns = ["market", "code", "instrument_type", "board"]
        if "provider" in incoming_frame.columns:
            if incoming_frame["provider"].isna().any():
                raise ValueError("在线行情数据缺少来源字段")
            valid_providers = {"tdx", "eastmoney", "tencent"}
            unknown = set(incoming_frame["provider"].dropna().astype(str)) - valid_providers
            if unknown:
                raise ValueError(f"在线行情数据源无效: {', '.join(sorted(unknown))}")
            group_columns.append("provider")
        for grouped in incoming_frame.groupby(group_columns, sort=False):
            keys, group = grouped
            market, code, instrument_type, board = keys[:4]
            group_provider = str(keys[4]) if len(keys) == 5 else provider
            normalized_parts.append(
                self._store._normalize_frame(
                    group,
                    market=str(market),
                    code=str(code),
                    instrument_type=cast(InstrumentType, str(instrument_type)),
                    board=cast(InstrumentBoard, str(board)),
                    source="online",
                    provider=group_provider,
                )
            )
        if not normalized_parts:
            return None
        incoming = pd.concat(normalized_parts, ignore_index=True)
        incoming = incoming.sort_values(
            ["market", "code", "trade_date"], kind="stable"
        ).reset_index(drop=True)
        # 同一只票可能被拆进两个 (instrument_type, board) 分组各写一次，concat 之后就
        # 出现重复键。daily_bars 上有 UNIQUE(market, code, trade_date, price_basis)，而
        # DELETE ... USING 对重复的 incoming 行只删一次 ⇒ 撞约束整批回滚，同批几百只票
        # 的在线数据一起丢。本地写路径（upsert_local_bars）本来就有这一步。
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        ).reset_index(drop=True)
        return incoming, names_by_key

    def _upsert_online_frame(
        self,
        connection: PostgresStateSession,
        incoming: pd.DataFrame,
        provider: str,
        names_by_key: dict[tuple[str, str], str | None],
    ) -> tuple[int, int]:
        """把一只标的的在线日线写进调用方的事务里，返回（新写入, 已有在线行）。

        保护规则与计数跟 ``upsert_online_bars`` 同一套，只是事务由调用方开——批量入口
        因此能把多只标的的写入合到一个事务里（提交一次约 11 ms，日更五千多只时这是最大
        的一块固定开销）。
        """
        connection.register("_incoming_online_bars", incoming)
        eligible_row = connection.execute(
            """
            SELECT COUNT(*)
            FROM _incoming_online_bars AS incoming
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
                WHERE local.market = incoming.market
                  AND local.code = incoming.code
                  AND local.trade_date = incoming.trade_date
                  AND local.price_basis = incoming.price_basis
                  AND local.source = 'local'
            )
              -- 被 completed/provisional 保护跳过的行不会真正写入，不能计进
              -- written_bars，否则重放历史日线时报表虚高。
              AND NOT EXISTS (
                SELECT 1 FROM daily_bars AS existing
                WHERE existing.market = incoming.market
                  AND existing.code = incoming.code
                  AND existing.trade_date = incoming.trade_date
                  AND existing.price_basis = incoming.price_basis
                  AND existing.source = 'online'
                  AND existing.bar_status = 'completed'
                  AND incoming.bar_status = 'provisional'
            )
            """
        ).fetchone()
        existing_online_row = connection.execute(
            """
            SELECT COUNT(*)
            FROM _incoming_online_bars AS incoming
            INNER JOIN daily_bars AS existing
              ON existing.market = incoming.market
             AND existing.code = incoming.code
             AND existing.trade_date = incoming.trade_date
             AND existing.price_basis = incoming.price_basis
             AND existing.source = 'online'
            """
        ).fetchone()
        eligible_count = int(eligible_row[0] if eligible_row else 0)
        existing_online_count = int(existing_online_row[0] if existing_online_row else 0)
        changed_key_rows = connection.execute(
            """
            SELECT DISTINCT incoming.market, incoming.code
            FROM _incoming_online_bars AS incoming
            LEFT JOIN daily_bars AS existing
              ON existing.market = incoming.market
             AND existing.code = incoming.code
             AND existing.trade_date = incoming.trade_date
             AND existing.price_basis = incoming.price_basis
             AND existing.source = 'online'
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
                WHERE local.market = incoming.market
                  AND local.code = incoming.code
                  AND local.trade_date = incoming.trade_date
                  AND local.price_basis = incoming.price_basis
                  AND local.source = 'local'
            )
              AND (
                  existing.market IS NULL
                  OR existing.instrument_type IS DISTINCT FROM incoming.instrument_type
                  OR existing.board IS DISTINCT FROM incoming.board
                  OR existing.open IS DISTINCT FROM incoming.open
                  OR existing.high IS DISTINCT FROM incoming.high
                  OR existing.low IS DISTINCT FROM incoming.low
                  OR existing.close IS DISTINCT FROM incoming.close
                  OR existing.volume IS DISTINCT FROM incoming.volume
                  OR existing.amount IS DISTINCT FROM incoming.amount
                  OR existing.provider IS DISTINCT FROM incoming.provider
                  OR existing.bar_status IS DISTINCT FROM incoming.bar_status
              )
              -- completed → provisional 是下面刻意拒绝写入的差异：行情一个字节
              -- 都没变，不该 bump updated_at（那会作废该标的的全部指标缓存）。
              AND (
                  existing.market IS NULL
                  OR NOT (
                      existing.bar_status = 'completed'
                      AND incoming.bar_status = 'provisional'
                  )
              )
            """
        ).fetchall()
        changed_keys = {
            (str(market).strip().upper(), str(code).strip()) for market, code in changed_key_rows
        }
        connection.execute(
            """
            DELETE FROM daily_bars AS existing
            USING _incoming_online_bars AS incoming
            WHERE existing.market = incoming.market
              AND existing.code = incoming.code
              AND existing.trade_date = incoming.trade_date
              AND existing.price_basis = incoming.price_basis
              AND existing.source = 'online'
              -- 盘中重放（重试 / --as-of / 定时任务）不该把已收盘的行降级成
              -- provisional：所有读路径都只认 completed，覆盖之后这一天会对
              -- 选股、回测、画图整体消失。
              AND NOT (
                existing.bar_status = 'completed'
                AND incoming.bar_status = 'provisional'
              )
            """
        )
        connection.execute(
            f"""
            INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
            SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
            FROM _incoming_online_bars AS incoming
            WHERE NOT EXISTS (
                SELECT 1 FROM daily_bars AS local
                WHERE local.market = incoming.market
                  AND local.code = incoming.code
                  AND local.trade_date = incoming.trade_date
                  AND local.price_basis = incoming.price_basis
                  AND local.source = 'local'
            )
            AND NOT EXISTS (
                SELECT 1 FROM daily_bars AS existing
                WHERE existing.market = incoming.market
                  AND existing.code = incoming.code
                  AND existing.trade_date = incoming.trade_date
                  AND existing.price_basis = incoming.price_basis
                  AND existing.source = 'online'
                  AND existing.bar_status = 'completed'
                  AND incoming.bar_status = 'provisional'
            )
            """
        )
        provenance_by_key: dict[tuple[str, str], set[str]] = {}
        for row in incoming[["market", "code", "provider"]].itertuples(index=False, name=None):
            provenance_by_key.setdefault((str(row[0]), str(row[1])), set()).add(str(row[2]))
        for market, code, instrument_type, board in (
            incoming[["market", "code", "instrument_type", "board"]]
            .drop_duplicates()
            .itertuples(index=False, name=None)
        ):
            key = (str(market).strip().upper(), str(code).strip())
            source_providers = provenance_by_key.get(key, {provider})
            instrument_provider = (
                next(iter(source_providers)) if len(source_providers) == 1 else "mixed"
            )
            self._store._refresh_instrument(
                connection,
                market,
                code,
                instrument_type,
                board,
                name=names_by_key.get((str(market).upper(), str(code))),
                provider=instrument_provider,
                force_updated_at=key in changed_keys,
            )
        connection.unregister("_incoming_online_bars")
        return (eligible_count, existing_online_count)

    def upsert_online_bars(
        self,
        frame: pd.DataFrame,
        *,
        provider: str = "eastmoney",
    ) -> tuple[int, int]:
        """Upsert online rows without overwriting any local row."""

        self._store._require_writer()
        prepared = self._prepare_online_frame(frame, provider)
        if prepared is None:
            return (0, 0)
        incoming, names_by_key = prepared
        with self._store.locked_write_transaction() as connection:
            return self._upsert_online_frame(connection, incoming, provider, names_by_key)

    def upsert_online_bars_many(
        self,
        frames: Sequence[pd.DataFrame],
        *,
        provider: str = "eastmoney",
    ) -> list[tuple[int, int]]:
        """多只标的的在线日线合成一个事务写入，按传入顺序返回每只的计数。

        逐只写实测 42 ms（其中 11.4 ms 是事务本身），五千多只就是几分钟的写锁占用。
        这里把整批的删除、插入与覆盖区间刷新各压成一条语句：1,104 万行、200 只一批的
        临时库上实测 0.66 ms/只（逐只 23.2 ms），行与 instruments 覆盖逐位一致。
        同一批里重复的 (market, code, trade_date) 按「末次胜出」保留，与逐只写一致。
        """

        self._store._require_writer()
        prepared = [self._prepare_online_frame(frame, provider) for frame in frames]
        results: list[tuple[int, int]] = [(0, 0)] * len(frames)
        active = [(index, item) for index, item in enumerate(prepared) if item is not None]
        if not active:
            return results
        incoming = pd.concat([item[0] for _, item in active], ignore_index=True)
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        ).reset_index(drop=True)
        names_by_key: dict[tuple[str, str], str | None] = {}
        for _, item in active:
            names_by_key.update(item[1])
        with self._store.locked_write_transaction() as connection:
            connection.register("_incoming_online_bars", incoming)
            try:
                eligible_rows = connection.execute(
                    """
                    SELECT incoming.market, incoming.code, incoming.trade_date,
                        incoming.price_basis,
                        SUM(CASE WHEN NOT EXISTS (
                                SELECT 1 FROM daily_bars AS local
                                WHERE local.market = incoming.market
                                  AND local.code = incoming.code
                                  AND local.trade_date = incoming.trade_date
                                  AND local.price_basis = incoming.price_basis
                                  AND local.source = 'local')
                            AND NOT EXISTS (
                                SELECT 1 FROM daily_bars AS existing
                                WHERE existing.market = incoming.market
                                  AND existing.code = incoming.code
                                  AND existing.trade_date = incoming.trade_date
                                  AND existing.price_basis = incoming.price_basis
                                  AND existing.source = 'online'
                                  AND existing.bar_status = 'completed'
                                  AND incoming.bar_status = 'provisional')
                            THEN 1 ELSE 0 END)
                    FROM _incoming_online_bars AS incoming
                    GROUP BY incoming.market, incoming.code, incoming.trade_date,
                             incoming.price_basis
                    """
                ).fetchall()
                existing_rows = connection.execute(
                    """
                    SELECT incoming.market, incoming.code, incoming.trade_date,
                        incoming.price_basis, COUNT(*)
                    FROM _incoming_online_bars AS incoming
                    INNER JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    GROUP BY incoming.market, incoming.code, incoming.trade_date,
                             incoming.price_basis
                    """
                ).fetchall()
                changed_rows = connection.execute(
                    """
                    SELECT DISTINCT incoming.market, incoming.code
                    FROM _incoming_online_bars AS incoming
                    LEFT JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    WHERE NOT EXISTS (
                        SELECT 1 FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                      AND (
                          existing.market IS NULL
                          OR existing.instrument_type IS DISTINCT FROM incoming.instrument_type
                          OR existing.board IS DISTINCT FROM incoming.board
                          OR existing.open IS DISTINCT FROM incoming.open
                          OR existing.high IS DISTINCT FROM incoming.high
                          OR existing.low IS DISTINCT FROM incoming.low
                          OR existing.close IS DISTINCT FROM incoming.close
                          OR existing.volume IS DISTINCT FROM incoming.volume
                          OR existing.amount IS DISTINCT FROM incoming.amount
                          OR existing.provider IS DISTINCT FROM incoming.provider
                          OR existing.bar_status IS DISTINCT FROM incoming.bar_status
                      )
                      AND (
                          existing.market IS NULL
                          OR NOT (
                              existing.bar_status = 'completed'
                              AND incoming.bar_status = 'provisional'
                          )
                      )
                    """
                ).fetchall()
                changed_keys = {
                    (str(market).strip().upper(), str(code).strip())
                    for market, code in changed_rows
                }
                connection.execute(
                    """
                    DELETE FROM daily_bars AS existing
                    USING _incoming_online_bars AS incoming
                    WHERE existing.market = incoming.market
                      AND existing.code = incoming.code
                      AND existing.trade_date = incoming.trade_date
                      AND existing.price_basis = incoming.price_basis
                      AND existing.source = 'online'
                      AND NOT (
                        existing.bar_status = 'completed'
                        AND incoming.bar_status = 'provisional'
                      )
                    """
                )
                connection.execute(
                    f"""
                    INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
                    SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
                    FROM _incoming_online_bars AS incoming
                    WHERE NOT EXISTS (
                        SELECT 1 FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM daily_bars AS existing
                        WHERE existing.market = incoming.market
                          AND existing.code = incoming.code
                          AND existing.trade_date = incoming.trade_date
                          AND existing.price_basis = incoming.price_basis
                          AND existing.source = 'online'
                          AND existing.bar_status = 'completed'
                          AND incoming.bar_status = 'provisional'
                    )
                    """
                )
                meta_rows = connection.execute(
                    "SELECT market, code, ANY_VALUE(instrument_type), ANY_VALUE(board) "
                    "FROM _incoming_online_bars GROUP BY market, code"
                ).fetchall()
                provenance: dict[tuple[str, str], set[str]] = {}
                for market, code, row_provider in connection.execute(
                    "SELECT market, code, provider FROM _incoming_online_bars GROUP BY 1, 2, 3"
                ).fetchall():
                    provenance.setdefault(
                        (str(market).strip().upper(), str(code).strip()), set()
                    ).add(str(row_provider))
                entries = []
                for market, code, instrument_type, board in meta_rows:
                    key = (str(market).strip().upper(), str(code).strip())
                    providers = provenance.get(key, {provider})
                    entries.append(
                        (
                            market,
                            code,
                            instrument_type,
                            board,
                            names_by_key.get(key),
                            next(iter(providers)) if len(providers) == 1 else "mixed",
                            None,
                            "active",
                            key in changed_keys,
                        )
                    )
                self._store._refresh_instruments_batch(connection, entries)
            finally:
                connection.unregister("_incoming_online_bars")

        # 计数按 (市场, 代码, 交易日, 口径) 分组，按每个帧自己的行回填——同一只票的不同
        # 日期可能分属两个帧（例如一条历史行加一条盘中行），按代码汇总会把它们混在一起。
        # 同一个 (代码, 交易日) 出现在两个帧里时批量看到的是写入前的快照，与逐只顺序写的
        # 第二帧会计到 existing_online 不同；同步器每只只取一帧，不会触发。
        def row_key(
            market: object, code: object, day: object, basis: object
        ) -> tuple[str, str, object, str]:
            return (
                str(market).strip().upper(),
                str(code).strip(),
                pd.Timestamp(day).date(),
                str(basis),
            )

        eligible = {
            row_key(market, code, day, basis): int(count)
            for market, code, day, basis, count in eligible_rows
        }
        existing = {
            row_key(market, code, day, basis): int(count)
            for market, code, day, basis, count in existing_rows
        }
        for index, item in active:
            keys = {
                row_key(market, code, day, basis)
                for market, code, day, basis in item[0][
                    ["market", "code", "trade_date", "price_basis"]
                ]
                .drop_duplicates()
                .itertuples(index=False, name=None)
            }
            results[index] = (
                sum(eligible.get(key, 0) for key in keys),
                sum(existing.get(key, 0) for key in keys),
            )
        return results

    def merge_online_stage(self, stage_path: str | Path) -> StageMergeReport:
        """单个分片就是「多分片合并」的特例。"""

        return self.merge_online_stages([stage_path])

    def merge_online_stages(
        self,
        stage_paths: Sequence[str | Path],
        *,
        progress: Callable[[int, int], None] | None = None,
    ) -> StageMergeReport:
        """一次把所有分片合并进主库。

        逐片合并会把 1,100 万行的 ``daily_bars`` 按「计数、变更键、删除、写入」重复扫
        8 遍；一次并进来只扫一遍。``progress`` 按步骤回调（拖挂分片、建临时表、刷新
        覆盖区间），不按分片号。
        """

        self._store._require_writer()
        paths = [Path(item).expanduser().resolve() for item in stage_paths]
        if not paths:
            return StageMergeReport(
                staged_rows=0,
                merged_rows=0,
                existing_online_rows=0,
                affected_instruments=0,
            )
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"行情分片数据库不存在: {path}")
        steps = len(paths) + 2
        done = 0
        with self._store.locked_write_connection() as connection:
            staged_columns = (
                "market, code, instrument_type, board, trade_date,"
                " open, high, low, close, volume, amount, source,"
                " provider, price_basis, bar_status, imported_at"
            )
            try:
                connection.execute(
                    f"CREATE TEMP TABLE _postgres_stage_input AS "
                    f"SELECT {staged_columns} FROM daily_bars WITH NO DATA"
                )
                for path in paths:
                    connection.copy_csv("_postgres_stage_input", path)
                    done += 1
                    if progress is not None:
                        progress(done, steps)
                union = f"SELECT {staged_columns} FROM _postgres_stage_input"
                # daily_bars 的唯一键是 (market, code, trade_date, price_basis)，
                # 而 DELETE ... USING 对重复的 incoming 行只删一次：不去重的话，
                # 上游目标列表或跨 provider 出现重复键就会让整批 INSERT 撞约束回滚，
                # 几个小时的下载成果全部作废。逐只写入路径早已 drop_duplicates，
                # 合并路径也必须先收敛到每键一行（保留最后导入的那条）。
                connection.execute(
                    f"""
                    CREATE TEMP TABLE _staged_online AS
                    SELECT {staged_columns} FROM (
                        SELECT *, row_number() OVER (
                            PARTITION BY market, code, trade_date, price_basis
                            ORDER BY imported_at DESC NULLS LAST
                        ) AS _rn
                        FROM ({union})
                    ) WHERE _rn = 1
                    """
                )
                done += 1
                if progress is not None:
                    progress(done, steps)
                staged_row = connection.execute("SELECT COUNT(*) FROM _staged_online").fetchone()
                existing_online_row = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM _staged_online AS incoming
                    INNER JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    """
                ).fetchone()
                changed_key_rows = connection.execute(
                    """
                    SELECT DISTINCT incoming.market, incoming.code
                    FROM _staged_online AS incoming
                    LEFT JOIN daily_bars AS existing
                      ON existing.market = incoming.market
                     AND existing.code = incoming.code
                     AND existing.trade_date = incoming.trade_date
                     AND existing.price_basis = incoming.price_basis
                     AND existing.source = 'online'
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                      AND (
                          existing.market IS NULL
                          OR existing.instrument_type IS DISTINCT FROM incoming.instrument_type
                          OR existing.board IS DISTINCT FROM incoming.board
                          OR existing.open IS DISTINCT FROM incoming.open
                          OR existing.high IS DISTINCT FROM incoming.high
                          OR existing.low IS DISTINCT FROM incoming.low
                          OR existing.close IS DISTINCT FROM incoming.close
                          OR existing.volume IS DISTINCT FROM incoming.volume
                          OR existing.amount IS DISTINCT FROM incoming.amount
                          OR existing.provider IS DISTINCT FROM incoming.provider
                          OR existing.bar_status IS DISTINCT FROM incoming.bar_status
                      )
                      -- completed → provisional 的差异正是下面刻意拒绝写入的那类；一行都
                      -- 没变就不该 bump updated_at（它会作废该标的的全部指标缓存）。
                      AND (
                          existing.market IS NULL
                          OR NOT (
                              existing.bar_status = 'completed'
                              AND incoming.bar_status = 'provisional'
                          )
                      )
                    """
                ).fetchall()
                changed_keys = {
                    (str(market).strip().upper(), str(code).strip())
                    for market, code in changed_key_rows
                }
                keys = connection.execute(
                    """
                    SELECT market, code, instrument_type, board,
                           CASE WHEN COUNT(DISTINCT provider) > 1 THEN 'mixed'
                                ELSE MIN(provider) END AS provider
                    FROM _staged_online
                    GROUP BY market, code, instrument_type, board
                    ORDER BY market, code
                    """
                ).fetchall()
                merged_row = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM _staged_online AS incoming
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS local
                        WHERE local.market = incoming.market
                          AND local.code = incoming.code
                          AND local.trade_date = incoming.trade_date
                          AND local.price_basis = incoming.price_basis
                          AND local.source = 'local'
                    )
                      -- 被 completed/provisional 保护跳过的行不算真正写入。
                      AND NOT EXISTS (
                        SELECT 1
                        FROM daily_bars AS existing
                        WHERE existing.market = incoming.market
                          AND existing.code = incoming.code
                          AND existing.trade_date = incoming.trade_date
                          AND existing.price_basis = incoming.price_basis
                          AND existing.source = 'online'
                          AND existing.bar_status = 'completed'
                          AND incoming.bar_status = 'provisional'
                      )
                    """
                ).fetchone()
                connection.execute("BEGIN")
                try:
                    connection.execute(
                        """
                        DELETE FROM daily_bars AS existing
                        USING _staged_online AS incoming
                        WHERE existing.market = incoming.market
                          AND existing.code = incoming.code
                          AND existing.trade_date = incoming.trade_date
                          AND existing.price_basis = incoming.price_basis
                          AND existing.source = 'online'
                          -- 与 upsert_online_bars 同口径：盘中重放不该把已收盘的行降级
                          -- 成 provisional，否则这一天会从所有默认读路径上整体消失。
                          AND NOT (
                            existing.bar_status = 'completed'
                            AND incoming.bar_status = 'provisional'
                          )
                        """
                    )
                    connection.execute(
                        """
                        INSERT INTO daily_bars (
                            market, code, instrument_type, board, trade_date,
                            open, high, low, close, volume, amount, source,
                            provider, price_basis, bar_status, imported_at
                        )
                        SELECT incoming.market, incoming.code, incoming.instrument_type,
                               incoming.board, incoming.trade_date, incoming.open,
                               incoming.high, incoming.low, incoming.close, incoming.volume,
                               incoming.amount, incoming.source, incoming.provider,
                               incoming.price_basis, incoming.bar_status, incoming.imported_at
                        FROM _staged_online AS incoming
                        WHERE NOT EXISTS (
                            SELECT 1
                            FROM daily_bars AS local
                            WHERE local.market = incoming.market
                              AND local.code = incoming.code
                              AND local.trade_date = incoming.trade_date
                              AND local.price_basis = incoming.price_basis
                              AND local.source = 'local'
                        )
                          -- 上面没删掉（completed/provisional 保护），这里就不能再插，
                          -- 否则撞 (market, code, trade_date, price_basis) 唯一约束。
                          AND NOT EXISTS (
                            SELECT 1
                            FROM daily_bars AS existing
                            WHERE existing.market = incoming.market
                              AND existing.code = incoming.code
                              AND existing.trade_date = incoming.trade_date
                              AND existing.price_basis = incoming.price_basis
                              AND existing.source = 'online'
                              AND existing.bar_status = 'completed'
                              AND incoming.bar_status = 'provisional'
                        )
                        """
                    )
                    # 逐只刷新覆盖区间是 5,227 条 SQL（每条都要按 key 回表聚合一次）；
                    # 合成一条批量语句后只剩一次分组扫描。
                    self._store._refresh_instruments_batch(
                        connection,
                        [
                            (
                                str(market),
                                str(code),
                                str(instrument_type),
                                str(board),
                                None,
                                str(provider),
                                None,
                                "active",
                                (str(market).strip().upper(), str(code).strip()) in changed_keys,
                            )
                            for market, code, instrument_type, board, provider in keys
                        ],
                    )
                    done += 1
                    if progress is not None:
                        progress(done, steps)
                    connection.execute("COMMIT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
            finally:
                connection.execute("DROP TABLE IF EXISTS _staged_online")
                connection.execute("DROP TABLE IF EXISTS _postgres_stage_input")
        return StageMergeReport(
            staged_rows=int(staged_row[0] if staged_row else 0),
            merged_rows=int(merged_row[0] if merged_row else 0),
            existing_online_rows=int(existing_online_row[0] if existing_online_row else 0),
            affected_instruments=len(keys),
        )

    def _count_matching_keys(self, frame: pd.DataFrame) -> int:
        if frame.empty:
            return 0
        with self._store.read_session() as connection:
            connection.register("_keys", frame[["market", "code", "trade_date", "price_basis"]])
            value = connection.execute(
                """
                SELECT COUNT(*)
                FROM daily_bars AS bars
                INNER JOIN _keys AS keys
                  ON bars.market = keys.market
                 AND bars.code = keys.code
                 AND bars.trade_date = keys.trade_date
                 AND bars.price_basis = keys.price_basis
                """
            ).fetchone()
            connection.unregister("_keys")
        return int(value[0] if value else 0)

    def read_bars(
        self,
        market: str,
        code: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
        price_basis: str | None = DEFAULT_PRICE_BASIS,
    ) -> pd.DataFrame:
        """读取单标日线，默认只返回统一口径（raw 不复权）的 K 线。

        ``price_basis=None`` 表示不过滤（维护工具需要看到全部口径时用）。
        """

        market = market.strip().upper()
        code = code.strip()
        conditions = ["market = ?", "code = ?"]
        parameters: list[object] = [market, code]
        if price_basis is not None:
            conditions.append("price_basis = ?")
            parameters.append(price_basis)
        if start_date is not None:
            conditions.append("trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("trade_date <= ?")
            parameters.append(end_date)
        if not include_provisional:
            conditions.append("bar_status = 'completed'")
        query = (
            "SELECT market, code, instrument_type, board, trade_date, open, high, low, close, "
            "volume, amount, source, provider, price_basis, bar_status, imported_at "
            f"FROM daily_bars WHERE {' AND '.join(conditions)} ORDER BY trade_date"
        )
        with self._store.read_session() as connection:
            return self._store._frame_from_query(connection.execute(query, parameters).df())

    def read_close_matrix(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_open: bool = False,
    ) -> pd.DataFrame:
        """Read only close prices, shaped for basket-level curves.

        一篮子的等权曲线只用得到 close。全市场对照要读 5000+ 只票，把
        open/high/low/volume 一起拖出来会让传输量翻好几倍，而这些列一个都用不上，
        所以单独开一个口子。
        """

        conditions = ["bars.bar_status = 'completed'", "bars.price_basis = ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS]
        requested = None if instruments is None else list(instruments)
        symbols = requested or []
        if requested is not None and not symbols:
            return self._store._frame_from_query(pd.DataFrame())
        if start_date is not None:
            conditions.append("bars.trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("bars.trade_date <= ?")
            parameters.append(end_date)
        join_clause = ""
        symbol_frame = pd.DataFrame(columns=["market", "code"])
        use_lateral = False
        if symbols:
            symbol_frame = pd.DataFrame(
                [{"market": item.market, "code": item.code} for item in symbols]
            ).drop_duplicates()
            use_lateral = len(symbol_frame) <= _BATCH_LATERAL_MAX_SYMBOLS
            if not use_lateral:
                join_clause = (
                    " INNER JOIN _requested_symbols AS requested"
                    " ON bars.market = requested.market AND bars.code = requested.code"
                )
        open_column = ", bars.open" if include_open else ""
        selected_open = ", selected.open" if include_open else ""
        condition_text = " AND ".join(conditions)
        if use_lateral:
            query = (
                "SELECT selected.market, selected.code, selected.trade_date, "
                f"selected.close{selected_open} FROM _requested_symbols AS requested "
                "CROSS JOIN LATERAL ("
                "SELECT bars.market, bars.code, bars.trade_date, "
                f"bars.close{open_column} FROM daily_bars AS bars "
                "WHERE bars.market = requested.market AND bars.code = requested.code "
                f"AND {condition_text} ORDER BY bars.trade_date"
                ") AS selected ORDER BY selected.trade_date"
            )
        else:
            # 不在这里按交易日排序：全市场两年有 260 万行，排序会让服务端多花约半秒
            # 并落盘临时文件；下游复权会按标的自行处理日期顺序，透视矩阵本身按日期
            # 建轴，不依赖行的返回顺序。
            query = (
                f"SELECT bars.market, bars.code, bars.trade_date, bars.close{open_column} "
                f"FROM daily_bars AS bars{join_clause} WHERE {condition_text}"
            )
        with self._store.read_session() as connection:
            if symbols:
                connection.register("_requested_symbols", symbol_frame)
            return self._store._frame_from_query(connection.execute(query, parameters).df())

    def latest_trade_date(self) -> date | None:
        """最新一根已完成日线的日期；库里没有任何 bar 时给 ``None``。

        行情是手动同步的，所以「最新交易日」几乎从不等于今天。任何要按"从某天到
        现在"取窗口的调用方都得先问它，否则会把一个空的区间当成"库里没数据"，
        再把原因错怪到标的上。
        """

        with self._store.read_session() as connection:
            row = connection.execute(
                "SELECT MAX(trade_date) FROM daily_bars WHERE bar_status = 'completed'"
                " AND price_basis = ?",
                [DEFAULT_PRICE_BASIS],
            ).fetchone()
        if row is None or row[0] is None:
            return None
        value = row[0]
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value)[:10])

    def replace_benchmark_bars(
        self,
        symbol: str,
        bars: Iterable[tuple[date, float]],
    ) -> int:
        """全量替换某个基准的日线（前复权收盘），旧行一条不留。"""

        self._store._require_writer()
        normalized = symbol.strip()
        if not normalized:
            raise ValueError("基准代码不能为空")
        rows = [(item[0], float(item[1])) for item in bars if isinstance(item[0], date)]
        now = _now()
        with self._store.locked_write_transaction() as connection:
            connection.execute("DELETE FROM benchmark_daily WHERE symbol = ?", [normalized])
            if rows:
                connection.executemany(
                    "INSERT INTO benchmark_daily (symbol, trade_date, close, fetched_at)"
                    " VALUES (?, ?, ?, ?)",
                    [(normalized, trade_date, close, now) for trade_date, close in rows],
                )
        return len(rows)

    def read_benchmark_bars(
        self,
        symbol: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[tuple[date, float]]:
        with self._store.read_session() as connection:
            rows = connection.execute(
                "SELECT trade_date, close FROM benchmark_daily WHERE symbol = ?"
                " AND (? IS NULL OR trade_date >= ?) AND (? IS NULL OR trade_date <= ?)"
                " ORDER BY trade_date",
                [symbol, start_date, start_date, end_date, end_date],
            ).fetchall()
        return [
            (
                value if isinstance(value, date) else date.fromisoformat(str(value)[:10]),
                float(close),
            )
            for value, close in rows
        ]

    def save_market_trading_calendar(
        self,
        trade_dates: Iterable[date],
        *,
        source: str,
        coverage_start: date | None = None,
        coverage_end: date | None = None,
    ) -> int:
        """Persist observed sessions and, when supplied, their fetched coverage window.

        Session rows are retained across rolling refreshes. ``derived_from_bars`` is
        useful for display/scheduling, but it must not overwrite provider provenance.
        Only the provider calendar fetch path may assert a covered date interval.
        """

        self._store._require_writer()
        dates = tuple(sorted({item for item in trade_dates if isinstance(item, date)}))
        normalized_source = source.strip()
        if not dates:
            return 0
        if not normalized_source:
            raise ValueError("交易日历来源不能为空")
        if (coverage_start is None) != (coverage_end is None):
            raise ValueError("交易日历覆盖范围必须同时提供开始和结束日期")
        if coverage_start is not None and coverage_end is not None:
            if normalized_source != "eastmoney_sse_composite":
                raise ValueError("只有权威行情源可以声明交易日历覆盖范围")
            if coverage_start > coverage_end:
                raise ValueError("交易日历覆盖范围开始日期不能晚于结束日期")
            if any(item < coverage_start or item > coverage_end for item in dates):
                raise ValueError("交易日历日期超出声明的覆盖范围")
        now = _now()
        rows = [(item, normalized_source, now) for item in dates]
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.executemany(
                    """
                    INSERT INTO market_trading_calendar (trade_date, source, fetched_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (trade_date) DO UPDATE SET
                        source = CASE
                            WHEN market_trading_calendar.source = 'eastmoney_sse_composite'
                                 AND excluded.source <> 'eastmoney_sse_composite'
                                THEN market_trading_calendar.source
                            ELSE excluded.source
                        END,
                        fetched_at = CASE
                            WHEN market_trading_calendar.source = 'eastmoney_sse_composite'
                                 AND excluded.source <> 'eastmoney_sse_composite'
                                THEN market_trading_calendar.fetched_at
                            ELSE excluded.fetched_at
                        END
                    """,
                    rows,
                )
                if coverage_start is not None and coverage_end is not None:
                    connection.execute(
                        """
                        INSERT INTO market_trading_calendar_coverage
                            (source, coverage_start, coverage_end, fetched_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (source, coverage_start, coverage_end) DO UPDATE SET
                            fetched_at = excluded.fetched_at
                        """,
                        [normalized_source, coverage_start, coverage_end, now],
                    )
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return len(dates)

    def read_authoritative_trading_dates(
        self,
        start_date: date,
        end_date: date,
    ) -> list[date]:
        """Read provider sessions only when persisted fetch windows cover the interval.

        Individual session rows, including two rows at the interval endpoints, do not
        establish complete coverage. Successful provider request windows are persisted
        separately and their union must cover every calendar day in the requested range.
        """

        if start_date > end_date:
            raise ValueError("权威交易日历开始日期不能晚于结束日期")
        source = "eastmoney_sse_composite"
        with self._store.read_session() as connection:
            intervals = connection.execute(
                """
                SELECT coverage_start, coverage_end
                FROM market_trading_calendar_coverage
                WHERE source = ? AND coverage_start <= ? AND coverage_end >= ?
                ORDER BY coverage_start, coverage_end
                """,
                [source, end_date, start_date],
            ).fetchall()
            cursor = start_date
            for interval_start, interval_end in intervals:
                first = (
                    interval_start
                    if isinstance(interval_start, date)
                    else date.fromisoformat(str(interval_start)[:10])
                )
                last = (
                    interval_end
                    if isinstance(interval_end, date)
                    else date.fromisoformat(str(interval_end)[:10])
                )
                if first > cursor:
                    break
                cursor = max(cursor, date.fromordinal(last.toordinal() + 1))
                if cursor > end_date:
                    break
            if cursor <= end_date:
                raise ValueError(
                    f"权威交易日历未覆盖完整日期范围 {start_date} ~ {end_date}；"
                    "仅有日期端点不能证明区间完整"
                )
            frame = connection.execute(
                """
                SELECT trade_date FROM market_trading_calendar
                WHERE source = ? AND trade_date BETWEEN ? AND ?
                ORDER BY trade_date
                """,
                [source, start_date, end_date],
            ).df()
        return list(pd.to_datetime(frame["trade_date"]).dt.date)

    def read_authoritative_calendar_coverage(self) -> list[tuple[date, date]]:
        """Return the raw provider fetch windows declared for the authoritative source.

        只把 ``market_trading_calendar_coverage`` 的行按开始日期排好交出去，不合并、
        不判断"够不够"：能判定什么范围是调用方的策略（:mod:`gap_backfill` 用它决定
        哪些跳空可以推断），存储层只负责说出请求过哪几段。
        """

        source = "eastmoney_sse_composite"
        with self._store.read_session() as connection:
            rows = connection.execute(
                """
                SELECT coverage_start, coverage_end
                FROM market_trading_calendar_coverage
                WHERE source = ?
                ORDER BY coverage_start, coverage_end
                """,
                [source],
            ).fetchall()

        def _as_date(value: object) -> date:
            return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])

        return [(_as_date(start), _as_date(end)) for start, end in rows]

    def upsert_corporate_actions(
        self,
        actions: Sequence[CorporateAction],
        *,
        source: str = "online",
        provider: str = "eastmoney",
    ) -> int:
        """写入分红送转事件，按 ``(market, code, ex_date)`` 覆盖。

        写入本身就是一道校验：``factor_ratio`` 在 :class:`CorporateAction` 构造时
        就已验证为正有限数，算不出因子的事件根本进不来 —— 这是刻意的，宁可缺
        一条事件（校验工具会报出来，表现为某个除权日仍有跳空），也不能写一条错
        因子去静默污染全部历史指标。
        """

        self._store._require_writer()
        normalized_source = source.strip()
        normalized_provider = provider.strip()
        if not normalized_source or not normalized_provider:
            raise ValueError("事件来源与 provider 不能为空")
        now = _now()
        rows = [
            (
                action.market.strip().upper(),
                action.code.strip(),
                action.ex_date,
                float(action.share_ratio),
                float(action.cash_per_share),
                float(action.factor_ratio),
                action.action_type.strip() or "dividend",
                normalized_source,
                normalized_provider,
                now,
            )
            for action in actions
        ]
        if not rows:
            return 0
        with self._store.locked_write_connection() as connection:
            # 事件表是 data_revisions() 的哈希输入：半途写入会留下一个既非旧也非新的
            # 事件版本，指标缓存随后无法判定有效性。必须整批原子提交。
            connection.execute("BEGIN")
            try:
                connection.executemany(
                    """
                    INSERT INTO corporate_actions (
                        market, code, ex_date, share_ratio, cash_per_share,
                        factor_ratio, action_type, source, provider, imported_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (market, code, ex_date) DO UPDATE SET
                        share_ratio = excluded.share_ratio,
                        cash_per_share = excluded.cash_per_share,
                        factor_ratio = excluded.factor_ratio,
                        action_type = excluded.action_type,
                        source = excluded.source,
                        provider = excluded.provider,
                        imported_at = excluded.imported_at
                    """,
                    rows,
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(rows)

    def read_corporate_actions(
        self,
        market: str,
        code: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> pd.DataFrame:
        """读取单标的事件，按除权日升序。"""

        conditions = ["market = ?", "code = ?"]
        parameters: list[object] = [market.strip().upper(), code.strip()]
        if start_date is not None:
            conditions.append("ex_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("ex_date <= ?")
            parameters.append(end_date)
        query = (
            "SELECT market, code, ex_date, share_ratio, cash_per_share, factor_ratio, "
            "action_type, source, provider, imported_at "
            f"FROM corporate_actions WHERE {' AND '.join(conditions)} ORDER BY ex_date"
        )
        with self._store.read_session() as connection:
            return self._corporate_actions_frame(connection.execute(query, parameters).df())

    def read_corporate_actions_batch(
        self,
        instruments: Iterable[InstrumentRef | StockRef | tuple[str, str]],
    ) -> pd.DataFrame:
        """一次取回整批标的的事件，供全市场预加载使用。

        逐标的查事件表会在全市场 5000+ 只的规模下变成 5000 次查询。事件表本身很小
        （五千只 × 平均三十个事件 ≈ 15 万行），按 ``(market, code)`` 组合条件一次
        拉回来更划算，也避免把 N+1 带进回测的预热路径。
        """

        pairs = sorted(
            {
                (item[0].strip().upper(), item[1].strip())
                if isinstance(item, tuple)
                else (item.market.strip().upper(), item.code.strip())
                for item in instruments
            }
        )
        if not pairs:
            return self._store._frame_from_query(pd.DataFrame())
        conditions = " OR ".join(["(market = ? AND code = ?)"] * len(pairs))
        parameters: list[object] = [value for pair in pairs for value in pair]
        query = (
            "SELECT market, code, ex_date, share_ratio, cash_per_share, factor_ratio, "
            "action_type, source, provider, imported_at "
            f"FROM corporate_actions WHERE {conditions} ORDER BY market, code, ex_date"
        )
        with self._store.read_session() as connection:
            return self._corporate_actions_frame(connection.execute(query, parameters).df())

    def read_all_corporate_actions(self) -> pd.DataFrame:
        """读取事件表全部事件。

        全市场观察路径（股票组、模拟盘持仓基准）按标的拆批拼 OR 条件查询时，
        五千多只标的会拆成十几次查询；事件表本身只有几万行，整表一次取回更快，
        也避免把构造大量 InstrumentRef 的时间算进每次请求。
        """

        with self._store.read_session() as connection:
            return self._corporate_actions_frame(
                connection.execute(
                    "SELECT market, code, ex_date, share_ratio, cash_per_share, factor_ratio, "
                    "action_type, source, provider, imported_at FROM corporate_actions "
                    "ORDER BY market, code, ex_date"
                ).df()
            )

    @staticmethod
    def _corporate_actions_frame(frame: pd.DataFrame) -> pd.DataFrame:
        """规范化事件表查询结果。

        刻意不走 ``_frame_from_query``：那个函数是行情专用的，会把 ``trade_date``
        改名成 ``date``。事件表的日期列叫 ``ex_date``，语义是除权除息日而不是
        成交日，套用那套改名只会让调用方拿错列。
        """

        if frame.empty:
            return frame
        normalized = frame.copy()
        normalized["ex_date"] = pd.to_datetime(normalized["ex_date"])
        return normalized

    def market_data_revision(self) -> str:
        """行情与除权事件的整体版本摘要（一次轻量查询）。

        供股票组这类按全市场行情缓存派生矩阵的调用方判断缓存是否仍有效。相比
        ``data_revisions()`` 逐标的返回版本号再在 Python 里拼摘要，这里直接在库里
        聚合：标的表取内容哈希，事件表取行数与最新写入时间（写入总会刷新
        ``imported_at``，删除会改变行数）。
        """

        with self._store.read_session() as connection:
            row = connection.execute(
                """
                SELECT
                    COALESCE((
                        SELECT md5(string_agg(
                            market || '|' || code || '|' || bar_count || '|' ||
                            COALESCE(CAST(last_date AS VARCHAR), '') || '|' ||
                            CAST(updated_at AS VARCHAR),
                            '\n' ORDER BY market, code
                        ))
                        FROM instruments
                    ), ''),
                    (SELECT COUNT(*) FROM corporate_actions),
                    COALESCE(
                        (SELECT CAST(MAX(imported_at) AS VARCHAR) FROM corporate_actions), ''
                    )
                """
            ).fetchone()
        if row is None:
            return ""
        return f"{row[0]}|{row[1]}|{row[2]}"

    def corporate_actions_version(self) -> str:
        """全库事件表内容哈希，指标缓存靠它判断"事件有没有变过"。

        用内容聚合哈希而不是 ``COUNT`` / ``MAX(imported_at)``：后者在事件被改写
        成相同时间戳时会漏判，而哈希直接反映内容。事件全空时返回空串 —— 调用方
        把它当成"没有事件"处理即可，不必特殊分支。
        """

        with self._store.read_session() as connection:
            row = connection.execute(
                """
                SELECT md5(string_agg(
                    market || '|' || code || '|' || CAST(ex_date AS VARCHAR) || '|' ||
                    CAST(share_ratio AS VARCHAR) || '|' || CAST(cash_per_share AS VARCHAR)
                    || '|' || CAST(factor_ratio AS VARCHAR),
                    '\n' ORDER BY market, code, ex_date
                )) AS digest
                FROM corporate_actions
                """
            ).fetchone()
        digest = row[0] if row else None
        return str(digest) if digest else ""

    def read_trading_dates(self) -> list[date]:
        """返回库中实际出现过的交易日，升序。

        刻意不读 ``market_trading_calendar``：那张表需要单独回填，库里可能
        还没数据，而它是空的时候 :meth:`latest_market_trading_date` 会一直
        返回 ``None``。行情自身的日期并集等价于交易日历 —— 单只股票停牌
        不影响其他股票，那天仍是交易日。
        """

        with self._store.read_session() as connection:
            frame = connection.execute(
                "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date"
            ).df()
        # ``.dt.date`` 而不是逐个 isinstance：pandas 的 Timestamp 是 datetime.date
        # 的子类，isinstance 会放它过去，调用方拿到的就是一列 Timestamp。它们和
        # 纯 date 混进 bisect 会抛 TypeError，所以在这里强制降级成 date。
        return list(pd.to_datetime(frame["trade_date"]).dt.date)

    def read_completed_trading_dates(self, *, instrument_type: str | None = None) -> list[date]:
        """Return observed sessions from completed raw bars only.

        Provisional bars and alternate adjusted price bases can add dates that
        are unavailable to the default research/backtest view; they must not
        shift a chronological research split.

        用递归 CTE 做松散索引扫描：每次沿 trade_date 索引跳到下一个日期，避免对
        上千万行日线做全表 DISTINCT（本地 1173 万行实测约 772ms → 约 8ms）。
        """

        conditions = ["bar_status = 'completed'", "price_basis = ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS]
        if instrument_type is not None:
            conditions.append("instrument_type = ?")
            parameters.append(instrument_type)
        condition_text = " AND ".join(conditions)
        query = f"""
            WITH RECURSIVE dates AS (
                (SELECT trade_date FROM daily_bars
                 WHERE {condition_text}
                 ORDER BY trade_date LIMIT 1)
                UNION ALL
                SELECT (
                    SELECT trade_date FROM daily_bars
                    WHERE {condition_text}
                      AND trade_date > dates.trade_date
                    ORDER BY trade_date LIMIT 1
                )
                FROM dates WHERE dates.trade_date IS NOT NULL
            )
            SELECT trade_date FROM dates WHERE trade_date IS NOT NULL ORDER BY trade_date
        """
        with self._store.read_session() as connection:
            rows = connection.execute(query, parameters + parameters).fetchall()
        dates: list[date] = []
        for row in rows:
            value = row[0] if row else None
            if isinstance(value, datetime):
                dates.append(value.date())
            elif isinstance(value, date):
                dates.append(value)
            elif value is not None:
                dates.append(date.fromisoformat(str(value)[:10]))
        return dates

    def read_completed_symbols(self) -> list[tuple[str, str]]:
        """有已完成默认口径日线的标的，按 (market, code) 升序。

        与 ``read_completed_trading_dates`` 同理，用递归 CTE 沿 (market, code)
        索引跳跃，避免对上千万行日线做全表 DISTINCT（本地实测约 1 秒 → 约 50ms）。
        """

        query = """
            WITH RECURSIVE symbols AS (
                (SELECT market, code FROM daily_bars
                 WHERE bar_status = 'completed' AND price_basis = ?
                 ORDER BY market, code LIMIT 1)
                UNION ALL
                SELECT next.market, next.code
                FROM symbols,
                     LATERAL (
                         SELECT bars.market, bars.code FROM daily_bars AS bars
                         WHERE bars.bar_status = 'completed' AND bars.price_basis = ?
                           AND (bars.market, bars.code) > (symbols.market, symbols.code)
                         ORDER BY bars.market, bars.code LIMIT 1
                     ) AS next
                WHERE symbols.market IS NOT NULL
            )
            SELECT market, code FROM symbols WHERE market IS NOT NULL
        """
        with self._store.read_session() as connection:
            rows = connection.execute(query, [DEFAULT_PRICE_BASIS, DEFAULT_PRICE_BASIS]).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows if row and row[0] is not None]

    def rebuild_trading_calendar_from_bars(self) -> int:
        """用行情自身的日期并集重建交易日历表，返回写入天数。

        这张表正常由 ``auto_sync`` 从上证综指日线写入，但它被卡在两个前提上：
        收盘后才执行（``AUTO_SYNC_AFTER_CLOSE``），且依赖上游 adapter 提供
        ``fetch_trading_calendar``。任何一环不满足就整段静默跳过 —— 表会一直是
        空的，而 :meth:`latest_market_trading_date` 会一直返回 ``None``，没有
        任何报错指向它。

        从 bar 反推是等价的：日线本来就只在交易日生成，全市场没有任何一天是
        "所有股票都停牌"的，所以日期并集就是实际交易日历。``source`` 标成
        ``derived_from_bars`` 而不是冒充 provider，审计时能看出这不是交易所口径。

        日期取自 :meth:`read_completed_trading_dates` 而不是 :meth:`read_trading_dates`：
        provisional 行和其它口径的行会造出研究视图里根本不存在的交易日，而自动同步
        正是拿这张表定"该补到哪一天"的目标日。

        只写入、不删除任何已有日历行：``save_market_trading_calendar`` 是 upsert，
        provider 写入的 ``eastmoney_sse_composite`` 来源也不会被派生行覆盖。
        """

        dates = self.read_completed_trading_dates()
        if not dates:
            return 0
        return self.save_market_trading_calendar(dates, source="derived_from_bars")

    def read_price_gap_candidates(self) -> pd.DataFrame:
        """找出"跌幅超出板块跌停幅度、但事件表无记录"的 bar。

        这是复权事件漏记的检测入口。判据是市场自身的硬约束：主板跌停就是
        -10.00%、创业板与科创板 -20%，所以跌幅超过该幅度（留 0.5% 缓冲）就不
        可能是市场波动，只能发生过股本变化。未知 ``board`` 一律按 -20.5%
        处理 —— 宁可漏检（那只是没修好）不可误判（那会往事件表写进错因子）。

        **只做"是除权"这一半判断，且不含停牌过滤。** 跌幅是否可信取决于
        前后两根 bar 是否紧邻交易日：跨越停牌的复牌跌幅不受涨跌幅约束，
        那类跳空必须排除，交给调用方按交易日历判定。

        ``ROW_NUMBER() <= 5`` 排掉的是**新股**：创业板与科创板新股上市前 5 个
        交易日不设涨跌幅限制，期间出现 -50% 很正常。688615 在 2024-10-09
        上市第 5 日从 350 跌到 175.11，若当成 10 转 10 的除权就会写进一条
        因子 1.25 的错事件，留下的跳空还有 -37%。用序号而不是日期判断，是因为
        新股期停牌极少，按 bar 序号更贴合"第几个交易日"的监管口径。
        """

        with self._store.read_session() as connection:
            return self._store._frame_from_query(
                connection.execute(
                    """
                    WITH bars AS (
                        SELECT market, code, board, trade_date, open, close,
                            LAG(trade_date) OVER (
                                PARTITION BY market, code ORDER BY trade_date
                            ) AS prev_date,
                            LAG(close) OVER (
                                PARTITION BY market, code ORDER BY trade_date
                            ) AS prev_close,
                            ROW_NUMBER() OVER (
                                PARTITION BY market, code ORDER BY trade_date
                            ) AS rn
                        FROM daily_bars
                        WHERE price_basis = 'raw' AND bar_status = 'completed'
                    )
                    SELECT b.market, b.code, b.board, b.trade_date, b.prev_date,
                           b.prev_close, b.open, b.close
                    FROM bars b
                    LEFT JOIN corporate_actions a
                        ON a.market = b.market AND a.code = b.code
                        AND a.ex_date = b.trade_date
                    WHERE b.rn > 5
                        AND b.prev_close > 0
                        AND b.open > 0
                        AND a.ex_date IS NULL
                        AND b.close / b.prev_close - 1
                            < CASE b.board WHEN 'main' THEN -0.105 ELSE -0.205 END
                    ORDER BY b.market, b.code, b.trade_date
                    """
                ).df()
            )

    def latest_market_trading_date(self, on_or_before: date) -> date | None:
        with self._store.read_session() as connection:
            row = connection.execute(
                "SELECT MAX(trade_date) FROM market_trading_calendar WHERE trade_date <= ?",
                [on_or_before],
            ).fetchone()
        if row is None or row[0] is None:
            return None
        value = row[0]
        return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])

    def read_many_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        warmup_bars: int = 0,
        include_provisional: bool = False,
    ) -> pd.DataFrame:
        if isinstance(warmup_bars, bool) or warmup_bars < 0:
            raise ValueError("行情预热 K 线数量必须是非负整数")
        if warmup_bars > 0 and start_date is None:
            raise ValueError("行情预热 K 线需要设置开始日期")
        # 统一口径：只取默认价格基准的 K 线，防止残留的其它口径数据混进全市场研究。
        conditions: list[str] = ["bars.price_basis = ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS]
        requested = None if instruments is None else list(instruments)
        symbols = requested or []
        if requested is not None and not symbols:
            return self._store._frame_from_query(pd.DataFrame())
        if symbols:
            symbol_frame = pd.DataFrame(
                [{"market": item.market, "code": item.code} for item in symbols]
            ).drop_duplicates()
        else:
            symbol_frame = pd.DataFrame(columns=["market", "code"])
        if start_date is not None:
            conditions.append("bars.trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("bars.trade_date <= ?")
            parameters.append(end_date)
        if not include_provisional:
            conditions.append("bars.bar_status = 'completed'")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        selected_columns = ", ".join(f"bars.{column}" for column in _BAR_COLUMNS)
        output_columns = ", ".join(_BAR_COLUMNS)
        qualified_output_columns = ", ".join(f"selected.{column}" for column in _BAR_COLUMNS)
        join_clause = ""
        use_lateral = False
        if symbols:
            use_lateral = len(symbol_frame) <= _BATCH_LATERAL_MAX_SYMBOLS
            if not use_lateral:
                join_clause = (
                    " INNER JOIN _requested_symbols AS requested"
                    " ON bars.market = requested.market AND bars.code = requested.code"
                )
        condition_text = " AND ".join(conditions)
        lateral_where = (
            f"bars.market = requested.market AND bars.code = requested.code AND {condition_text}"
        )
        with self._store.read_session() as connection:
            if symbols:
                connection.register("_requested_symbols", symbol_frame)
            try:
                if warmup_bars > 0:
                    assert start_date is not None
                    if use_lateral:
                        window_query = (
                            f"SELECT {qualified_output_columns} "
                            "FROM _requested_symbols AS requested CROSS JOIN LATERAL ("
                            f"SELECT {selected_columns} FROM daily_bars AS bars "
                            f"WHERE {lateral_where} ORDER BY bars.trade_date"
                            ") AS selected"
                        )
                    else:
                        window_query = (
                            f"SELECT {selected_columns} FROM daily_bars AS bars{join_clause}{where}"
                        )
                    prior_conditions = ["bars.price_basis = ?", "bars.trade_date < ?"]
                    if not include_provisional:
                        prior_conditions.append("bars.bar_status = 'completed'")
                    prior_where = " WHERE " + " AND ".join(prior_conditions)
                    if symbols:
                        prior_query = (
                            f"SELECT {qualified_output_columns} FROM _requested_symbols requested "
                            f"CROSS JOIN LATERAL (SELECT {selected_columns} FROM daily_bars bars"
                            f"{prior_where} AND bars.market = requested.market "
                            "AND bars.code = requested.code "
                            "ORDER BY bars.trade_date DESC LIMIT ?) AS selected"
                        )
                    else:
                        prior_query = (
                            f"SELECT {output_columns} FROM ("
                            f"SELECT {selected_columns}, ROW_NUMBER() OVER ("
                            "PARTITION BY bars.market, bars.code ORDER BY bars.trade_date DESC"
                            f") AS warmup_rank FROM daily_bars AS bars{prior_where}"
                            ") AS ranked WHERE warmup_rank <= ?"
                        )
                    query = (
                        f"SELECT {qualified_output_columns} FROM ("
                        f"{window_query} UNION ALL {prior_query}"
                        ") AS selected ORDER BY selected.market, selected.code, selected.trade_date"
                    )
                    parameters.extend((DEFAULT_PRICE_BASIS, start_date, warmup_bars))
                elif use_lateral:
                    query = (
                        f"SELECT {qualified_output_columns} "
                        "FROM _requested_symbols AS requested CROSS JOIN LATERAL ("
                        f"SELECT {selected_columns} FROM daily_bars AS bars "
                        f"WHERE {lateral_where} ORDER BY bars.trade_date"
                        ") AS selected "
                        "ORDER BY selected.market, selected.code, selected.trade_date"
                    )
                else:
                    query = (
                        f"SELECT {selected_columns} FROM daily_bars AS bars{join_clause}"
                        f"{where} ORDER BY bars.market, bars.code, bars.trade_date"
                    )
                if requested is None or len(symbol_frame) >= _BATCH_COPY_MIN_SYMBOLS:
                    result = _copy_daily_bars_frame(connection, query, parameters)
                else:
                    result = connection.execute(query, parameters).df()
            finally:
                if symbols:
                    connection.unregister("_requested_symbols")
            return self._store._frame_from_query(result)

    def count_many_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
    ) -> int:
        """Count completed bars for a bounded set of instruments."""

        requested = None if instruments is None else list(instruments)
        symbols = requested or []
        if requested is not None and not symbols:
            return 0
        if not symbols:
            raise ValueError("批量行情计数必须提供标的范围")
        # 与 read_many_bars 同口径：只数默认价格基准的行。少了这一条，存过 hfq 历史的
        # 标的会出现「计数 > 0、取出来是空帧」，上层「有数据才处理」的判断因此失真。
        conditions: list[str] = ["bars.price_basis = ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS]
        symbol_frame = pd.DataFrame(
            [{"market": item.market, "code": item.code} for item in symbols]
        ).drop_duplicates()
        if start_date is not None:
            conditions.append("bars.trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("bars.trade_date <= ?")
            parameters.append(end_date)
        if not include_provisional:
            conditions.append("bars.bar_status = 'completed'")
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        query = (
            "SELECT COUNT(*) FROM daily_bars AS bars"
            " INNER JOIN _requested_symbols AS requested"
            " ON bars.market = requested.market AND bars.code = requested.code" + where
        )
        with self._store.read_session() as connection:
            connection.register("_requested_symbols", symbol_frame)
            try:
                row = connection.execute(query, parameters).fetchone()
            finally:
                connection.unregister("_requested_symbols")
        return int(row[0]) if row and row[0] is not None else 0

    def read_many_bar_presence(
        self,
        instruments: Iterable[InstrumentRef | StockRef] | None = None,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        include_provisional: bool = False,
    ) -> tuple[list[date], list[tuple[str, str]]]:
        """窗口内至少有一根日线的交易日与标的列表（不读价量列）。

        因子检验与波段研究的第一遍扫描只需要日历轴和有行情的标的集合，不关心
        开高低收。按批读回完整日线再收集日期，全市场三年要搬三百多万行；这里用
        一次 GROUPING SETS 聚合只回日期和标的，口径与 ``read_many_bars`` 一致。

        Args:
            instruments: 限定标的范围；``None`` 表示全市场。
            start_date: 窗口起始日（含）。
            end_date: 窗口结束日（含）。
            include_provisional: 是否把未收盘的临时 bar 也算进来。

        Returns:
            ``(dates, symbols)``：升序排列的交易日列表，以及按
            ``(market, code)`` 排序的有行情标的列表。
        """

        requested = None if instruments is None else list(instruments)
        symbols = requested or []
        if requested is not None and not symbols:
            return [], []
        conditions: list[str] = ["bars.price_basis = ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS]
        if start_date is not None:
            conditions.append("bars.trade_date >= ?")
            parameters.append(start_date)
        if end_date is not None:
            conditions.append("bars.trade_date <= ?")
            parameters.append(end_date)
        if not include_provisional:
            conditions.append("bars.bar_status = 'completed'")
        join_clause = ""
        if symbols:
            symbol_frame = pd.DataFrame(
                [{"market": item.market, "code": item.code} for item in symbols]
            ).drop_duplicates()
            join_clause = (
                " INNER JOIN _requested_symbols AS requested"
                " ON bars.market = requested.market AND bars.code = requested.code"
            )
        query = (
            "SELECT bars.trade_date, bars.market, bars.code FROM daily_bars AS bars"
            f"{join_clause} WHERE {' AND '.join(conditions)} "
            "GROUP BY GROUPING SETS ((bars.trade_date), (bars.market, bars.code))"
        )
        with self._store.read_session() as connection:
            if symbols:
                connection.register("_requested_symbols", symbol_frame)
            try:
                rows = connection.execute(query, parameters).fetchall()
            finally:
                if symbols:
                    connection.unregister("_requested_symbols")
        dates: set[date] = set()
        present: set[tuple[str, str]] = set()
        for trade_date, market, code in rows:
            if trade_date is not None:
                if isinstance(trade_date, datetime):
                    dates.add(trade_date.date())
                elif isinstance(trade_date, date):
                    dates.add(trade_date)
                else:
                    dates.add(date.fromisoformat(str(trade_date)[:10]))
            elif market is not None and code is not None:
                present.add((str(market), str(code)))
        return sorted(dates), sorted(present)

    def count_bars_before(
        self,
        instruments: Iterable[InstrumentRef | StockRef],
        *,
        before_date: date,
        include_provisional: bool = False,
    ) -> dict[tuple[str, str], int]:
        """Count each instrument's bars strictly before ``before_date``.

        预计算按自然年分块落缓存，块里的 ``bar_offset`` 必须是"该年第一根在**全历史**
        中的位置"（读取端按它拼接，见 ``IndicatorCache._decode_chunks``）。窗口第一年的
        那个位置，就是窗口之前已经存在的根数，所以只能按标的分别计数。
        """

        requested = list(instruments)
        if not requested:
            return {}
        symbol_frame = pd.DataFrame(
            [{"market": item.market, "code": item.code} for item in requested]
        ).drop_duplicates()
        conditions: list[str] = ["bars.price_basis = ?", "bars.trade_date < ?"]
        parameters: list[object] = [DEFAULT_PRICE_BASIS, before_date]
        if not include_provisional:
            conditions.append("bars.bar_status = 'completed'")
        query = (
            "SELECT bars.market, bars.code, COUNT(*) FROM daily_bars AS bars"
            " INNER JOIN _requested_symbols AS requested"
            " ON bars.market = requested.market AND bars.code = requested.code"
            f" WHERE {' AND '.join(conditions)} GROUP BY bars.market, bars.code"
        )
        with self._store.read_session() as connection:
            connection.register("_requested_symbols", symbol_frame)
            try:
                rows = connection.execute(query, parameters).fetchall()
            finally:
                connection.unregister("_requested_symbols")
        return {
            (str(market).strip().upper(), str(code).strip()): int(count)
            for market, code, count in rows
        }

    def read_latest_bars(
        self,
        instruments: Iterable[InstrumentRef | StockRef],
        *,
        count: int = 2,
        include_provisional: bool = False,
        price_basis: str | None = DEFAULT_PRICE_BASIS,
    ) -> pd.DataFrame:
        """Read a bounded latest-bar snapshot for many instruments in one query.

        ``price_basis`` 与 :meth:`read_bars` 同义：缺省只回统一口径，``None`` 才看全部
        口径。增量同步把这份快照按 ``trade_date`` 建索引比对"有没有新数据"，跨口径
        返回会让同一天两行互相覆盖，比较结果取决于未定义的同键顺序，40 根快照的
        有效回看窗口也被砍半。
        """

        if isinstance(count, bool) or count < 1:
            raise ValueError("最新行情条数必须大于 0")
        requested = list(instruments)
        if not requested:
            return self._store._frame_from_query(pd.DataFrame())
        symbol_frame = pd.DataFrame(
            [{"market": item.market, "code": item.code} for item in requested]
        ).drop_duplicates()
        conditions: list[str] = []
        if not include_provisional:
            conditions.append("bars.bar_status = 'completed'")
        if price_basis is not None:
            conditions.append("bars.price_basis = ?")
        filters = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"""
            WITH ranked AS (
                SELECT
                    bars.market,
                    bars.code,
                    bars.instrument_type,
                    bars.board,
                    bars.trade_date,
                    bars.open,
                    bars.high,
                    bars.low,
                    bars.close,
                    bars.volume,
                    bars.amount,
                    bars.source,
                    bars.provider,
                    bars.price_basis,
                    bars.bar_status,
                    bars.imported_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY bars.market, bars.code
                        ORDER BY bars.trade_date DESC
                    ) AS row_number
                FROM daily_bars AS bars
                INNER JOIN _requested_symbols AS requested
                    ON bars.market = requested.market AND bars.code = requested.code
                {filters}
            )
            SELECT market, code, instrument_type, board, trade_date, open, high, low, close,
                   volume, amount, source, provider, price_basis, bar_status, imported_at
            FROM ranked
            WHERE row_number <= ?
            ORDER BY market, code, trade_date
        """
        parameters: list[object] = [price_basis] if price_basis is not None else []
        parameters.append(count)
        with self._store.read_session() as connection:
            connection.register("_requested_symbols", symbol_frame)
            try:
                result = connection.execute(query, parameters).df()
            finally:
                connection.unregister("_requested_symbols")
        return self._store._frame_from_query(result)

    def latest_completed_closes(
        self, symbols: Iterable[tuple[str, str]] | None = None
    ) -> dict[tuple[str, str], tuple[float, str]]:
        """Read the latest completed raw close for the requested symbols or the whole store."""
        if symbols is None:
            query = """
                SELECT DISTINCT ON (market, code) market, code, close, trade_date
                FROM daily_bars
                WHERE price_basis = ? AND bar_status = 'completed'
                ORDER BY market, code, trade_date DESC
            """
            parameters: list[object] = [DEFAULT_PRICE_BASIS]
        else:
            keys = list(dict.fromkeys(symbols))
            if not keys:
                return {}
            markets, codes = zip(*keys, strict=True)
            query = """
                SELECT requested.market, requested.code, latest.close, latest.trade_date
                FROM unnest(?::text[], ?::text[]) AS requested(market, code)
                CROSS JOIN LATERAL (
                    SELECT close, trade_date FROM daily_bars
                    WHERE market = requested.market AND code = requested.code
                      AND price_basis = ? AND bar_status = 'completed'
                    ORDER BY trade_date DESC LIMIT 1
                ) AS latest
                ORDER BY requested.market, requested.code
            """
            parameters = [list(markets), list(codes), DEFAULT_PRICE_BASIS]
        with self._store.read_session() as connection:
            rows = connection.execute(query, parameters).fetchall()
        result: dict[tuple[str, str], tuple[float, str]] = {}
        for market, code, close, last_date in rows:
            if close is None or last_date is None:
                continue
            result[(str(market), str(code))] = (float(close), str(last_date))
        return result

    def last_completed_dates(self) -> dict[tuple[str, str], date]:
        """每只标的最后一根**已收盘**日线属于哪一个交易日，一次聚合覆盖全市场。

        同步计划靠它决定「这只今天已经有了，不必再发一次请求」。口径必须比
        ``instruments.last_date`` 更严：那里连盘中的临时行（``provisional``）也算数，
        而临时行正是收盘后要重新下一次去替换的东西；也只看 ``raw``，因为在线同步写的
        就是这一种价格基准，别的基准留在库里不代表今天已经下完。
        """

        with self._store.read_session() as connection:
            rows = connection.execute(
                """
                SELECT market, code, max(trade_date) AS last_date
                FROM daily_bars
                WHERE price_basis = ? AND bar_status = 'completed'
                GROUP BY market, code
                """,
                [DEFAULT_PRICE_BASIS],
            ).fetchall()
        result: dict[tuple[str, str], date] = {}
        for market, code, last_date in rows:
            if last_date is None:
                continue
            value = last_date.date() if isinstance(last_date, datetime) else last_date
            if isinstance(value, date):
                result[(str(market), str(code))] = value
        return result

    def list_instruments(
        self,
        *,
        market: str | None = None,
        keyword: str = "",
        include_missing: bool = False,
        instrument_types: Iterable[InstrumentType] | None = None,
        boards: Iterable[InstrumentBoard] | None = None,
    ) -> list[InstrumentRef]:
        conditions: list[str] = []
        parameters: list[object] = []
        if market and market != "all":
            conditions.append("instruments.market = ?")
            parameters.append(market)
        normalized_keyword = keyword.strip().upper()
        if normalized_keyword:
            conditions.append(
                "(instruments.code LIKE ? OR instruments.market LIKE ? "
                "OR instruments.instrument_type LIKE ?)"
            )
            like = f"%{normalized_keyword}%"
            parameters.extend([like, like, like])
        if not include_missing:
            conditions.append("instruments.source_state != 'missing'")
        _append_filter(conditions, parameters, "instruments.instrument_type", instrument_types)
        _append_filter(conditions, parameters, "instruments.board", boards)
        # 与 read_bars / read_many_bars 同口径：只认默认价格基准且已收盘的行。少了这两
        # 条，残留的其它口径或盘中 provisional 行会让列表里的 last_close 和真正取出来
        # 的行情对不上。
        query = (
            "SELECT instruments.market, instruments.code, instruments.name, "
            "instruments.instrument_type, instruments.board, instruments.source_path, "
            "instruments.last_provider, instruments.bar_count, instruments.first_date, "
            "instruments.last_date, latest.close "
            "FROM instruments LEFT JOIN LATERAL ("
            "SELECT close FROM daily_bars WHERE market = instruments.market "
            "AND code = instruments.code AND price_basis = ? AND bar_status = 'completed' "
            "ORDER BY trade_date DESC LIMIT 1) AS latest ON TRUE"
            + (f" WHERE {' AND '.join(conditions)}" if conditions else "")
            + " ORDER BY instruments.market, instruments.code"
        )
        with self._store.locked_read_session() as connection:
            rows = connection.execute(query, [DEFAULT_PRICE_BASIS, *parameters]).fetchall()
        return [
            InstrumentRef(
                market=cast(MarketCode, market_value),
                code=cast(str, code),
                name=cast(str | None, name),
                instrument_type=cast(InstrumentType, instrument_type),
                board=cast(InstrumentBoard, board),
                source_path=Path(source_path) if source_path else None,
                provider=cast(str | None, provider),
                bar_count=int(bar_count) if bar_count is not None else None,
                first_date=first_date,
                last_date=last_date,
                last_close=float(last_close) if last_close is not None else None,
            )
            for (
                market_value,
                code,
                name,
                instrument_type,
                board,
                source_path,
                provider,
                bar_count,
                first_date,
                last_date,
                last_close,
            ) in rows
        ]
