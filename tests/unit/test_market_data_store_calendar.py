"""Trial ledger, trading calendar and online batch write tests for the market store."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import BACKTEST_HISTORY_LIMIT
from tests.unit.market_data_store_support import _bars


def test_research_trial_ledger_round_trip(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")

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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")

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
    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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

    store = MarketDataStore(tmp_path / "market-db")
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
    store = MarketDataStore(tmp_path / "calendar-coverage-db")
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
    store = MarketDataStore(tmp_path / "calendar-coverage-gap-db")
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
    store = MarketDataStore(tmp_path / "calendar-source-priority-db")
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
    store = MarketDataStore(tmp_path / "calendar-atomic-db")
    original_connect = store._connect

    class FailingConnection:
        def __init__(self, context_manager) -> None:
            self._context_manager = context_manager
            self._connection = None

        def __enter__(self):
            self._connection = self._context_manager.__enter__()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return self._context_manager.__exit__(exc_type, exc_value, traceback)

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

    row_by_row = MarketDataStore(tmp_path / "row-db")
    batched = MarketDataStore(tmp_path / "batch-db")
    frames = [_online_frame("SH", f"{600000 + i:06d}", "2026-10-19", 10.0 + i) for i in range(6)]
    empty = frames[0].iloc[0:0]

    for frame in frames:
        row_by_row.upsert_online_bars(frame)
    results = batched.upsert_online_bars_many([frames[0], frames[1], empty, *frames[2:]])
    assert results[:2] == [(1, 0), (1, 0)]
    assert results[2] == (0, 0)  # 空帧按位置给 (0, 0)
    assert results[3:] == [(1, 0)] * 4

    def snapshot(store: MarketDataStore) -> tuple[list[tuple], list[tuple]]:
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

    def seed(store: MarketDataStore) -> None:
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

    row_by_row = MarketDataStore(tmp_path / "row-db")
    batched = MarketDataStore(tmp_path / "batch-db")
    seed(row_by_row)
    seed(batched)

    incoming = [
        frame("SH", "600000", "2026-10-19", 99.0),  # 本地行保护：不覆盖
        frame("SH", "600001", "2026-10-18", 20.0),  # 已有在线行、值没变
        frame("SH", "600001", "2026-10-19", 21.0, status="provisional"),  # 新的一天、盘中行
        frame("SH", "600002", "2026-10-19", 10.0, name="新股"),  # 全新标的
    ]

    def updated_at(store: MarketDataStore) -> dict[str, object]:
        with store.read_session() as connection:
            return dict(connection.execute("SELECT code, updated_at FROM instruments").fetchall())

    before_row, before_batch = updated_at(row_by_row), updated_at(batched)
    row_results = [row_by_row.upsert_online_bars(item) for item in incoming]
    batch_results = batched.upsert_online_bars_many(incoming)
    after_row, after_batch = updated_at(row_by_row), updated_at(batched)

    assert row_results == batch_results

    def bars(store: MarketDataStore) -> list[tuple]:
        with store.read_session() as connection:
            return connection.execute(
                "SELECT market, code, trade_date, open, high, low, close, volume, amount, "
                "source, provider, price_basis, bar_status FROM daily_bars "
                "ORDER BY market, code, trade_date"
            ).fetchall()

    def instruments(store: MarketDataStore) -> list[tuple]:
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
