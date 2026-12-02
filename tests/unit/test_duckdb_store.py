from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from threading import Event, Thread

import duckdb
import pandas as pd
import pytest

from aquest.market_data.models import InstrumentRef
from aquest.market_data.store import DuckDbMarketDataStore, default_data_dir
from aquest.market_data.store_base import (
    _WRITE_LOCK,
    BACKTEST_HISTORY_LIMIT,
    _duckdb_threads,
)


def _bars(*rows: tuple[str, str, str, float, str]) -> pd.DataFrame:
    values = rows or (
        ("SH", "600000", "2024-01-02", 10.0, "local"),
        ("SH", "600000", "2024-01-03", 11.0, "local"),
    )
    return pd.DataFrame(
        [
            {
                "market": market,
                "code": code,
                "instrument_type": "stock",
                "date": pd.Timestamp(day),
                "open": close - 0.5,
                "high": close + 0.5,
                "low": close - 1.0,
                "close": close,
                "volume": 1000.0,
                "amount": close * 1000,
                "source": source,
                "price_basis": "raw",
                "bar_status": "completed",
            }
            for market, code, day, close, source in values
        ]
    )


def test_default_data_dir_uses_aquest_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AQUEST_DATA_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_data_dir() == tmp_path / ".aquest"


def test_store_initializes_schema_and_reads_one_symbol(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    frame = store.read_bars("SH", "600000", start_date=date(2024, 1, 1))

    assert list(frame["date"].dt.strftime("%Y-%m-%d")) == ["2024-01-02", "2024-01-03"]
    assert list(frame["close"]) == [10.0, 11.0]


def test_duckdb_threads_config_caps_query_threads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AQUEST_DUCKDB_THREADS", "2")
    _duckdb_threads.cache_clear()
    try:
        store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
        with store.read_session() as connection:
            assert connection.execute("SELECT current_setting('threads')").fetchone() == (2,)
    finally:
        _duckdb_threads.cache_clear()


def test_duckdb_threads_ignores_invalid_and_zero_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reference = DuckDbMarketDataStore(tmp_path / "reference.duckdb")
    with reference.read_session() as connection:
        default = connection.execute("SELECT current_setting('threads')").fetchone()

    for value in ("0", "-3", "abc"):
        monkeypatch.setenv("AQUEST_DUCKDB_THREADS", value)
        _duckdb_threads.cache_clear()
        try:
            store = DuckDbMarketDataStore(tmp_path / f"capped-{value}.duckdb")
            with store.read_session() as connection:
                assert connection.execute("SELECT current_setting('threads')").fetchone() == default
        finally:
            _duckdb_threads.cache_clear()


def test_store_excludes_provisional_bars_by_default(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    frame = _bars()
    frame.loc[1, "bar_status"] = "provisional"
    store.replace_local_bars("SH", "600000", "stock", frame, price_basis="raw")

    completed = store.read_bars("SH", "600000")
    all_bars = store.read_bars("SH", "600000", include_provisional=True)

    assert len(completed) == 1
    assert len(all_bars) == 2


def test_latest_completed_closes_skips_provisional_and_other_bases(tmp_path: Path) -> None:
    """策略池每一行的「最新收盘」只认 raw 口径里最后一根已收盘的日线。

    列表把这一列直接读成一次全市场聚合，所以盘中 provisional 行和改口径之前留下的 hfq
    行都不能顶掉它：前者还没有真正的收盘价，后者和表格其余部分不是同一个价。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    intraday = _bars(
        ("SH", "600001", "2024-01-02", 20.0, "local"),
        ("SH", "600001", "2024-01-03", 21.0, "local"),
    )
    intraday.loc[intraday["date"] == pd.Timestamp("2024-01-03"), "bar_status"] = "provisional"
    store.replace_local_bars("SH", "600001", "stock", intraday, price_basis="raw")

    store.replace_local_bars(
        "SH",
        "600002",
        "stock",
        _bars(("SH", "600002", "2024-01-04", 30.0, "local")),
        price_basis="hfq",
    )

    assert store.latest_completed_closes() == {
        ("SH", "600000"): (11.0, "2024-01-03"),
        ("SH", "600001"): (20.0, "2024-01-02"),
    }


def test_research_trading_dates_ignore_provisional_and_hfq_only_sessions(
    tmp_path: Path,
) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    raw = _bars()
    raw.loc[1, "bar_status"] = "provisional"
    store.replace_local_bars("SH", "600000", "stock", raw, price_basis="raw")
    store.replace_local_bars(
        "SH",
        "600001",
        "stock",
        _bars(("SH", "600001", "2024-01-04", 12.0, "local")),
        price_basis="hfq",
    )

    assert store.read_trading_dates() == [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]
    assert store.read_completed_trading_dates() == [date(2024, 1, 2)]

    # 日历表同口径：provisional 与 hfq-only 的日期不能进去，否则自动同步会把目标日
    # 定在一个研究视图里根本不存在、也没有收盘数据的交易日上。
    assert store.rebuild_trading_calendar_from_bars() == 1
    assert store.latest_market_trading_date(date(2024, 1, 4)) == date(2024, 1, 2)


def test_online_rows_fill_missing_dates_but_never_replace_local(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    online = _bars(
        ("SH", "600000", "2024-01-03", 99.0, "online"),
        ("SH", "600000", "2024-01-04", 12.0, "online"),
    )
    store.upsert_online_bars(online)

    frame = store.read_bars("SH", "600000")

    assert list(frame["close"]) == [10.0, 11.0, 12.0]
    assert list(frame["source"]) == ["local", "local", "online"]


def test_stale_hfq_rows_are_invisible_to_reads_and_coverage(tmp_path: Path) -> None:
    """库里残留的旧复权行不能伪装成有效行情。

    读取默认只认 raw：改口径之前落下的 hfq 行既不会混进研究，也不会让覆盖区间
    误报"数据还在"——否则全量补齐会跳过这些标的，用户重下之后它们依然是空的。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="hfq")

    assert store.read_bars("SH", "600000").empty
    ref = next(ref for ref in store.list_instruments(include_missing=True) if ref.code == "600000")
    assert (ref.first_date, ref.last_date, ref.bar_count) == (None, None, 0)

    # 在线补上 raw 后，读取与覆盖区间都只反映 raw 行；hfq 行留在库里，
    # 仅供维护视角显式读取。
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SH", "600000", "2024-01-03", 11.0, "online"),
        )
    )
    frame = store.read_bars("SH", "600000")
    assert frame["source"].tolist() == ["online", "online"]
    ref = next(ref for ref in store.list_instruments(include_missing=True) if ref.code == "600000")
    assert (ref.first_date, ref.last_date, ref.bar_count) == (
        date(2024, 1, 2),
        date(2024, 1, 3),
        2,
    )
    assert len(store.read_bars("SH", "600000", price_basis="hfq")) == 2
    assert len(store.read_bars("SH", "600000", price_basis=None)) == 4

    # 最新快照同样只认 raw：增量同步拿它按日期比对"有没有新数据"，跨口径返回会让
    # 同一天两行互相覆盖，count 根的有效回看窗口也被砍半。
    refs = [ref for ref in store.list_instruments(include_missing=True) if ref.code == "600000"]
    latest = store.read_latest_bars(refs, count=2, include_provisional=True)
    # 修复前这 2 行是同一天的 raw + hfq（排序只按日期，两行并列），回看窗口被砍半。
    assert sorted(str(item.date()) for item in latest["date"]) == ["2024-01-02", "2024-01-03"]
    assert set(latest["price_basis"]) == {"raw"}
    assert latest["source"].tolist() == ["online", "online"]
    # 维护视角显式要全部口径时，同一天是两行——这正是缺省口径要挡掉的情况。
    assert len(store.read_latest_bars(refs, count=4, price_basis=None)) == 4


def test_batch_query_returns_sorted_instrument_groups(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars(
        "SH",
        "600001",
        "stock",
        _bars(("SH", "600001", "2024-01-02", 8.0, "local")),
        price_basis="raw",
    )
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    frame = store.read_many_bars(
        [InstrumentRef("SH", "600000", "stock"), InstrumentRef("SH", "600001", "stock")]
    )

    assert list(zip(frame["market"], frame["code"], strict=True)) == [
        ("SH", "600000"),
        ("SH", "600000"),
        ("SH", "600001"),
    ]


def test_batch_query_with_empty_selection_returns_empty_frame(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    assert store.read_many_bars([]).empty


def test_batch_query_can_include_bounded_warmup_bars_before_window(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    rows = _bars(
        ("SH", "600000", "2024-01-01", 10.0, "local"),
        ("SH", "600000", "2024-01-02", 11.0, "local"),
        ("SH", "600000", "2024-01-03", 12.0, "local"),
        ("SH", "600000", "2024-01-04", 13.0, "local"),
        ("SH", "600000", "2024-01-05", 14.0, "local"),
    )
    store.replace_local_bars("SH", "600000", "stock", rows, price_basis="raw")

    frame = store.read_many_bars(
        [InstrumentRef("SH", "600000", "stock")],
        start_date=date(2024, 1, 4),
        end_date=date(2024, 1, 5),
        warmup_bars=2,
    )

    assert list(frame["date"].dt.strftime("%Y-%m-%d")) == [
        "2024-01-02",
        "2024-01-03",
        "2024-01-04",
        "2024-01-05",
    ]


def test_store_status_reports_counts_and_range(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    status = store.status()

    assert status.database_path == str(tmp_path / "market.duckdb")
    assert status.instrument_count == 1
    assert status.bar_count == 2
    assert status.data_start == "2024-01-02"
    assert status.data_end == "2024-01-03"


def test_store_status_bar_count_ignores_other_price_bases(tmp_path: Path) -> None:
    """行情根数只按默认口径数，不能把 hfq 的衍生行也叠上去。

    这个数是 ``should_defer_precompute`` 的输入，也是 store 面板上那个「行情根数」。
    全表计数会在两种口径都落库时把它翻倍，于是预计算被提前判成「数据量过大」改成
    按需计算，而 ``instruments.bar_count`` 早就是只按默认口径聚合的了。
    """

    store = DuckDbMarketDataStore(tmp_path / "bases.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="hfq")

    status = store.status()

    assert status.instrument_count == 1
    assert status.bar_count == 2
    # 覆盖元数据同一把尺子：per-instrument 的 bar_count 也只数默认口径。
    refs = {item.code: item for item in store.list_instruments(include_missing=True)}
    assert refs["600000"].bar_count == 2


def test_replace_local_bars_only_replaces_its_own_price_basis(tmp_path: Path) -> None:
    """给同一个标的写 hfq 不能顺手把 raw 的全历史删掉。

    替换的范围就是"这个标的、这个口径、这些行"。以前 DELETE 只按 ``(market, code)``
    过滤，于是照 docstring 显式传 ``price_basis="hfq"`` 的调用方会静默丢掉 raw 历史 ——
    而 raw 才是默认读取、研究和指标缓存唯一认的口径。
    """

    store = DuckDbMarketDataStore(tmp_path / "replace-basis.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        _bars(("SH", "600000", "2024-01-02", 20.0, "local")),
        price_basis="hfq",
    )

    assert len(store.read_bars("SH", "600000")) == 2
    assert len(store.read_bars("SH", "600000", price_basis="hfq")) == 1
    assert store.status().bar_count == 2

    # 同口径替换照旧覆盖，别把"按口径隔离"误解成"只增不删"。
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        _bars(("SH", "600000", "2024-02-01", 9.0, "local")),
        price_basis="raw",
    )
    assert store.read_bars("SH", "600000")["date"].dt.strftime("%Y-%m-%d").tolist() == [
        "2024-02-01"
    ]
    assert len(store.read_bars("SH", "600000", price_basis="hfq")) == 1


def test_store_status_waits_for_an_in_process_writer(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    writer_started = Event()
    release_writer = Event()
    reader_finished = Event()
    observed = []

    def hold_write_lock() -> None:
        with _WRITE_LOCK:
            writer_started.set()
            assert release_writer.wait(timeout=2)

    def read_status() -> None:
        observed.append(store.status())
        reader_finished.set()

    writer = Thread(target=hold_write_lock)
    writer.start()
    assert writer_started.wait(timeout=2)

    reader = Thread(target=read_status)
    reader.start()
    # 这一条才是本测试的判据：写锁没放手，status() 就必须还卡着。
    assert not reader_finished.wait(timeout=0.1)
    release_writer.set()
    reader.join(timeout=2)
    writer.join(timeout=2)

    assert reader_finished.is_set()
    assert observed[0].bar_count == 2


def test_store_persists_instrument_name_metadata(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    assert store.update_instrument_names({("SH", "600000"): "浦发银行"}) == 1

    ref = store.list_instruments()[0]
    assert ref.name == "浦发银行"


def test_read_only_store_can_query_but_cannot_write(tmp_path: Path) -> None:
    database = tmp_path / "market.duckdb"
    store = DuckDbMarketDataStore(database)
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    read_only = DuckDbMarketDataStore(database, read_only=True)

    assert len(read_only.read_bars("SH", "600000")) == 2
    with pytest.raises(RuntimeError, match="只读"):
        read_only.set_meta("test", "value")
    with pytest.raises(RuntimeError, match="只读"):
        read_only.upsert_online_bars_many([_bars(("SH", "600000", "2024-01-02", 10.0, "online"))])


def test_store_retries_transient_duckdb_lock(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "market.duckdb"
    store = DuckDbMarketDataStore(database)
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    original_connect = duckdb.connect
    attempts = 0

    def flaky_connect(path, *, read_only=False, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise duckdb.IOException("Could not set lock on file: transient lock")
        return original_connect(path, read_only=read_only, **kwargs)

    monkeypatch.setattr(duckdb, "connect", flaky_connect)

    assert len(store.read_bars("SH", "600000")) == 2
    assert attempts == 3


def test_backup_database_creates_recoverable_copy(tmp_path: Path) -> None:
    database = tmp_path / "market.duckdb"
    store = DuckDbMarketDataStore(database)
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    backup = store.backup_database()

    assert backup.is_file()
    assert backup.read_bytes() == database.read_bytes()


def test_backup_database_retains_only_the_latest_copy(tmp_path: Path) -> None:
    database = tmp_path / "market.duckdb"
    store = DuckDbMarketDataStore(database)
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    first = store.backup_database()
    second = store.backup_database()

    backups = list(tmp_path.glob("market.bak-*.duckdb"))
    assert first != second
    assert not first.exists()
    assert backups == [second]
    assert second.read_bytes() == database.read_bytes()


def test_schema_upgrade_backups_existing_database_before_initialization(tmp_path: Path) -> None:
    database = tmp_path / "market.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute(
            "CREATE TABLE data_meta (key VARCHAR PRIMARY KEY, value VARCHAR, updated_at TIMESTAMP)"
        )
        connection.execute(
            "INSERT INTO data_meta VALUES ('schema_version', '0', CURRENT_TIMESTAMP)"
        )

    DuckDbMarketDataStore(database).status()

    backups = list(tmp_path.glob("market.bak-*.duckdb"))
    assert len(backups) == 1


def test_schema_upgrade_backfills_provider_for_legacy_online_rows(tmp_path: Path) -> None:
    database = tmp_path / "market.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute(
            """
            CREATE TABLE data_meta (
                key VARCHAR PRIMARY KEY,
                value VARCHAR,
                updated_at TIMESTAMP
            )
            """
        )
        connection.execute(
            "INSERT INTO data_meta VALUES ('schema_version', '9', CURRENT_TIMESTAMP)"
        )
        connection.execute(
            """
            CREATE TABLE instruments (
                market VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                name VARCHAR,
                instrument_type VARCHAR NOT NULL,
                board VARCHAR NOT NULL,
                source_path VARCHAR,
                first_date DATE,
                last_date DATE,
                bar_count BIGINT NOT NULL,
                source_state VARCHAR NOT NULL,
                updated_at TIMESTAMP NOT NULL,
                PRIMARY KEY (market, code)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE daily_bars (
                market VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                instrument_type VARCHAR NOT NULL,
                board VARCHAR NOT NULL,
                trade_date DATE NOT NULL,
                open DOUBLE NOT NULL,
                high DOUBLE NOT NULL,
                low DOUBLE NOT NULL,
                close DOUBLE NOT NULL,
                volume DOUBLE NOT NULL,
                amount DOUBLE NOT NULL,
                source VARCHAR NOT NULL,
                price_basis VARCHAR NOT NULL,
                bar_status VARCHAR NOT NULL,
                imported_at TIMESTAMP NOT NULL,
                UNIQUE (market, code, trade_date, price_basis)
            )
            """
        )
        connection.execute(
            "INSERT INTO instruments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "SH",
                "600000",
                "浦发银行",
                "stock",
                "main",
                None,
                "2024-01-02",
                "2024-01-02",
                1,
                "active",
                datetime.now(),
            ],
        )
        connection.execute(
            "INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "SH",
                "600000",
                "stock",
                "main",
                "2024-01-02",
                10.0,
                11.0,
                9.0,
                10.5,
                1000.0,
                10000.0,
                "online",
                "raw",
                "completed",
                datetime.now(),
            ],
        )

    store = DuckDbMarketDataStore(database)

    ref = store.list_instruments()[0]
    bar = store.read_bars("SH", "600000").iloc[0]

    # 历史在线行由已移除的 TDX 通道写入，迁移仍按 tdx 标记保留原貌。
    assert ref.provider == "tdx"
    assert bar["provider"] == "tdx"


def test_screen_history_keeps_only_the_latest_ten_results(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    result = {
        "market": "SH",
        "code": "600000",
        "signal_date": 20240103,
        "last_close": 11.0,
        "matched_signals": ["indicator_three.prepare_rally"],
        "match_count": 1,
        "indicator_values": {"indicator_three.var1": 9.0},
    }
    meta = {
        "total_candidates": 1,
        "total_scanned": 1,
        "total_signals": 1,
        "errors": 0,
        "skipped": 0,
        "failure_reasons": {},
        "skip_reasons": {},
    }

    for index in range(12):
        store.save_screen_history(
            f"job-{index}",
            results=[result],
            meta=meta,
            created_at=datetime(2024, 1, 1 + index, tzinfo=timezone.utc),
        )

    history = store.list_screen_history()
    loaded = store.read_screen_history("job-11")

    assert len(history) == 10
    assert [item["history_id"] for item in history] == [
        f"job-{index}" for index in range(11, 1, -1)
    ]
    assert loaded is not None
    assert loaded["results"] == [result]
    assert loaded["meta"] == meta
    assert store.read_screen_history("job-0") is None


def test_pooled_read_session_reuses_one_connection_per_thread(tmp_path: Path) -> None:
    """回归：开启复用时同一线程必须复用同一条只读连接（每次建连约 9.5 ms）。"""

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    pooled = DuckDbMarketDataStore(
        tmp_path / "market.duckdb", read_only=True, pool_read_connections=True
    )

    with pooled.read_session() as first:
        with pooled.read_session() as second:
            assert first is second

    assert list(pooled.read_bars("SH", "600000")["close"]) == [10.0, 11.0]


def test_unpooled_read_session_opens_a_fresh_connection(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    plain = DuckDbMarketDataStore(tmp_path / "market.duckdb", read_only=True)

    with plain.read_session() as first:
        with plain.read_session() as second:
            assert first is not second

    assert list(plain.read_bars("SH", "600000")["close"]) == [10.0, 11.0]


def test_pooled_read_session_is_per_thread(tmp_path: Path) -> None:
    """不同线程各自持有连接，避免跨线程共用 DuckDB 连接。"""

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    pooled = DuckDbMarketDataStore(
        tmp_path / "market.duckdb", read_only=True, pool_read_connections=True
    )
    # 持有对象引用，否则连接被回收后 id() 会被复用，断言会失真。
    seen: list[object] = []

    def collect() -> None:
        with pooled.read_session() as connection:
            seen.append(connection)

    with pooled.read_session() as main_connection:
        threads = [Thread(target=collect) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert all(connection is not main_connection for connection in seen)
    assert seen[0] is not seen[1]


def test_delete_bars_drops_only_the_requested_source(tmp_path: Path) -> None:
    """撤销一次本地导入：只删 local 行，在线同步写下的行必须留下。

    本地写入是"同 key 删 + 插"，被覆盖掉的在线行不会自己回来，所以回退之后
    这一段要重新在线同步补齐 —— 这是回退入口的语义，不是"恢复覆盖前的数据"。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SZ", "000001", "2024-01-02", 5.0, "online"),
        )
    )
    store.upsert_local_bars(_bars(("SH", "600000", "2024-01-02", 10.0, "local")))

    assert store.delete_bars(source="local") == 1
    assert store.read_bars("SH", "600000").empty
    assert store.read_bars("SZ", "000001")["source"].tolist() == ["online"]


def test_delete_bars_honours_the_date_window(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-05", 11.0, "local"),
            ("SH", "600000", "2024-01-09", 12.0, "local"),
        ),
        price_basis="raw",
    )

    removed = store.delete_bars(
        source="local",
        start_date=date(2024, 1, 3),
        end_date=date(2024, 1, 6),
    )

    assert removed == 1
    assert [str(value.date()) for value in store.read_bars("SH", "600000")["date"].tolist()] == [
        "2024-01-02",
        "2024-01-09",
    ]


def test_delete_bars_realigns_instrument_coverage(tmp_path: Path) -> None:
    """删除要同步覆盖元数据：库以为自己还有那段历史时，先删后下只补首尾两段。

    在线同步靠 ``instruments.first_date/last_date`` 判断"哪些区间已经有了"，所以
    删掉 daily_bars 却留着旧区间，等于让重下跳过中间那一段，而那段已经删没了。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SH", "600000", "2024-01-05", 11.0, "online"),
            ("SZ", "000001", "2024-01-05", 5.0, "online"),
        )
    )

    assert store.delete_bars(source="online", codes=["600000"]) == 2

    coverage = {ref.code: ref for ref in store.list_instruments(include_missing=True)}
    assert coverage["600000"].first_date is None
    assert coverage["600000"].last_date is None
    assert coverage["600000"].bar_count == 0
    # 没被删的标的保持原样：重算只该反映真实剩余的行。
    assert coverage["000001"].first_date == date(2024, 1, 5)
    assert coverage["000001"].last_date == date(2024, 1, 5)
    assert coverage["000001"].bar_count == 1


def test_delete_bars_only_bumps_affected_instruments(tmp_path: Path) -> None:
    """删除只该改写被删标的的 ``updated_at``。

    它参与 ``data_revisions()`` 的版本号；全表改写会让几千只票的指标缓存
    一起失效——修 20 只票触发一次全市场重算。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SZ", "000001", "2024-01-05", 5.0, "online"),
        )
    )

    def updated_at() -> dict[str, object]:
        with store.read_session() as connection:
            return dict(connection.execute("SELECT code, updated_at FROM instruments").fetchall())

    before = updated_at()
    assert store.delete_bars(codes=["600000"]) == 1
    after = updated_at()

    assert after["600000"] != before["600000"]
    assert after["000001"] == before["000001"]


def test_delete_bars_zeroes_coverage_when_other_price_basis_remains(tmp_path: Path) -> None:
    """raw 删空、其它口径还有残留行时，覆盖元数据必须清零。

    回填按 raw 聚合、清零却看全部口径时，这种标的两条 UPDATE 都不命中：旧区间原封
    不动留着，full_history 据此只补首尾两段，中间那段再也回不来。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SH", "600000", "2024-01-03", 10.0, "online"),
            ("SH", "600000", "2024-01-04", 10.0, "online"),
        )
    )
    store.upsert_local_bars(_bars(("SH", "600000", "2024-01-02", 13.0, "local")), price_basis="hfq")

    assert store.delete_bars(source="online", codes=["600000"]) == 3

    coverage = {ref.code: ref for ref in store.list_instruments(include_missing=True)}
    assert (coverage["600000"].first_date, coverage["600000"].last_date) == (None, None)
    assert coverage["600000"].bar_count == 0
    # 残留的 hfq 行本身不动，只是不再参与覆盖区间判定。
    assert len(store.read_bars("SH", "600000", price_basis="hfq")) == 1
    assert store.read_bars("SH", "600000").empty


def test_reimporting_identical_bars_keeps_indicator_revision(tmp_path: Path) -> None:
    """重导同一份 vipdoc 不该作废该标的的指标缓存。

    ``instruments.updated_at`` 参与修订号，而修订号是分块缓存的失效依据。本地写入以前
    无条件 bump：``imported_at`` 一定会变，但没有任何一个指标值会变，于是每导一次就把
    该标的全部分块重算一遍。在线写入侧早就按"真的改了才算改"处理了。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    frame = _bars(
        ("SH", "600000", "2024-01-02", 10.0, "local"),
        ("SH", "600000", "2024-01-03", 11.0, "local"),
    )
    store.replace_local_bars("SH", "600000", "stock", frame)
    revision = store.data_revision("SH", "600000")
    assert revision is not None

    store.replace_local_bars("SH", "600000", "stock", frame)
    assert store.data_revision("SH", "600000") == revision

    store.upsert_local_bars(frame)
    assert store.data_revision("SH", "600000") == revision

    # 改一个价、少一天，都必须让修订号往前走，否则旧指标值会接着服务新行情。
    changed = frame.copy(deep=True)
    changed.loc[1, "close"] = 12.0
    store.replace_local_bars("SH", "600000", "stock", changed)
    assert store.data_revision("SH", "600000") != revision

    trimmed = changed.iloc[:1]
    store.replace_local_bars("SH", "600000", "stock", trimmed)
    assert store.data_revision("SH", "600000") != revision


def test_reset_instrument_coverage_zeroes_stale_metadata(tmp_path: Path) -> None:
    """删除一行都没命中时也要能重置覆盖：上一次重刷删了没补回来就是这种状态。

    此时 ``delete_bars`` 不会触发重算（没删到行），留着旧区间会让这次重下只补
    首尾两段——而首尾两段对一只早已上市的票都是空的，等于什么都没下。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_online_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "online"),
            ("SZ", "000001", "2024-01-02", 5.0, "online"),
        )
    )

    assert store.reset_instrument_coverage([("SH", "600000")]) == 1

    coverage = {ref.code: ref for ref in store.list_instruments(include_missing=True)}
    assert (coverage["600000"].first_date, coverage["600000"].last_date) == (None, None)
    assert coverage["600000"].bar_count == 0
    # 没点名的标的不能被顺手清掉。
    assert coverage["000001"].first_date == date(2024, 1, 2)
    # 已经清过一次就没有可清的了。
    assert store.reset_instrument_coverage([("SH", "600000")]) == 0


def test_delete_bars_recomputes_coverage_from_remaining_rows(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-05", 11.0, "local"),
            ("SH", "600000", "2024-01-09", 12.0, "local"),
        ),
        price_basis="raw",
    )

    removed = store.delete_bars(
        source="local",
        start_date=date(2024, 1, 3),
        end_date=date(2024, 1, 6),
    )

    assert removed == 1
    ref = next(ref for ref in store.list_instruments() if ref.code == "600000")
    assert (ref.first_date, ref.last_date, ref.bar_count) == (
        date(2024, 1, 2),
        date(2024, 1, 9),
        2,
    )


# --------------------------------------------------------------------------
# 试验台账（候选池 #20：跨运行取最好的那一次，需要记账才能校正）
# --------------------------------------------------------------------------


def test_research_trial_ledger_round_trip(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")

    assert store.list_research_trials() == []

    store.save_research_trial(
        "trial-1",
        data_fingerprint="abc123",
        start_date="2020-01-01",
        end_date="2024-12-31",
        tested_conditions=900,
    )
    rows = store.list_research_trials()

    assert len(rows) == 1
    assert rows[0]["history_id"] == "trial-1"
    assert rows[0]["data_fingerprint"] == "abc123"
    assert rows[0]["start_date"] == "2020-01-01"
    assert rows[0]["end_date"] == "2024-12-31"
    assert rows[0]["tested_conditions"] == 900
    # 时间要能读回来做排序，不能是个字符串。
    assert isinstance(rows[0]["created_at"], datetime)


def test_research_trial_ledger_is_not_capped_by_history_limit(tmp_path: Path) -> None:
    """台账是累计计数：历史记录被淘汰不该把轮数一起抹掉。

    删掉一条历史不会撤销「用户当时看过它给的最好结果」，选择偏差还在。跟着
    backtest_history 截到 20 条会让 K 少算，Šidák 校正就不足——正好是把 #20 想
    防的东西又放回去。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    for index in range(BACKTEST_HISTORY_LIMIT + 5):
        store.save_research_trial(
            f"trial-{index}",
            data_fingerprint=f"fp-{index}",
            start_date="2020-01-01",
            end_date="2024-12-31",
            tested_conditions=100,
        )

    assert len(store.list_research_trials()) == BACKTEST_HISTORY_LIMIT + 5


def test_research_trial_same_id_overwrites(tmp_path: Path) -> None:
    """同一条历史重跑只更新，不累加成两条——否则轮数会被自己抬高。"""

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    for count in (900, 1200):
        store.save_research_trial(
            "trial-1",
            data_fingerprint="abc123",
            start_date="2020-01-01",
            end_date="2024-12-31",
            tested_conditions=count,
        )

    rows = store.list_research_trials()
    assert len(rows) == 1
    assert rows[0]["tested_conditions"] == 1200


def test_research_trial_rejects_bad_input(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")

    with pytest.raises(ValueError, match="研究历史 ID 不能为空"):
        store.save_research_trial(
            "  ",
            data_fingerprint="fp",
            start_date="2020-01-01",
            end_date="2024-12-31",
            tested_conditions=10,
        )
    with pytest.raises(ValueError, match="开始日期不能晚于结束日期"):
        store.save_research_trial(
            "trial-1",
            data_fingerprint="fp",
            start_date="2024-12-31",
            end_date="2020-01-01",
            tested_conditions=10,
        )
    with pytest.raises(ValueError, match="检验条件数不能为负数"):
        store.save_research_trial(
            "trial-1",
            data_fingerprint="fp",
            start_date="2020-01-01",
            end_date="2024-12-31",
            tested_conditions=-1,
        )


def test_research_trial_reset_returns_removed_count(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    for index in range(3):
        store.save_research_trial(
            f"trial-{index}",
            data_fingerprint="fp",
            start_date="2020-01-01",
            end_date="2024-12-31",
            tested_conditions=100,
        )

    assert store.reset_research_trials() == 3
    assert store.list_research_trials() == []
    # 再清一次是 0 而不是报错：重置按钮可能被连点。
    assert store.reset_research_trials() == 0


def test_latest_trade_date_reports_the_newest_completed_bar(tmp_path: Path) -> None:
    """行情是手动同步的，最新交易日几乎从不等于今天。

    任何按"从某天到现在"取窗口的调用方都得先问它：窗口终点一律取 ``today`` 的话，
    入组晚于最新行情时整个区间为空，而空区间会被误读成"库里没有行情"，再把原因
    错怪到标的上（说它们在起点没有收盘价）。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    # 空库要给 None，不能给今天——否则调用方会以为库里已经有数据了。
    assert store.latest_trade_date() is None

    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-05", 11.0, "local"),
        ),
        price_basis="raw",
    )
    assert store.latest_trade_date() == date(2024, 1, 5)

    # 后写的一天更早，不该把最大值拉回去。
    store.upsert_local_bars(_bars(("SH", "600000", "2024-01-03", 9.0, "local")), price_basis="raw")
    assert store.latest_trade_date() == date(2024, 1, 5)


def test_market_trading_calendar_persists_sessions_and_exposes_sync_check_state(
    tmp_path: Path,
) -> None:
    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    sessions = [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 9)]

    assert (
        store.save_market_trading_calendar(
            sessions,
            source="eastmoney_sse_composite",
        )
        == 3
    )
    assert store.latest_market_trading_date(date(2026, 10, 2)) == date(2026, 9, 30)
    assert store.latest_market_trading_date(date(2026, 10, 9)) == date(2026, 10, 9)

    store.set_meta("last_auto_sync_check_date", "2026-10-02")
    store.set_meta("last_auto_sync_check_session", "2026-09-30")
    status = store.status()

    assert status.market_calendar_latest_date == "2026-10-09"
    assert status.market_calendar_source == "eastmoney_sse_composite"
    assert status.market_calendar_updated_at is not None
    assert status.last_auto_sync_check_date == "2026-10-02"
    assert status.last_auto_sync_check_session == "2026-09-30"


def test_trading_calendar_can_be_rebuilt_from_bars(tmp_path: Path) -> None:
    """日历表空着的时候，``latest_market_trading_date`` 一直返回 ``None``。

    而且不报错。自动同步写日历的整段逻辑被"收盘后才执行"和"上游提供
    ``fetch_trading_calendar``"两个前提卡着，任何一环不满足就静默跳过，表就一直
    空着 —— 只有真正去查那个方法时才会发现拿到的是空值。从行情反推是等价的修复。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-03", 11.0, "local"),
            ("SH", "600000", "2024-01-04", 12.0, "local"),
        ),
        price_basis="raw",
    )

    assert store.latest_market_trading_date(date(2024, 1, 3)) is None

    assert store.rebuild_trading_calendar_from_bars() == 3
    assert store.latest_market_trading_date(date(2024, 1, 3)) == date(2024, 1, 3)
    # 查询区间内没有交易日时，向前取最近的那一天
    assert store.latest_market_trading_date(date(2024, 1, 10)) == date(2024, 1, 4)
    # 来源要如实标成从 bar 反推，不能冒充交易所口径
    assert store.status().market_calendar_source == "derived_from_bars"


def test_rebuild_keeps_provider_sessions_beyond_last_bar(tmp_path: Path) -> None:
    """重建不能冲掉自动同步写入的、比最后一根 bar 更晚的交易日。

    收盘后行情还没补上时，provider 日历会先记下当天；这时重建若按 bar 的范围
    收窄，日历就会回退一天，"今天是不是交易日"反而答错。
    """

    store = DuckDbMarketDataStore(tmp_path / "market.duckdb")
    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-03", 11.0, "local"),
        ),
        price_basis="raw",
    )
    store.save_market_trading_calendar(
        [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 5)],
        source="eastmoney_sse_composite",
    )

    assert store.rebuild_trading_calendar_from_bars() == 2
    assert store.latest_market_trading_date(date(2024, 1, 10)) == date(2024, 1, 5)


def test_provider_calendar_coverage_survives_rolling_refresh_and_derived_rebuild(
    tmp_path: Path,
) -> None:
    store = DuckDbMarketDataStore(tmp_path / "calendar-coverage.duckdb")
    store.save_market_trading_calendar(
        [date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)],
        source="eastmoney_sse_composite",
        coverage_start=date(2024, 1, 2),
        coverage_end=date(2024, 1, 4),
    )
    store.save_market_trading_calendar(
        [date(2024, 1, 4), date(2024, 1, 5), date(2024, 1, 8)],
        source="eastmoney_sse_composite",
        coverage_start=date(2024, 1, 4),
        coverage_end=date(2024, 1, 8),
    )
    store.upsert_local_bars(
        _bars(
            ("SH", "600000", "2024-01-02", 10.0, "local"),
            ("SH", "600000", "2024-01-03", 11.0, "local"),
        ),
        price_basis="raw",
    )

    assert store.rebuild_trading_calendar_from_bars() == 2
    assert store.read_authoritative_trading_dates(date(2024, 1, 2), date(2024, 1, 8)) == [
        date(2024, 1, 2),
        date(2024, 1, 3),
        date(2024, 1, 4),
        date(2024, 1, 5),
        date(2024, 1, 8),
    ]
    assert store.status().market_calendar_source == "eastmoney_sse_composite"
    # 覆盖窗口按开始日期原样交出去，不合并也不判断"够不够"：这是 gap_backfill 降级
    # 判定范围的依据，而重建日历（从行情日期并集写入）不该往里加声明。
    assert store.read_authoritative_calendar_coverage() == [
        (date(2024, 1, 2), date(2024, 1, 4)),
        (date(2024, 1, 4), date(2024, 1, 8)),
    ]


def test_provider_calendar_endpoints_do_not_prove_full_interval_coverage(
    tmp_path: Path,
) -> None:
    store = DuckDbMarketDataStore(tmp_path / "calendar-coverage-gap.duckdb")
    store.save_market_trading_calendar(
        [date(2024, 1, 2)],
        source="eastmoney_sse_composite",
        coverage_start=date(2024, 1, 2),
        coverage_end=date(2024, 1, 3),
    )
    store.save_market_trading_calendar(
        [date(2024, 1, 8)],
        source="eastmoney_sse_composite",
        coverage_start=date(2024, 1, 6),
        coverage_end=date(2024, 1, 8),
    )

    with pytest.raises(ValueError, match="未覆盖完整日期范围"):
        store.read_authoritative_trading_dates(date(2024, 1, 2), date(2024, 1, 8))
    # 断在哪一段要能问出来，调用方才可能只判接得上的那段而不是整批失败。
    assert store.read_authoritative_calendar_coverage() == [
        (date(2024, 1, 2), date(2024, 1, 3)),
        (date(2024, 1, 6), date(2024, 1, 8)),
    ]


def test_untrusted_calendar_sources_cannot_replace_authoritative_rows(tmp_path: Path) -> None:
    store = DuckDbMarketDataStore(tmp_path / "calendar-source-priority.duckdb")
    sessions = [date(2024, 1, 2), date(2024, 1, 3)]
    store.save_market_trading_calendar(
        sessions,
        source="eastmoney_sse_composite",
        coverage_start=date(2024, 1, 2),
        coverage_end=date(2024, 1, 3),
    )

    store.save_market_trading_calendar(sessions, source="derived_from_bars")
    store.save_market_trading_calendar(sessions, source="unknown_import")

    assert store.read_authoritative_trading_dates(date(2024, 1, 2), date(2024, 1, 3)) == sessions
    assert store.status().market_calendar_source == "eastmoney_sse_composite"


def test_calendar_sessions_and_coverage_roll_back_together_on_write_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = DuckDbMarketDataStore(tmp_path / "calendar-atomic.duckdb")
    original_connect = store._connect

    class FailingConnection:
        def __init__(self, connection) -> None:
            self._connection = connection

        def __enter__(self):
            self._connection.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._connection.__exit__(exc_type, exc_value, traceback)

        def __getattr__(self, name):
            return getattr(self._connection, name)

        def execute(self, query, parameters=None):
            if "INSERT INTO market_trading_calendar_coverage" in query:
                raise RuntimeError("injected coverage insert failure")
            if parameters is None:
                return self._connection.execute(query)
            return self._connection.execute(query, parameters)

        def executemany(self, query, parameters):
            return self._connection.executemany(query, parameters)

    def failing_connect(*args, **kwargs):
        return FailingConnection(original_connect(*args, **kwargs))

    monkeypatch.setattr(store, "_connect", failing_connect)

    with pytest.raises(RuntimeError, match="injected coverage insert failure"):
        store.save_market_trading_calendar(
            [date(2024, 1, 2), date(2024, 1, 3)],
            source="eastmoney_sse_composite",
            coverage_start=date(2024, 1, 2),
            coverage_end=date(2024, 1, 3),
        )

    assert store.latest_market_trading_date(date(2024, 1, 3)) is None
    with pytest.raises(ValueError, match="未覆盖完整日期范围"):
        store.read_authoritative_trading_dates(date(2024, 1, 2), date(2024, 1, 3))


def _online_frame(market: str, code: str, day: str, close: float) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "market": [market],
            "code": [code],
            "instrument_type": ["stock"],
            "date": [pd.Timestamp(day)],
            "open": [close - 0.5],
            "high": [close + 0.5],
            "low": [close - 1.0],
            "close": [close],
            "volume": [1000.0],
            "amount": [close * 1000],
            "source": ["online"],
            "price_basis": ["raw"],
            "bar_status": ["completed"],
            "provider": ["eastmoney"],
        }
    )


def test_online_batch_write_matches_per_row_writes_exactly(tmp_path: Path) -> None:
    """批量入口只合并事务：行情行与 instruments 元数据必须与逐只写逐位一致。"""

    row_by_row = DuckDbMarketDataStore(tmp_path / "row.duckdb")
    batched = DuckDbMarketDataStore(tmp_path / "batch.duckdb")
    frames = [_online_frame("SH", f"{600000 + i:06d}", "2026-10-19", 10.0 + i) for i in range(6)]
    empty = frames[0].iloc[0:0]

    for frame in frames:
        row_by_row.upsert_online_bars(frame)
    results = batched.upsert_online_bars_many([frames[0], frames[1], empty, *frames[2:]])
    assert results[:2] == [(1, 0), (1, 0)]
    assert results[2] == (0, 0)  # 空帧按位置给 (0, 0)
    assert results[3:] == [(1, 0)] * 4

    def snapshot(store: DuckDbMarketDataStore) -> tuple[list[tuple], list[tuple]]:
        with store.read_session() as connection:
            bars = connection.execute(
                "SELECT market, code, trade_date, open, high, low, close, volume, amount, "
                "source, provider, price_basis, bar_status FROM daily_bars "
                "ORDER BY market, code, trade_date"
            ).fetchall()
            instruments = connection.execute(
                "SELECT market, code, instrument_type, board, first_date, last_date, "
                "bar_count, source_state, last_provider FROM instruments "
                "ORDER BY market, code"
            ).fetchall()
        return bars, instruments

    assert snapshot(row_by_row) == snapshot(batched)


def test_online_batch_matches_per_row_protection_and_counts(tmp_path: Path) -> None:
    """批量入口的三种保护与逐只写一致：本地行、已收盘不被降级、已有在线行更新。

    批量把整批压成一条 DELETE/INSERT，最容易悄无声息丢掉的就是这些逐行条件，所以这里
    用同样的输入灌两个库，逐行比对行情、覆盖与计数。
    """

    def frame(
        market: str,
        code: str,
        day: str,
        close: float,
        status: str = "completed",
        name: str | None = None,
    ) -> pd.DataFrame:
        data = {
            "market": [market],
            "code": [code],
            "instrument_type": ["stock"],
            "date": [pd.Timestamp(day)],
            "open": [close - 0.5],
            "high": [close + 0.5],
            "low": [close - 1.0],
            "close": [close],
            "volume": [1000.0],
            "amount": [close * 1000],
            "source": ["online"],
            "price_basis": ["raw"],
            "bar_status": [status],
            "provider": ["eastmoney"],
        }
        if name is not None:
            data["name"] = [name]
        return pd.DataFrame(data)

    def seed(store: DuckDbMarketDataStore) -> None:
        store.replace_local_bars(
            "SH",
            "600000",
            "stock",
            pd.DataFrame(
                {
                    "date": [pd.Timestamp("2026-10-19")],
                    "open": [50.0],
                    "high": [51.0],
                    "low": [49.0],
                    "close": [50.0],
                    "volume": [100.0],
                    "amount": [5000.0],
                    "bar_status": ["completed"],
                }
            ),
            name="本地股",
        )
        store.upsert_online_bars(frame("SH", "600000", "2026-10-18", 49.0))
        store.upsert_online_bars(frame("SH", "600001", "2026-10-18", 20.0))

    row_by_row = DuckDbMarketDataStore(tmp_path / "row.duckdb")
    batched = DuckDbMarketDataStore(tmp_path / "batch.duckdb")
    seed(row_by_row)
    seed(batched)

    incoming = [
        frame("SH", "600000", "2026-10-19", 99.0),  # 本地行保护：不覆盖
        frame("SH", "600001", "2026-10-18", 20.0),  # 已有在线行、值没变
        frame("SH", "600001", "2026-10-19", 21.0, status="provisional"),  # 新的一天、盘中行
        frame("SH", "600002", "2026-10-19", 10.0, name="新股"),  # 全新标的
    ]

    def updated_at(store: DuckDbMarketDataStore) -> dict[str, object]:
        with store.read_session() as connection:
            return dict(connection.execute("SELECT code, updated_at FROM instruments").fetchall())

    before_row, before_batch = updated_at(row_by_row), updated_at(batched)
    row_results = [row_by_row.upsert_online_bars(item) for item in incoming]
    batch_results = batched.upsert_online_bars_many(incoming)
    after_row, after_batch = updated_at(row_by_row), updated_at(batched)

    assert row_results == batch_results

    def bars(store: DuckDbMarketDataStore) -> list[tuple]:
        with store.read_session() as connection:
            return connection.execute(
                "SELECT market, code, trade_date, open, high, low, close, volume, amount, "
                "source, provider, price_basis, bar_status FROM daily_bars "
                "ORDER BY market, code, trade_date"
            ).fetchall()

    def instruments(store: DuckDbMarketDataStore) -> list[tuple]:
        with store.read_session() as connection:
            return connection.execute(
                "SELECT market, code, name, first_date, last_date, bar_count, last_provider "
                "FROM instruments ORDER BY market, code"
            ).fetchall()

    assert bars(row_by_row) == bars(batched)
    assert instruments(row_by_row) == instruments(batched)
    # updated_at 的 bump 行为也要一致（时间戳本身是各自取的 _now()，只比是否被 bump）
    assert {code: after_row[code] != before_row.get(code) for code in after_row} == {
        code: after_batch[code] != before_batch.get(code) for code in after_batch
    }
