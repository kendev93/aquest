"""Write operations for instruments and daily bars."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import cast

import pandas as pd

from .classification import classify_board
from .models import InstrumentBoard, InstrumentRef, InstrumentType
from .postgres_state import PostgresStateSession
from .staging import StageMergeReport
from .store_bars_common import _BarsStoreBase
from .store_base import (
    _BAR_COLUMNS,
    _BAR_INDICATOR_COLUMNS,
    _FRAME_COLUMNS,
    DEFAULT_PRICE_BASIS,
    _append_filter,
    _clean_name,
    _now,
)


class _BarsWriteMixin(_BarsStoreBase):
    """Instrument metadata and daily-bar write operations."""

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
