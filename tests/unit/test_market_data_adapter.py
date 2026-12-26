from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier, Lock

import pandas as pd
import pytest

from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore


def _frame(instrument_type: str = "stock") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "date": [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
            "open": [10.0, 11.0],
            "high": [11.0, 12.0],
            "low": [9.0, 10.0],
            "close": [10.5, 11.5],
            "volume": [1000.0, 1100.0],
            "amount": [10500.0, 12650.0],
            "bar_status": ["completed", "completed"],
            "instrument_type": [instrument_type, instrument_type],
        }
    )


def test_postgres_adapter_lists_and_reads_instruments_without_vipdoc(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    store.replace_local_bars("SH", "601398", "stock", _frame())
    adapter = StoreMarketDataAdapter(store)

    refs = adapter.list_stock_refs("/unused", "all")
    ref = adapter.stock_ref("/unused", "SH", "601398")

    assert [(item.market, item.code, item.instrument_type) for item in refs] == [
        ("SH", "600000", "stock"),
        ("SH", "601398", "stock"),
    ]
    assert ref.path == Path("/unused")
    assert ref.instrument_type == "stock"
    assert list(adapter.read_stock(ref)["close"]) == [10.5, 11.5]


def test_worker_adapter_reuses_one_immutable_stock_snapshot_per_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MarketDataStore(tmp_path / "cached-market-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    original_read = store.read_bars
    original_many_read = store.read_many_bars
    read_count = 0

    def read_bars(market: str, code: str) -> pd.DataFrame:
        nonlocal read_count
        read_count += 1
        return original_read(market, code)

    def read_many_bars(*args, **kwargs) -> pd.DataFrame:
        nonlocal read_count
        read_count += 1
        return original_many_read(*args, **kwargs)

    monkeypatch.setattr(store, "read_bars", read_bars)
    monkeypatch.setattr(store, "read_many_bars", read_many_bars)
    adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    ref = adapter.stock_ref("", "SH", "600000")

    first = adapter.read_stock(ref)
    first.loc[0, "close"] = -1
    second = adapter.read_stock(ref)

    assert read_count == 1
    assert second.loc[0, "close"] == 10.5

    window = adapter.read_many_stocks(
        [ref],
        start_date=date(2024, 1, 3),
        end_date=date(2024, 1, 3),
        warmup_bars=1,
    )
    assert window["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2024-01-02",
        "2024-01-03",
    ]
    assert read_count == 1

    adapter.clear_thread_stock_cache()
    adapter.read_stock(ref)
    assert read_count == 2


def test_worker_stock_snapshots_are_thread_local_and_concurrent_reads_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MarketDataStore(tmp_path / "thread-local-market-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    original_read = store.read_bars
    read_count = 0
    count_lock = Lock()

    def read_bars(market: str, code: str) -> pd.DataFrame:
        nonlocal read_count
        with count_lock:
            read_count += 1
        return original_read(market, code)

    monkeypatch.setattr(store, "read_bars", read_bars)
    adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    ref = adapter.stock_ref("", "SH", "600000")
    barrier = Barrier(2, timeout=3)

    def read_twice() -> tuple[pd.DataFrame, pd.DataFrame]:
        first = adapter.read_stock(ref)
        barrier.wait()
        second = adapter.read_stock(ref)
        return first, second

    with ThreadPoolExecutor(max_workers=2) as executor:
        frames = list(executor.map(lambda _index: read_twice(), range(2)))

    assert read_count == 2
    assert all(first.equals(second) for first, second in frames)


def _register_without_bars(store: MarketDataStore, market: str, code: str) -> None:
    """Insert an instrument row that has no ``daily_bars`` behind it.

    This is what a catalog-only import leaves behind: the directory was read, so
    the instrument exists, but no price series ever arrived.
    """

    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO instruments (
                market, code, name, instrument_type, board, bar_count, source_state, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, 'active', now())
            """,
            [market, code, "空标的", "fund", "main"],
        )


def test_adapter_presence_scan_returns_window_dates_and_present_symbols(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "presence-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    store.replace_local_bars(
        "SZ",
        "000001",
        "stock",
        pd.DataFrame(
            {
                "date": [pd.Timestamp("2024-01-04")],
                "open": [12.0],
                "high": [12.0],
                "low": [12.0],
                "close": [12.0],
                "volume": [1000.0],
                "amount": [12000.0],
                "bar_status": ["completed"],
            }
        ),
    )
    adapter = StoreMarketDataAdapter(store)
    refs = adapter.list_stock_refs("/unused", "all")

    dates, present = adapter.read_many_bar_presence(
        refs, start_date=date(2024, 1, 3), end_date=date(2024, 1, 4)
    )

    assert dates == [date(2024, 1, 3), date(2024, 1, 4)]
    assert present == [("SH", "600000"), ("SZ", "000001")]
    # 窗口只到 1 月 3 日时，后一只票还没有行情，不该出现在标的集合里。
    dates_only, present_only = adapter.read_many_bar_presence(
        refs, start_date=date(2024, 1, 3), end_date=date(2024, 1, 3)
    )
    assert dates_only == [date(2024, 1, 3)]
    assert present_only == [("SH", "600000")]


def test_postgres_adapter_skips_instruments_without_bars(tmp_path: Path) -> None:
    """A catalog-only row cannot be backtested, so it must not reach the pool."""

    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    _register_without_bars(store, "SH", "510050")
    adapter = StoreMarketDataAdapter(store)

    assert [(item.market, item.code) for item in adapter.list_stock_refs("/unused", "all")] == [
        ("SH", "600000")
    ]


def test_postgres_adapter_custom_universe_uses_codes_from_file(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _frame())
    store.replace_local_bars("SH", "601398", "stock", _frame())
    universe = tmp_path / "universe.txt"
    universe.write_text("SH 600000\nSH 601398\n", encoding="utf-8")
    adapter = StoreMarketDataAdapter(store)

    refs = adapter.list_stock_refs("/unused", "custom", universe)

    assert [(item.market, item.code) for item in refs] == [("SH", "600000"), ("SH", "601398")]
