from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from threading import Event, Thread

import numpy as np
import pandas as pd
import pytest

from aquest.market_data.models import InstrumentRef
from aquest.market_data.store import MarketDataStore, default_data_dir
from aquest.market_data.store_base import (
    _WRITE_LOCK,
)
from tests.unit.market_data_store_support import _bars


def test_default_data_dir_uses_aquest_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("AQUEST_DATA_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    assert default_data_dir() == tmp_path / ".aquest"


def test_store_initializes_schema_and_reads_one_symbol(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    frame = store.read_bars("SH", "600000", start_date=date(2024, 1, 1))

    assert list(frame["date"].dt.strftime("%Y-%m-%d")) == ["2024-01-02", "2024-01-03"]
    assert list(frame["close"]) == [10.0, 11.0]


def test_store_excludes_provisional_bars_by_default(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    assert store.latest_completed_closes(
        [("SH", "600001"), ("SH", "600001"), ("SH", "600002"), ("SZ", "000001")]
    ) == {("SH", "600001"): (20.0, "2024-01-02")}
    assert store.latest_completed_closes([]) == {}
    assert {ref.code: ref.last_close for ref in store.list_instruments()} == {
        "600000": 11.0,
        "600001": 20.0,
        "600002": None,
    }


def test_research_trading_dates_ignore_provisional_and_hfq_only_sessions(
    tmp_path: Path,
) -> None:
    store = MarketDataStore(tmp_path / "market-db")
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
    assert store.read_completed_trading_dates(instrument_type="stock") == [date(2024, 1, 2)]
    assert store.read_completed_symbols() == [("SH", "600000")]

    # 日历表同口径：provisional 与 hfq-only 的日期不能进去，否则自动同步会把目标日
    # 定在一个研究视图里根本不存在、也没有收盘数据的交易日上。
    assert store.rebuild_trading_calendar_from_bars() == 1
    assert store.latest_market_trading_date(date(2024, 1, 4)) == date(2024, 1, 2)


def test_online_rows_fill_missing_dates_but_never_replace_local(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    assert store.read_many_bars([]).empty


def test_batch_query_can_include_bounded_warmup_bars_before_window(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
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


@pytest.mark.parametrize("include_provisional", [False, True])
def test_bounded_warmup_matches_universe_query_with_gaps_and_prior_only_symbol(
    tmp_path: Path, include_provisional: bool
) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    rows = _bars(
        ("SH", "600000", "2024-01-01", 10.0, "local"),
        ("SH", "600000", "2024-01-03", 11.0, "local"),
        ("SH", "600000", "2024-01-05", 12.0, "local"),
        ("SH", "600000", "2024-01-08", 13.0, "local"),
    )
    rows.loc[2, "bar_status"] = "provisional"
    store.replace_local_bars("SH", "600000", "stock", rows, price_basis="raw")
    store.replace_local_bars(
        "SH",
        "600001",
        "stock",
        _bars(("SH", "600001", "2024-01-02", 14.0, "local")),
        price_basis="raw",
    )
    store.replace_local_bars(
        "SH",
        "600002",
        "stock",
        _bars(("SH", "600002", "2024-01-04", 15.0, "local")),
        price_basis="hfq",
    )
    refs = [InstrumentRef("SH", code, "stock") for code in ("600000", "600000", "600001", "600002")]
    options = dict(
        start_date=date(2024, 1, 8),
        end_date=date(2024, 1, 8),
        warmup_bars=2,
        include_provisional=include_provisional,
    )
    actual = store.read_many_bars(refs, **options)
    pd.testing.assert_frame_equal(actual, store.read_many_bars(**options))
    assert actual["code"].tolist() == ["600000", "600000", "600000", "600001"]
    prior_dates = (
        ["2024-01-03", "2024-01-05"] if include_provisional else ["2024-01-01", "2024-01-03"]
    )
    assert actual["date"].dt.strftime("%Y-%m-%d").tolist() == [
        *prior_dates,
        "2024-01-08",
        "2024-01-02",
    ]


@pytest.mark.parametrize("warmup_bars", [0, 2])
def test_batch_copy_matches_cursor_for_daily_bar_types(tmp_path: Path, warmup_bars: int) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    stock = InstrumentRef("SZ", "000001", "stock")
    rows = _bars(
        ("SZ", "000001", "2024-01-01", 11.0, "local"),
        ("SZ", "000001", "2024-01-02", 12.0, "local"),
        ("SZ", "000001", "2024-01-03", 13.0, "local"),
    )
    store.replace_local_bars("SZ", "000001", "stock", rows, price_basis="raw")
    with store.write_transaction() as session:
        session.execute(
            "UPDATE daily_bars SET close = ?, volume = ?, amount = ?, source = ?, "
            "provider = ?, imported_at = ? WHERE trade_date = ?",
            [
                np.nextafter(12.0, np.inf).item(),
                -0.0,
                float("nan"),
                '行情,"源"\n第二行',
                "NaN",
                datetime(2024, 1, 2, 10, 30, 0, 789),
                date(2024, 1, 2),
            ],
        )
        session.execute(
            "UPDATE daily_bars SET close = ?, volume = ?, source = ?, imported_at = ? "
            "WHERE trade_date = ?",
            [5e-324, float("inf"), "", datetime(2024, 1, 3, 9), date(2024, 1, 3)],
        )

    options = dict(start_date=date(2024, 1, 2), end_date=date(2024, 1, 3), warmup_bars=warmup_bars)
    expected = store.read_many_bars([stock], **options)
    other_refs = [InstrumentRef("SZ", f"{i:06d}", "stock") for i in range(2, 66)]
    actual = store.read_many_bars([stock, *other_refs], **options)
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    for column in ("close", "volume", "amount"):
        np.testing.assert_array_equal(
            actual[column].to_numpy().view(np.uint64), expected[column].to_numpy().view(np.uint64)
        )
    assert actual["code"].eq("000001").all()
    assert actual.iloc[-1]["source"] == ""
    assert actual.iloc[-2]["provider"] == "NaN"


def test_store_status_reports_counts_and_range(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    status = store.status()

    assert status.database_path == str(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "bases-db")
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

    store = MarketDataStore(tmp_path / "replace-basis-db")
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
    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")

    assert store.update_instrument_names({("SH", "600000"): "浦发银行"}) == 1

    ref = store.list_instruments()[0]
    assert ref.name == "浦发银行"


def test_read_only_store_can_query_but_cannot_write(tmp_path: Path) -> None:
    database = tmp_path / "market-db"
    store = MarketDataStore(database)
    store.replace_local_bars("SH", "600000", "stock", _bars(), price_basis="raw")
    read_only = MarketDataStore(database, read_only=True)

    assert len(read_only.read_bars("SH", "600000")) == 2
    with pytest.raises(RuntimeError, match="只读"):
        read_only.set_meta("test", "value")
    with pytest.raises(RuntimeError, match="只读"):
        read_only.upsert_online_bars_many([_bars(("SH", "600000", "2024-01-02", 10.0, "online"))])


def test_screen_history_keeps_only_the_latest_ten_results(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")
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


def test_delete_bars_drops_only_the_requested_source(tmp_path: Path) -> None:
    """撤销一次本地导入：只删 local 行，在线同步写下的行必须留下。

    本地写入是"同 key 删 + 插"，被覆盖掉的在线行不会自己回来，所以回退之后
    这一段要重新在线同步补齐 —— 这是回退入口的语义，不是"恢复覆盖前的数据"。
    """

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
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
