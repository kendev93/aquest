from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from aquest.market_data.benchmark import (
    BENCHMARK_SYMBOL,
    BENCHMARK_SYNC_META_KEY,
    NASDAQ_BENCHMARK_SYMBOL,
    SMALLCAP_BENCHMARK_SYMBOL,
    BenchmarkSyncError,
    refresh_benchmark_bars,
    sync_benchmark,
)
from aquest.market_data.store import MarketDataStore


def _fetcher(rows: list[tuple[date, float]]):
    def fetch(
        start_date: date,
        end_date: date,
        *,
        timeout: float,
        symbol: str = BENCHMARK_SYMBOL,
    ) -> list[tuple[date, float]]:
        del start_date, end_date, timeout, symbol
        return rows

    return fetch


def test_refresh_replaces_full_series_and_filters_invalid_rows(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    first = [(date(2015, 1, 5), 3.1), (date(2015, 1, 6), 3.2), (date(2015, 1, 7), 3.3)]
    assert refresh_benchmark_bars(store, _fetcher(first), today=date(2026, 11, 27)) == 3
    assert store.read_benchmark_bars(BENCHMARK_SYMBOL) == first

    # 前复权基准按最新除权基准整表重算：第二次同步只留第二次的行。
    second = [
        (date(2016, 1, 4), 3.0),
        (date(2016, 1, 5), float("nan")),
        (date(2014, 12, 31), 99.0),
        (date(2030, 1, 1), 3.5),
    ]
    assert refresh_benchmark_bars(store, _fetcher(second), today=date(2026, 11, 27)) == 1
    assert store.read_benchmark_bars(BENCHMARK_SYMBOL) == [(date(2016, 1, 4), 3.0)]
    assert store.read_benchmark_bars(
        BENCHMARK_SYMBOL,
        start_date=date(2016, 1, 1),
        end_date=date(2016, 1, 4),
    ) == [(date(2016, 1, 4), 3.0)]


def test_refresh_rejects_empty_series(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    with pytest.raises(BenchmarkSyncError):
        refresh_benchmark_bars(store, _fetcher([]), today=date(2026, 11, 27))


def test_sync_benchmark_refreshes_every_spec_and_records_series(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    calls: list[str] = []

    def fetch(
        start_date: date,
        end_date: date,
        *,
        timeout: float,
        symbol: str = BENCHMARK_SYMBOL,
    ) -> list[tuple[date, float]]:
        del start_date, end_date, timeout
        calls.append(symbol)
        return [(date(2026, 11, 26), 4.0 if symbol == BENCHMARK_SYMBOL else 1.2)]

    class Source:
        fetch_benchmark_bars = staticmethod(fetch)

    result = sync_benchmark(
        store,
        Source(),
        now=datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc),
    )

    assert calls == [BENCHMARK_SYMBOL, SMALLCAP_BENCHMARK_SYMBOL, NASDAQ_BENCHMARK_SYMBOL]
    assert result["status"] == "ok"
    assert result["bars"] == 3
    series = result["series"]
    assert isinstance(series, dict)
    assert series[BENCHMARK_SYMBOL]["bars"] == 1
    assert series[SMALLCAP_BENCHMARK_SYMBOL]["status"] == "ok"
    assert series[NASDAQ_BENCHMARK_SYMBOL]["status"] == "ok"
    assert store.read_benchmark_bars(NASDAQ_BENCHMARK_SYMBOL) == [(date(2026, 11, 26), 1.2)]
    assert store.read_benchmark_bars(SMALLCAP_BENCHMARK_SYMBOL) == [(date(2026, 11, 26), 1.2)]
    meta = store.get_meta(BENCHMARK_SYNC_META_KEY)
    assert meta is not None and '"563300"' in meta and '"159941"' in meta
