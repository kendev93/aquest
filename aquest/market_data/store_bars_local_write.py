"""Local daily-bar replacement, upsert and deletion operations."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import cast

import pandas as pd

from .classification import classify_board
from .models import InstrumentBoard, InstrumentType
from .postgres_state import PostgresStateSession
from .store_bars_common import _BarsStoreBase
from .store_base import (
    _BAR_COLUMNS,
    _BAR_INDICATOR_COLUMNS,
    _FRAME_COLUMNS,
    DEFAULT_PRICE_BASIS,
    _append_filter,
    _now,
)

_LOCAL_UPSERT_REPLACED_SQL = """
    SELECT COUNT(*)
    FROM _incoming_local_upsert AS incoming
    INNER JOIN daily_bars AS existing
      ON existing.market = incoming.market
     AND existing.code = incoming.code
     AND existing.trade_date = incoming.trade_date
     AND existing.price_basis = incoming.price_basis
    """

_LOCAL_UPSERT_CHANGED_KEYS_SQL = """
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

_LOCAL_UPSERT_DELETE_SQL = """
    DELETE FROM daily_bars AS existing
    USING _incoming_local_upsert AS incoming
    WHERE existing.market = incoming.market
      AND existing.code = incoming.code
      AND existing.trade_date = incoming.trade_date
      AND existing.price_basis = incoming.price_basis
    """

_LOCAL_UPSERT_INSERT_SQL = f"""
    INSERT INTO daily_bars ({", ".join(_BAR_COLUMNS)})
    SELECT {", ".join(f"incoming.{column}" for column in _BAR_COLUMNS)}
    FROM _incoming_local_upsert AS incoming
    """


def _local_upsert_changed_keys(connection: PostgresStateSession) -> set[tuple[str, str]]:
    """找出发生会影响指标值改动的 (市场, 代码) 集合。"""

    # 哪些标的发生了一次"会影响指标值"的改动。逐列比对的口径与在线写入侧
    # 一致，``imported_at`` / ``source`` / ``provider`` 不参与（见
    # ``_BAR_INDICATOR_COLUMNS``）。
    rows = connection.execute(_LOCAL_UPSERT_CHANGED_KEYS_SQL).fetchall()
    return {(str(market).strip().upper(), str(code).strip()) for market, code in rows}


class _BarsLocalWriteMixin(_BarsStoreBase):
    """Local daily-bar writes that outrank online rows."""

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
                unchanged = self._local_rows_unchanged(
                    connection, incoming, market=market, code=code, price_basis=resolved_basis
                )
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

    @staticmethod
    def _local_rows_unchanged(
        connection: PostgresStateSession,
        incoming: pd.DataFrame,
        *,
        market: str,
        code: str,
        price_basis: str,
    ) -> bool:
        """判断替换后的本地行集合与现有行是否逐列一致（不计 updated_at）。"""

        compare_columns = ", ".join(_BAR_INDICATOR_COLUMNS)
        if incoming.empty:
            # 空帧等于"删光这个标的在这个口径下的行"：只有本来就没有行才算没变。
            stored = connection.execute(
                "SELECT COUNT(*) FROM daily_bars WHERE market = ? AND code = ? AND price_basis = ?",
                [market, code, price_basis],
            ).fetchone()
            return int(stored[0] if stored else 0) == 0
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
            [market, code, price_basis, market, code, price_basis],
        ).fetchone()
        return bool(unchanged_row and unchanged_row[0])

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
        incoming = self._prepare_local_upsert_frame(frame, price_basis)
        if incoming is None:
            return (0, 0)
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_incoming_local_upsert", incoming)
                replaced_row = connection.execute(_LOCAL_UPSERT_REPLACED_SQL).fetchone()
                changed_keys = _local_upsert_changed_keys(connection)
                connection.execute(_LOCAL_UPSERT_DELETE_SQL)
                connection.execute(_LOCAL_UPSERT_INSERT_SQL)
                self._refresh_upserted_instruments(connection, incoming, changed_keys)
                connection.unregister("_incoming_local_upsert")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return (len(incoming), int(replaced_row[0] if replaced_row else 0))

    def _prepare_local_upsert_frame(
        self,
        frame: pd.DataFrame,
        price_basis: str | None,
    ) -> pd.DataFrame | None:
        """校验并规范化本地行情帧，按唯一键去重后返回待写入帧。"""

        if frame.empty:
            return None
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
            return None
        incoming = pd.concat(normalized_parts, ignore_index=True)
        incoming = incoming.drop_duplicates(
            subset=["market", "code", "trade_date", "price_basis"], keep="last"
        )
        return incoming.sort_values(["market", "code", "trade_date"], kind="stable").reset_index(
            drop=True
        )

    def _refresh_upserted_instruments(
        self,
        connection: PostgresStateSession,
        incoming: pd.DataFrame,
        changed_keys: set[tuple[str, str]],
    ) -> None:
        """逐标的刷新覆盖区间，只有指标列真的变化时才 bump updated_at。"""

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
                force_updated_at=(str(market).strip().upper(), str(code).strip()) in changed_keys,
            )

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
