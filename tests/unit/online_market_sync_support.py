from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from aquest.adapters.market_sync import MarketSyncConfig
from aquest.adapters.online_market_sync import (
    OnlineMarketSync,
)
from aquest.market_data.store import MarketDataStore

_NOW = datetime(2026, 9, 12, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _hist_frame(close: float = 10.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "日期": pd.to_datetime(["2026-09-08", "2026-09-09", "2026-09-10"]),
            "开盘": [close, close + 0.1, close + 0.2],
            "收盘": [close + 0.1, close + 0.2, close + 0.4],
            "最高": [close + 0.2, close + 0.3, close + 0.5],
            "最低": [close - 0.2, close - 0.1, close],
            "成交量": [1000.0, 1100.0, 1200.0],
            "成交额": [10000.0, 11000.0, 12000.0],
        }
    )


def _hist_frame_for_dates(days: list[str]) -> pd.DataFrame:
    close = [10.0 + index * 0.1 for index in range(len(days))]
    return pd.DataFrame(
        {
            "日期": pd.to_datetime(days),
            "开盘": close,
            "收盘": [value + 0.1 for value in close],
            "最高": [value + 0.2 for value in close],
            "最低": [value - 0.2 for value in close],
            "成交量": [1000.0 + index * 100 for index in range(len(days))],
            "成交额": [10000.0 + index * 1000 for index in range(len(days))],
        }
    )


class FakeOnline:
    def __init__(self) -> None:
        self.history_requests: list[dict[str, object]] = []
        self.history_failures = 0

    def fetch_instruments(self, *, timeout: float) -> pd.DataFrame:
        del timeout
        return pd.DataFrame(
            [
                {"代码": "600000", "名称": "浦发银行"},
                {"代码": "000001", "名称": "平安银行"},
                {"代码": "688001", "名称": "科创样本"},
                {"代码": "830001", "名称": "北交样本"},
                {"代码": "900001", "名称": "沪市 B 股"},
                {"代码": "200001", "名称": "深市 B 股"},
                {"代码": "bad", "名称": "无效代码"},
            ]
        )

    def fetch_daily_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        self.history_requests.append(
            {
                "symbol": symbol,
                "start_date": start_date,
                "end_date": end_date,
                "timeout": timeout,
            }
        )
        if self.history_failures:
            self.history_failures -= 1
            raise RuntimeError("upstream temporarily unavailable")
        return _hist_frame()


class FallbackOnline(FakeOnline):
    def fetch_daily_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        del symbol, start_date, end_date, timeout
        raise RuntimeError("eastmoney unavailable")

    def fetch_tencent_daily_history(
        self,
        market: str,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        self.history_requests.append(
            {
                "market": market,
                "code": code,
                "start_date": start_date,
                "end_date": end_date,
                "timeout": timeout,
            }
        )
        frame = _hist_frame().rename(
            columns={
                "日期": "date",
                "开盘": "open",
                "收盘": "close",
                "最高": "high",
                "最低": "low",
                "成交量": "volume",
                "成交额": "amount",
            }
        )
        return frame


class RecordingOnline(FakeOnline):
    """FakeOnline that also records how often the East Money catalog was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.catalog_requests: list[str] = []

    def fetch_instruments(self, *, timeout: float) -> pd.DataFrame:
        self.catalog_requests.append("stock")
        return super().fetch_instruments(timeout=timeout)


class BothSourcesOnline(FakeOnline):
    """East Money and Tencent both answer; Tencent must win."""

    def __init__(self) -> None:
        super().__init__()
        self.tencent_requests: list[dict[str, object]] = []

    def fetch_tencent_daily_history(
        self,
        market: str,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        self.tencent_requests.append(
            {
                "market": market,
                "code": code,
                "start_date": start_date,
                "end_date": end_date,
                "timeout": timeout,
            }
        )
        return _hist_frame().rename(
            columns={
                "日期": "date",
                "开盘": "open",
                "收盘": "close",
                "最高": "high",
                "最低": "low",
                "成交量": "volume",
                "成交额": "amount",
            }
        )


class EmptyTencentOnline(BothSourcesOnline):
    def fetch_tencent_daily_history(
        self,
        market: str,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        del market, code, start_date, end_date, timeout
        return pd.DataFrame()


class ValidEmptyHistoryOnline(FakeOnline):
    @staticmethod
    def _empty_history(columns: list[str]) -> pd.DataFrame:
        frame = pd.DataFrame(columns=columns)
        frame.attrs["selector_empty_response_status"] = "valid_no_data"
        return frame

    def fetch_tencent_daily_history(
        self,
        market: str,
        code: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        del market, code, start_date, end_date, timeout
        return self._empty_history(
            ["date", "open", "close", "high", "low", "volume", "turnover", "amount"]
        )

    def fetch_daily_history(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        *,
        timeout: float,
    ) -> pd.DataFrame:
        del symbol, start_date, end_date, timeout
        return self._empty_history(
            ["日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额", "换手率"]
        )


def _config(**overrides: object) -> MarketSyncConfig:
    values: dict[str, object] = {
        "universe": "all",
        "instrument_types": ("stock",),
        "sync_workers": 1,
    }
    values.update(overrides)
    return MarketSyncConfig(**values)


def _daily_frame(dates: list[str], status: str = "completed") -> pd.DataFrame:
    close = [10.0 + index * 0.1 for index in range(len(dates))]
    return pd.DataFrame(
        {
            "date": pd.to_datetime(dates),
            "open": close,
            "high": [value + 0.2 for value in close],
            "low": [value - 0.2 for value in close],
            "close": close,
            "volume": [1_000.0] * len(dates),
            "amount": [value * 1_000 for value in close],
            "bar_status": [status] * len(dates),
        }
    )


def _seed_store(
    tmp_path: Path,
    name: str = "gap-plan-db",
    *,
    coverage_end: date = date(2026, 9, 12),
) -> MarketDataStore:
    """三只标的：600000 已有 9-11、000001 只到 9-10、688001 全是盘中临时行。

    ``coverage_end`` 决定日历敢不敢回答「9-12 是不是交易日」：只声明到 9-11 时判不出，
    计划就不许裁掉任何一只。
    """

    store = MarketDataStore(tmp_path / name)
    for market, code, dates, status in (
        ("SH", "600000", ["2026-09-10", "2026-09-11"], "completed"),
        ("SZ", "000001", ["2026-09-09", "2026-09-10"], "completed"),
        ("SH", "688001", ["2026-09-10", "2026-09-11"], "provisional"),
    ):
        store.replace_local_bars(market, code, "stock", _daily_frame(dates, status))
    store.save_market_trading_calendar(
        [date(2026, 9, 10), date(2026, 9, 11)],
        source="eastmoney_sse_composite",
        coverage_start=date(2026, 1, 1),
        coverage_end=coverage_end,
    )
    return store


def _plan_service(store: MarketDataStore, clock_now: datetime) -> OnlineMarketSync:
    return OnlineMarketSync(
        store=store,
        module_factory=lambda: FakeOnline(),
        clock=lambda: clock_now,
    )
