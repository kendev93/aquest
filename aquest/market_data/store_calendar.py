"""Storage for calendar."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime

import pandas as pd

from .store_base import DEFAULT_PRICE_BASIS, _now, _StoreBase


class TradingCalendarStore:
    def __init__(self, store: _StoreBase) -> None:
        self._store = store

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
