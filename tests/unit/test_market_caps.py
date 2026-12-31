from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from aquest.adapters.market_data_sync import MarketDataSync
from aquest.adapters.online_market_client import OnlineDataError, OnlineMarketClient
from aquest.market_data.benchmark import BENCHMARK_SYMBOL, sync_benchmark
from aquest.market_data.market_caps import (
    MARKET_CAP_SYNC_META_KEY,
    MarketCapDailyRecord,
    MarketCapSyncError,
    backfill_market_cap_history,
    sync_market_cap_daily,
)
from aquest.market_data.store import MarketDataStore


class _Transport:
    def __init__(self, payloads: list[object]) -> None:
        self.payloads = list(payloads)
        self.calls: list[tuple[str, dict[str, object], float]] = []

    def __call__(self, url: str, params: Mapping[str, object], timeout: float) -> object:
        self.calls.append((url, dict(params), timeout))
        return self.payloads.pop(0)


def _record(
    *,
    market: str = "SH",
    code: str = "600000",
    trade_date: date = date(2026, 12, 30),
    close: float = 10.0,
    float_mv: float = 10.0e8,
) -> MarketCapDailyRecord:
    shares = float_mv / close if close > 0 else 1.0
    return MarketCapDailyRecord(
        market=market,
        code=code,
        trade_date=trade_date,
        close_price=close,
        total_market_cap=float_mv,
        float_market_cap=float_mv,
        total_shares=shares,
        float_shares=shares,
    )


def _bars(days: list[date]) -> pd.DataFrame:
    close = [10.0 + index * 0.1 for index in range(len(days))]
    return pd.DataFrame(
        {
            "market": "SH",
            "code": "600000",
            "instrument_type": "stock",
            "date": pd.to_datetime([item.isoformat() for item in days]),
            "open": close,
            "high": [value + 0.2 for value in close],
            "low": [value - 0.2 for value in close],
            "close": close,
            "volume": [1_000.0] * len(days),
            "amount": [value * 1_000 for value in close],
            "price_basis": "raw",
            "bar_status": ["completed"] * len(days),
        }
    )


def test_fetch_market_cap_history_parses_rows_and_paginates() -> None:
    transport = _Transport(
        [
            {
                "result": {
                    "pages": 2,
                    "data": [
                        {
                            "SECURITY_CODE": "600000",
                            "TRADE_DATE": "2026-12-30 00:00:00",
                            "CLOSE_PRICE": 11.75,
                            "TOTAL_MARKET_CAP": 391_343_600_025.0,
                            "NOTLIMITED_MARKETCAP_A": 391_343_600_025.0,
                            "TOTAL_SHARES": 33_305_838_300.0,
                            "FREE_SHARES_A": 33_305_838_300.0,
                        },
                        {"SECURITY_CODE": "900901", "CLOSE_PRICE": 0},
                    ],
                },
                "success": True,
                "code": 0,
            },
            {
                "result": {
                    "pages": 2,
                    "data": [
                        {
                            "SECURITY_CODE": "000001",
                            "TRADE_DATE": "2026-12-30 00:00:00",
                            "CLOSE_PRICE": 10.0,
                            "TOTAL_MARKET_CAP": 20_000_000_000.0,
                            "NOTLIMITED_MARKETCAP_A": 15_000_000_000.0,
                            "TOTAL_SHARES": 2_000_000_000.0,
                            "FREE_SHARES_A": 1_500_000_000.0,
                        }
                    ],
                },
                "success": True,
                "code": 0,
            },
        ]
    )

    abort_checks: list[bool] = []

    def abort_check() -> bool:
        abort_checks.append(True)
        return False

    service = MarketDataSync(
        eastmoney_module_factory=lambda: OnlineMarketClient(transport=transport)
    )
    records = service.fetch_market_cap_history(
        date(2026, 12, 30), timeout=8.0, abort_check=abort_check
    )

    assert abort_checks

    assert len(records) == 2
    by_symbol = {f"{item.market}{item.code}": item for item in records}
    assert set(by_symbol) == {"SH600000", "SZ000001"}
    assert by_symbol["SH600000"].close_price == 11.75
    assert by_symbol["SH600000"].float_market_cap == 391_343_600_025.0
    assert by_symbol["SZ000001"].total_market_cap == 20_000_000_000.0
    assert len(transport.calls) == 2
    first_url, first_params, timeout = transport.calls[0]
    assert first_url.endswith("/api/data/v1/get")
    assert first_params["reportName"] == "RPT_VALUEANALYSIS_DET"
    assert first_params["filter"] == "(TRADE_DATE='2026-12-30')"
    assert first_params["pageNumber"] == 1
    assert transport.calls[1][1]["pageNumber"] == 2
    assert timeout == 8.0


def test_fetch_market_cap_history_returns_empty_for_non_trading_day() -> None:
    transport = _Transport(
        [{"success": False, "result": None, "code": 9201, "message": "返回数据为空"}]
    )

    records = OnlineMarketClient(transport=transport).fetch_market_cap_history(
        date(2026, 12, 27), timeout=5.0
    )

    assert records == []


def test_market_cap_store_upserts_and_reads_latest_and_dates(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-store-db")
    first = date(2026, 12, 29)
    latest = date(2026, 12, 30)
    records = [
        _record(trade_date=first, float_mv=8.0e8),
        _record(trade_date=latest, float_mv=10.0e8),
        _record(market="SZ", code="000001", trade_date=latest, float_mv=20.0e8),
        _record(code="600001", trade_date=latest, close=0.0),
    ]

    assert store.upsert_market_cap_daily(records) == 3
    assert store.market_cap_coverage() == (first, latest)
    assert store.latest_market_cap_date() == latest
    assert store.read_market_cap_dates() == {first, latest}
    assert store.read_latest_market_caps([("SH", "600000")]) == (
        latest,
        {"SH600000": 10.0},
    )
    assert store.read_market_caps_on(first, [("SH", "600000")]) == {"SH600000": 8.0}
    as_of, caps = store.read_latest_market_caps()
    assert as_of == latest
    assert caps == {"SH600000": 10.0, "SZ000001": 20.0}

    updated = [_record(trade_date=latest, float_mv=12.0e8)]
    assert store.upsert_market_cap_daily(updated) == 1
    assert store.read_latest_market_caps([("SH", "600000")]) == (
        latest,
        {"SH600000": 12.0},
    )


def test_sync_market_cap_daily_refreshes_latest_and_skips_existing(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-sync-db")
    calls: list[date] = []

    class _Source:
        def fetch_market_cap_history(
            self,
            trade_date: date,
            *,
            timeout: float = 30.0,
            abort_check: object = None,
        ) -> list[MarketCapDailyRecord]:
            del timeout, abort_check
            calls.append(trade_date)
            return [_record(trade_date=trade_date)]

    target = date(2026, 12, 30)
    now = datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc)
    result = sync_market_cap_daily(store, _Source(), trade_date=target, now=now)

    assert result["status"] == "ok"
    assert result["rows"] == 1
    assert calls == [target]
    assert store.read_market_cap_dates() == {target}
    meta = store.get_meta(MARKET_CAP_SYNC_META_KEY)
    assert meta is not None and json.loads(meta)["status"] == "ok"

    again = sync_market_cap_daily(store, _Source(), trade_date=target, now=now)
    assert again["status"] == "skipped"
    assert len(calls) == 1


def test_sync_market_cap_daily_records_failure_without_raising(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-fail-db")

    class _BadSource:
        def fetch_market_cap_history(
            self,
            trade_date: date,
            *,
            timeout: float = 30.0,
            abort_check: object = None,
        ) -> list[MarketCapDailyRecord]:
            del trade_date, timeout, abort_check
            raise RuntimeError("上游断开")

    result = sync_market_cap_daily(
        store,
        _BadSource(),
        trade_date=date(2026, 12, 30),
        now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )

    assert result["status"] == "failed"
    assert "上游断开" in str(result["message"])
    meta = store.get_meta(MARKET_CAP_SYNC_META_KEY)
    assert meta is not None and json.loads(meta)["status"] == "failed"


def test_backfill_market_cap_history_resumes_and_retries_failed_dates(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-backfill-db")
    days = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)]
    store.upsert_online_bars(_bars(days))
    calls: list[date] = []
    failing: set[date] = {days[1]}

    class _Source:
        def fetch_market_cap_history(
            self,
            trade_date: date,
            *,
            timeout: float = 30.0,
            abort_check: object = None,
        ) -> list[MarketCapDailyRecord]:
            del timeout, abort_check
            calls.append(trade_date)
            if trade_date in failing:
                raise RuntimeError("临时失败")
            return [_record(trade_date=trade_date)]

    progress: list[tuple[int, int]] = []
    result = backfill_market_cap_history(
        store,
        _Source(),
        start_date=days[0],
        end_date=days[-1],
        progress_callback=lambda current, total: progress.append((current, total)),
        max_workers=2,
        now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )

    assert result["status"] == "partial"
    assert result["dates_total"] == 3
    assert result["dates_fetched"] == 2
    assert result["dates_skipped"] == 0
    assert result["errors"] == 1
    assert result["failed_dates"] == [days[1].isoformat()]
    assert result["rows"] == 2
    assert store.read_market_cap_dates() == {days[0], days[2]}
    assert progress[-1] == (3, 3)

    calls.clear()
    failing.clear()
    retried = backfill_market_cap_history(
        store,
        _Source(),
        start_date=days[0],
        end_date=days[-1],
        max_workers=2,
        now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )

    assert retried["status"] == "ok"
    assert retried["dates_fetched"] == 1
    assert retried["dates_skipped"] == 2
    assert calls == [days[1]]
    assert store.read_market_cap_dates() == set(days)

    calls.clear()
    complete = backfill_market_cap_history(
        store,
        _Source(),
        start_date=days[0],
        end_date=days[-1],
        max_workers=2,
        now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
    )
    assert complete["dates_fetched"] == 0
    assert complete["dates_skipped"] == 3
    assert calls == []


def test_backfill_market_cap_history_rejects_unsupported_source_and_all_failed(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-unsupported-db")
    with pytest.raises(MarketCapSyncError):
        backfill_market_cap_history(store, object())

    store.upsert_online_bars(_bars([date(2026, 12, 30)]))

    class _BadSource:
        def fetch_market_cap_history(
            self,
            trade_date: date,
            *,
            timeout: float = 30.0,
            abort_check: object = None,
        ) -> list[MarketCapDailyRecord]:
            del trade_date, timeout, abort_check
            raise RuntimeError("持续失败")

    with pytest.raises(MarketCapSyncError, match="持续失败"):
        backfill_market_cap_history(
            store,
            _BadSource(),
            start_date=date(2026, 12, 30),
            end_date=date(2026, 12, 30),
            max_workers=1,
            now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        )


def test_sync_benchmark_also_stores_daily_market_cap(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "cap-benchmark-db")
    target = date(2026, 12, 30)

    class _Source:
        def fetch_benchmark_bars(
            self,
            start_date: date,
            end_date: date,
            *,
            timeout: float = 30.0,
            symbol: str = BENCHMARK_SYMBOL,
        ) -> list[tuple[date, float]]:
            del start_date, end_date, timeout, symbol
            return [(target, 1.0)]

        def fetch_market_cap_history(
            self,
            trade_date: date,
            *,
            timeout: float = 30.0,
            abort_check: object = None,
        ) -> list[MarketCapDailyRecord]:
            del timeout, abort_check
            return [_record(trade_date=trade_date)]

    result = sync_benchmark(
        store,
        _Source(),
        now=datetime(2026, 12, 30, 8, 0, tzinfo=timezone.utc),
        end_date=target,
    )

    assert result["status"] == "ok"
    market_cap = result["market_cap"]
    assert isinstance(market_cap, dict) and market_cap["status"] == "ok"
    assert store.read_market_cap_dates() == {target}


def test_fetch_market_cap_history_rejects_an_empty_intermediate_page() -> None:
    transport = _Transport(
        [
            {"result": {"pages": 2, "data": [{"SECURITY_CODE": "600000"}]}},
            {"result": {"pages": 2, "data": []}},
        ]
    )
    with pytest.raises(OnlineDataError, match="分页不完整"):
        OnlineMarketClient(transport=transport).fetch_market_cap_history(
            date(2026, 12, 30), timeout=8.0
        )
