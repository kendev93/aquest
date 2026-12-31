"""Storage for daily historical market capitalisation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime

from .market_caps import MarketCapDailyRecord
from .store_base import _now, _StoreBase


def _coerce_date(value: object) -> date | None:
    """把数据库返回的日期值归一为 date。"""

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _to_yi(value: object) -> float | None:
    """把市值从元换算成亿元，过滤非正或无效数值。"""

    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number / 1e8


class MarketCapsStore:
    def __init__(self, store: _StoreBase) -> None:
        self._store = store

    def upsert_market_cap_daily(self, records: Sequence[MarketCapDailyRecord]) -> int:
        """按 ``(market, code, trade_date)`` 覆盖写入市值记录。"""

        self._store._require_writer()
        deduped: dict[tuple[str, str, date], MarketCapDailyRecord] = {}
        for record in records:
            market = record.market.strip().upper()
            code = record.code.strip()
            if market not in {"SH", "SZ"} or not code or not isinstance(record.trade_date, date):
                continue
            values = (
                record.close_price,
                record.total_market_cap,
                record.float_market_cap,
                record.total_shares,
                record.float_shares,
            )
            if any(not math.isfinite(value) or value <= 0 for value in values):
                continue
            deduped[(market, code, record.trade_date)] = MarketCapDailyRecord(
                market=market,
                code=code,
                trade_date=record.trade_date,
                close_price=float(record.close_price),
                total_market_cap=float(record.total_market_cap),
                float_market_cap=float(record.float_market_cap),
                total_shares=float(record.total_shares),
                float_shares=float(record.float_shares),
                source=record.source.strip() or "eastmoney",
            )
        if not deduped:
            return 0
        now = _now()
        rows = [
            (
                item.market,
                item.code,
                item.trade_date,
                item.close_price,
                item.total_market_cap,
                item.float_market_cap,
                item.total_shares,
                item.float_shares,
                item.source,
                now,
            )
            for item in deduped.values()
        ]
        with self._store.locked_write_transaction() as connection:
            connection.executemany(
                """
                INSERT INTO market_cap_daily (
                    market, code, trade_date, close_price, total_market_cap,
                    float_market_cap, total_shares, float_shares, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (market, code, trade_date) DO UPDATE SET
                    close_price = excluded.close_price,
                    total_market_cap = excluded.total_market_cap,
                    float_market_cap = excluded.float_market_cap,
                    total_shares = excluded.total_shares,
                    float_shares = excluded.float_shares,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def read_latest_market_caps(
        self,
        symbols: Sequence[tuple[str, str]] | None = None,
    ) -> tuple[date | None, dict[str, float]]:
        """读取每只标的最新一天的流通市值（亿元）；返回整体最新日期与映射。"""

        if symbols is not None:
            caps: dict[str, float] = {}
            latest: date | None = None
            seen: set[tuple[str, str]] = set()
            with self._store.read_session() as connection:
                for raw_market, raw_code in symbols:
                    market = str(raw_market).strip().upper()
                    code = str(raw_code).strip()
                    key = (market, code)
                    if market not in {"SH", "SZ"} or not code or key in seen:
                        continue
                    seen.add(key)
                    row = connection.execute(
                        "SELECT trade_date, float_market_cap FROM market_cap_daily"
                        " WHERE market = ? AND code = ? ORDER BY trade_date DESC LIMIT 1",
                        [market, code],
                    ).fetchone()
                    if row is None:
                        continue
                    day = _coerce_date(row[0])
                    value = _to_yi(row[1])
                    if day is None or value is None:
                        continue
                    caps[f"{market}{code}"] = value
                    if latest is None or day > latest:
                        latest = day
            return latest, caps

        with self._store.read_session() as connection:
            row = connection.execute("SELECT MAX(trade_date) FROM market_cap_daily").fetchone()
            as_of = _coerce_date(row[0]) if row is not None else None
            if as_of is None:
                return None, {}
            rows = connection.execute(
                "SELECT market, code, float_market_cap FROM market_cap_daily WHERE trade_date = ?",
                [as_of],
            ).fetchall()
        caps = {}
        for market, code, value in rows:
            cap = _to_yi(value)
            if cap is not None:
                caps[f"{str(market).upper()}{str(code)}"] = cap
        return as_of, caps

    def read_market_caps_on(
        self,
        trade_date: date,
        symbols: Sequence[tuple[str, str]] | None = None,
    ) -> dict[str, float]:
        """读取指定交易日的流通市值（亿元）。"""

        if symbols is not None:
            caps: dict[str, float] = {}
            seen: set[tuple[str, str]] = set()
            with self._store.read_session() as connection:
                for raw_market, raw_code in symbols:
                    market = str(raw_market).strip().upper()
                    code = str(raw_code).strip()
                    key = (market, code)
                    if market not in {"SH", "SZ"} or not code or key in seen:
                        continue
                    seen.add(key)
                    row = connection.execute(
                        "SELECT float_market_cap FROM market_cap_daily"
                        " WHERE market = ? AND code = ? AND trade_date = ?",
                        [market, code, trade_date],
                    ).fetchone()
                    if row is None:
                        continue
                    value = _to_yi(row[0])
                    if value is not None:
                        caps[f"{market}{code}"] = value
            return caps
        with self._store.read_session() as connection:
            rows = connection.execute(
                "SELECT market, code, float_market_cap FROM market_cap_daily WHERE trade_date = ?",
                [trade_date],
            ).fetchall()
        caps = {}
        for market, code, value in rows:
            cap = _to_yi(value)
            if cap is not None:
                caps[f"{str(market).upper()}{str(code)}"] = cap
        return caps

    def read_market_cap_dates(self) -> set[date]:
        """返回已有市值数据的交易日集合，供回补跳过已完成日期。"""

        with self._store.read_session() as connection:
            rows = connection.execute("SELECT DISTINCT trade_date FROM market_cap_daily").fetchall()
        dates: set[date] = set()
        for row in rows:
            day = _coerce_date(row[0]) if row else None
            if day is not None:
                dates.add(day)
        return dates

    def latest_market_cap_date(self) -> date | None:
        """返回库里最新一条市值记录的交易日。"""

        with self._store.read_session() as connection:
            row = connection.execute("SELECT MAX(trade_date) FROM market_cap_daily").fetchone()
        return _coerce_date(row[0]) if row is not None else None

    def market_cap_coverage(self) -> tuple[date | None, date | None]:
        """返回市值表的起止交易日。"""

        with self._store.read_session() as connection:
            row = connection.execute(
                "SELECT MIN(trade_date), MAX(trade_date) FROM market_cap_daily"
            ).fetchone()
        if row is None:
            return None, None
        return _coerce_date(row[0]), _coerce_date(row[1])
