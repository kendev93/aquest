"""Read operations for instruments and daily bars."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import cast

import pandas as pd

from .models import InstrumentBoard, InstrumentRef, InstrumentType, MarketCode, StockRef
from .store_bars_common import (
    _BATCH_COPY_MIN_SYMBOLS,
    _BATCH_LATERAL_MAX_SYMBOLS,
    _BarsStoreBase,
    _copy_daily_bars_frame,
)
from .store_base import (
    _BAR_COLUMNS,
    DEFAULT_PRICE_BASIS,
    _append_filter,
)


@dataclass(frozen=True)
class _BarsQueryParts:
    """组合全市场行情查询时复用的 SQL 片段。"""

    selected_columns: str
    output_columns: str
    qualified_output_columns: str
    join_clause: str
    where: str
    lateral_where: str
    use_lateral: bool


def _warmup_bars_query(
    parts: _BarsQueryParts,
    *,
    symbols: bool,
    include_provisional: bool,
) -> str:
    """构造带预热段的窗口查询（窗口行 + 起点之前最近 N 根）。"""

    if parts.use_lateral:
        window_query = (
            f"SELECT {parts.qualified_output_columns} "
            "FROM _requested_symbols AS requested CROSS JOIN LATERAL ("
            f"SELECT {parts.selected_columns} FROM daily_bars AS bars "
            f"WHERE {parts.lateral_where} ORDER BY bars.trade_date"
            ") AS selected"
        )
    else:
        window_query = (
            f"SELECT {parts.selected_columns} FROM daily_bars AS bars"
            f"{parts.join_clause}{parts.where}"
        )
    prior_conditions = ["bars.price_basis = ?", "bars.trade_date < ?"]
    if not include_provisional:
        prior_conditions.append("bars.bar_status = 'completed'")
    prior_where = " WHERE " + " AND ".join(prior_conditions)
    if symbols:
        prior_query = (
            f"SELECT {parts.qualified_output_columns} FROM _requested_symbols requested "
            f"CROSS JOIN LATERAL (SELECT {parts.selected_columns} FROM daily_bars bars"
            f"{prior_where} AND bars.market = requested.market "
            "AND bars.code = requested.code "
            "ORDER BY bars.trade_date DESC LIMIT ?) AS selected"
        )
    else:
        prior_query = (
            f"SELECT {parts.output_columns} FROM ("
            f"SELECT {parts.selected_columns}, ROW_NUMBER() OVER ("
            "PARTITION BY bars.market, bars.code ORDER BY bars.trade_date DESC"
            f") AS warmup_rank FROM daily_bars AS bars{prior_where}"
            ") AS ranked WHERE warmup_rank <= ?"
        )
    return (
        f"SELECT {parts.qualified_output_columns} FROM ("
        f"{window_query} UNION ALL {prior_query}"
        ") AS selected ORDER BY selected.market, selected.code, selected.trade_date"
    )


def _plain_bars_query(parts: _BarsQueryParts) -> str:
    """构造不带预热的窗口查询。"""

    if parts.use_lateral:
        return (
            f"SELECT {parts.qualified_output_columns} "
            "FROM _requested_symbols AS requested CROSS JOIN LATERAL ("
            f"SELECT {parts.selected_columns} FROM daily_bars AS bars "
            f"WHERE {parts.lateral_where} ORDER BY bars.trade_date"
            ") AS selected "
            "ORDER BY selected.market, selected.code, selected.trade_date"
        )
    return (
        f"SELECT {parts.selected_columns} FROM daily_bars AS bars{parts.join_clause}"
        f"{parts.where} ORDER BY bars.market, bars.code, bars.trade_date"
    )


class _BarsReadMixin(_BarsStoreBase):
    """Instrument metadata and daily-bar read operations."""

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
        use_lateral = bool(symbols) and len(symbol_frame) <= _BATCH_LATERAL_MAX_SYMBOLS
        join_clause = (
            " INNER JOIN _requested_symbols AS requested"
            " ON bars.market = requested.market AND bars.code = requested.code"
            if symbols and not use_lateral
            else ""
        )
        condition_text = " AND ".join(conditions)
        parts = _BarsQueryParts(
            selected_columns=", ".join(f"bars.{column}" for column in _BAR_COLUMNS),
            output_columns=", ".join(_BAR_COLUMNS),
            qualified_output_columns=", ".join(f"selected.{column}" for column in _BAR_COLUMNS),
            join_clause=join_clause,
            where=where,
            lateral_where=(
                f"bars.market = requested.market AND bars.code = requested.code "
                f"AND {condition_text}"
            ),
            use_lateral=use_lateral,
        )
        with self._store.read_session() as connection:
            if symbols:
                connection.register("_requested_symbols", symbol_frame)
            try:
                if warmup_bars > 0:
                    assert start_date is not None
                    query = _warmup_bars_query(
                        parts, symbols=bool(symbols), include_provisional=include_provisional
                    )
                    parameters.extend((DEFAULT_PRICE_BASIS, start_date, warmup_bars))
                else:
                    query = _plain_bars_query(parts)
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
        rows, _ = self._query_instruments(
            market=market,
            keyword=keyword,
            include_missing=include_missing,
            instrument_types=instrument_types,
            boards=boards,
        )
        return rows

    def page_instruments(
        self, *, market: str, keyword: str, offset: int, limit: int
    ) -> tuple[list[InstrumentRef], int]:
        return self._query_instruments(market=market, keyword=keyword, offset=offset, limit=limit)

    def find_instrument(self, market: str, code: str) -> InstrumentRef | None:
        rows, _ = self._query_instruments(market=market, code=code, positive_coverage=True)
        return rows[0] if rows else None

    def find_instruments(self, keys: list[tuple[MarketCode, str]]) -> list[InstrumentRef]:
        if not keys:
            return []
        rows, _ = self._query_instruments(market=None, keys=keys, positive_coverage=True)
        return rows

    def _query_instruments(
        self,
        *,
        market: str | None,
        keyword: str = "",
        include_missing: bool = False,
        instrument_types: Iterable[InstrumentType] | None = None,
        boards: Iterable[InstrumentBoard] | None = None,
        code: str | None = None,
        keys: list[tuple[MarketCode, str]] | None = None,
        positive_coverage: bool = False,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[list[InstrumentRef], int]:
        conditions: list[str] = []
        parameters: list[object] = []
        if market and market != "all":
            conditions.append("instruments.market = ?")
            parameters.append(market)
        if code is not None:
            conditions.append("instruments.code = ?")
            parameters.append(code)
        if keys is not None:
            markets, codes = zip(*keys, strict=True)
            conditions.append(
                "(instruments.market, instruments.code) IN "
                "(SELECT * FROM unnest(?::text[], ?::text[]))"
            )
            parameters.extend([list(markets), list(codes)])
        if positive_coverage or limit is not None:
            conditions.append("instruments.bar_count > 0")
        normalized_keyword = keyword.strip().upper()
        if normalized_keyword and limit is not None:
            search_columns = (
                "instruments.code",
                "instruments.market",
                "instruments.instrument_type",
                "COALESCE(instruments.name, '')",
            )
            conditions.append(
                "("
                + " OR ".join(f"strpos(lower({column}), lower(?)) > 0" for column in search_columns)
                + ")"
            )
            parameters.extend([keyword.strip()] * len(search_columns))
        elif normalized_keyword:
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
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        order = " ORDER BY instruments.market, instruments.code"
        source = "instruments"
        page_parameters: list[object] = []
        if limit is not None:
            source = f"(SELECT * FROM instruments{where}{order} LIMIT ? OFFSET ?) AS instruments"
            page_parameters = [*parameters, limit, offset]
        query = (
            "SELECT instruments.market, instruments.code, instruments.name, "
            "instruments.instrument_type, instruments.board, instruments.source_path, "
            "instruments.last_provider, instruments.bar_count, instruments.first_date, "
            "instruments.last_date, latest.close "
            f"FROM {source} LEFT JOIN LATERAL ("
            "SELECT close FROM daily_bars WHERE market = instruments.market "
            "AND code = instruments.code AND price_basis = ? AND bar_status = 'completed' "
            "ORDER BY trade_date DESC LIMIT 1) AS latest ON TRUE"
            + (where if limit is None else "")
            + order
        )
        with self._store.locked_read_session() as connection:
            if limit is None:
                rows = connection.execute(query, [DEFAULT_PRICE_BASIS, *parameters]).fetchall()
                total = len(rows)
            else:
                count = connection.execute(f"SELECT COUNT(*) FROM instruments{where}", parameters)
                row = count.fetchone()
                total = int(row[0]) if row else 0
                rows = connection.execute(query, [*page_parameters, DEFAULT_PRICE_BASIS]).fetchall()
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
        ], total
