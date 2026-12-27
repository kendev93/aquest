from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import numpy as np
import pandas as pd
import pytest

from aquest.formulas.custom import parse_formula
from aquest.individual_research.service import _report_metrics
from aquest.jit import fast_sim_stats
from aquest.market_data.adjustment import CorporateAction, compute_factor_ratio
from aquest.market_data.models import StockRef
from aquest.portfolio_backtest.context import SortedDateIndex
from aquest.portfolio_backtest.report import _date_text
from aquest.portfolio_backtest.service import (
    PortfolioBacktestService,
    SimulationCheckpoint,
    _StockSeries,
)
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup
from tests.unit.portfolio_backtest_support import (
    FakeAdapter,
    _CountingReadAdapter,
    _trade_directions,
    config,
    stock_frame,
)


def test_indicators_use_adjusted_prices_while_fills_use_raw() -> None:
    """除权校正只作用于指标口径，成交价必须是真实价。

    构造一段行情：除权前后真实收盘价都低于 16，只有按除权校正后的价格才跨过
    阈值。于是

    * 指标若用 raw，买入条件永不成立，回测一笔都不做；
    * 指标用复权价，除权后第一天就产生信号；
    * 而成交价必须仍然是 raw 开盘价 —— 用复权价算股数的话，100 万能买到的手数
      完全是另一个数，涨跌停与整手也全都不再对应现实。
    """

    dates = pd.date_range("2024-01-02", periods=60, freq="B")
    # 除权前 41 天收在 11.x，除权后收在 12.6~13.2：真实价全程低于 16。
    close = np.where(
        np.arange(60) < 41, 11.0 + np.arange(60) % 9 * 0.1, 12.6 + np.arange(60) % 7 * 0.1
    )
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": close - 0.07,
            "high": close + 0.03,
            "low": close - 0.11,
            "close": close,
            "volume": np.full(60, 100_000.0),
            "amount": close * 100_000.0,
        }
    )
    ex_index = 40
    actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=dates[ex_index].date(),
            share_ratio=0.3,
            cash_per_share=0.2,
            factor_ratio=compute_factor_ratio(
                prev_close=float(close[ex_index - 1]),
                share_ratio=0.3,
                cash_per_share=0.2,
            ),
            action_type="mixed",
        ),
    )

    class ExDividendAdapter(FakeAdapter):
        def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
            return [
                StockRef(
                    market="SH",
                    code="600000",
                    name="测试600000",
                    path=Path(vipdoc_path) / "sh600000.day",
                )
            ]

        def read_stock(self, ref: StockRef) -> pd.DataFrame:
            return frame.copy(deep=True)

        def read_corporate_actions(self, ref: StockRef):
            return actions

    settings = config(
        formula_text="BUY:C>16; RANK:C;",
        max_positions=1,
        initial_cash=100_000.0,
        start_date=dates[0].date(),
        end_date=dates[-1].date(),
        stop_loss_pct=None,
        # 出口只用来满足"至少一个卖出规则"的校验，10 倍止盈在这段行情里不会触发。
        take_profit_pct=10.0,
    )

    report = PortfolioBacktestService(adapter=ExDividendAdapter()).run(settings)

    assert [trade["direction"] for trade in report.trades] == ["BUY"]
    # 复权后除权次日（index 41）的收盘 = 12.6 x 1.317 > 16 产生信号，
    # next_open 成交落在再下一根 bar。
    assert report.trades[0]["date"] == dates[ex_index + 2].strftime("%Y-%m-%d")
    # 成交价是 raw 开盘价，不是复权价。
    assert report.trades[0]["price"] == pytest.approx(float(frame["open"].iloc[ex_index + 2]))


def test_positions_are_adjusted_on_ex_dividend_day() -> None:
    """跨除权日必须同步股数与成本价、现金分红要入账。

    不调整的话：raw 价按 (20-0.2)/1.3 掉到 15.23，股数与成本价却还停在除权前，
    市值当天凭空少掉 23%，而且现金分红永远到不了账——跨越 6~7 月分红高峰的多年
    回测，净值会系统性偏低。
    """

    share_ratio, cash_per_share = 0.3, 0.2
    before = 20.0
    after = (before - cash_per_share) / (1.0 + share_ratio)
    ex_index = 40
    dates = pd.date_range("2024-01-02", periods=60, freq="B")
    close = np.where(np.arange(60) < ex_index, before, after)
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": close + 0.03,
            "low": close - 0.03,
            "close": close,
            "volume": np.full(60, 100_000.0),
            "amount": close * 100_000.0,
        }
    )
    actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=dates[ex_index].date(),
            share_ratio=share_ratio,
            cash_per_share=cash_per_share,
            factor_ratio=compute_factor_ratio(
                prev_close=before,
                share_ratio=share_ratio,
                cash_per_share=cash_per_share,
            ),
            action_type="mixed",
        ),
    )

    class ExDividendAdapter(FakeAdapter):
        def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
            return [
                StockRef(
                    market="SH",
                    code="600000",
                    name="测试600000",
                    path=Path(vipdoc_path) / "sh600000.day",
                )
            ]

        def read_stock(self, ref: StockRef) -> pd.DataFrame:
            return frame.copy(deep=True)

        def read_corporate_actions(self, ref: StockRef):
            return actions

    settings = config(
        formula_text="BUY:C>19; RANK:C;",
        max_positions=1,
        initial_cash=100_000.0,
        start_date=dates[0].date(),
        end_date=dates[-1].date(),
        stop_loss_pct=None,
        # 只用来满足"至少一个卖出规则"的校验，这段行情里不会触发。
        take_profit_pct=10.0,
    )

    report = PortfolioBacktestService(adapter=ExDividendAdapter()).run(settings)

    # 全程只买不卖，方便只看除权日那一天的效应。
    assert [trade["direction"] for trade in report.trades] == ["BUY"]
    # 1) 总资产在除权日应当连续：市值 + 到账的现金红利 = 原有市值。
    totals = [float(row["total"]) for row in report.equity_curve]
    index = len(totals) - (len(dates) - ex_index)
    assert totals[index] == pytest.approx(totals[index - 1], rel=1e-6)
    # 2) 股数照 1+share_ratio 放大。
    state = report.current_state
    assert state is not None
    holdings = list(cast("list[dict[str, object]]", state["holdings"]))
    assert holdings
    assert float(cast("float", holdings[0]["size"])) == pytest.approx(
        float(cast("float", report.trades[0]["size"])) * (1.0 + share_ratio)
    )


def test_run_stock_refreshes_corporate_actions_between_top_level_runs() -> None:
    dates = pd.date_range("2024-01-01", periods=5, freq="D")
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": [20.0, 20.0, 10.0, 10.0, 10.0],
            "high": [20.0] * 2 + [10.0] * 3,
            "low": [20.0] * 2 + [10.0] * 3,
            "close": [20.0] * 2 + [10.0] * 3,
            "volume": np.full(5, 100_000.0),
            "amount": [2_000_000.0] * 2 + [1_000_000.0] * 3,
        }
    )

    class MutableActionAdapter(FakeAdapter):
        actions: tuple[CorporateAction, ...] = ()

        def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
            return [self.stock_ref(vipdoc_path, "SH", "600000")]

        def read_stock(self, ref: StockRef) -> pd.DataFrame:
            return frame.copy(deep=True)

        def read_corporate_actions(self, ref: StockRef):
            return self.actions

    adapter = MutableActionAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(
        formula_text="BUY:C>0; RANK:C;",
        max_positions=1,
        initial_cash=100_000.0,
        start_date=dates[0].date(),
        end_date=dates[-1].date(),
        stop_loss_pct=None,
        take_profit_pct=10.0,
    )

    before = service.run_stock(ref, settings)
    adapter.actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=dates[2].date(),
            share_ratio=1.0,
            cash_per_share=0.0,
            factor_ratio=compute_factor_ratio(
                prev_close=20.0,
                share_ratio=1.0,
                cash_per_share=0.0,
            ),
            action_type="stock_dividend",
        ),
    )

    refreshed = service.run_stock(ref, settings)
    fresh_service = PortfolioBacktestService(adapter=adapter).run_stock(ref, settings)

    assert float(before.equity_curve[-1]["total"]) == pytest.approx(50_000.0)
    assert float(refreshed.equity_curve[-1]["total"]) == pytest.approx(100_000.0)
    assert before.data_fingerprint != refreshed.data_fingerprint
    assert refreshed.equity_curve == fresh_service.equity_curve


def test_run_stock_metrics_only_matches_full_report_performance() -> None:
    closes = [10.0, 12.0, 9.0, 11.0] * 20
    adapter = FakeAdapter()
    adapter.frames["600000"] = stock_frame(closes)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(
        max_positions=1,
        initial_cash=100_000.0,
        take_profit_pct=0.10,
        stop_loss_pct=0.05,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 1) + timedelta(days=len(closes) - 1),
    )

    full = service.run_stock(ref, settings)
    fast_sim_stats(reset=True)
    try:
        metrics = service.run_stock(ref, settings, metrics_only=True)
    finally:
        stats = fast_sim_stats(reset=True)
    # 内核回退时对拍照样「通过」——必须显式断言 metrics_only 真的走了内核。
    if os.environ.get("AQUEST_FAST_SIM", "1") != "0":
        assert stats.get("portfolio:hit") == 1, f"内核未命中（静默回退）：{stats}"

    assert metrics.data_fingerprint == full.data_fingerprint
    assert metrics.bars == full.bars
    assert metrics.start_date == full.start_date
    assert metrics.end_date == full.end_date
    # 内核与状态机的成交序列一致（方向 + 被拒标记是 _report_metrics 的读取面）。
    assert _trade_directions(metrics) == _trade_directions(full)
    assert len(_trade_directions(full)) > 4
    assert set(metrics.performance) >= {
        "total_return",
        "annual_return",
        "sharpe",
        "max_drawdown",
        "win_rate",
        "payoff_ratio",
        "profit_factor",
        "total_trades",
        "avg_holding_days",
        "turnover",
    }
    for key, value in metrics.performance.items():
        if value is None:
            if key == "avg_holding_trading_days":
                # 仅指标模式不带资金曲线日期，交易日口径不可计算；完整报告有日历才算得出。
                continue
            assert full.performance[key] is None
        else:
            assert value == pytest.approx(cast("float", full.performance[key]))
    assert metrics.equity_curve == ()
    assert _report_metrics(metrics) == _report_metrics(full)


def test_run_stock_metrics_only_preflight_no_trade_matches_full_metrics() -> None:
    closes = [10.0 + index * 0.1 for index in range(30)]
    adapter = FakeAdapter()
    adapter.frames["600000"] = stock_frame(closes)
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(
        formula_text="BUY:C<0; RANK:C;",
        max_positions=1,
        initial_cash=100_000.0,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 30),
    )

    full = service.run_stock(ref, settings)
    metrics = service.run_stock(ref, settings, metrics_only=True)

    assert metrics.data_fingerprint == full.data_fingerprint
    assert _trade_directions(metrics) == _trade_directions(full) == []
    assert int(cast("float", metrics.performance["total_trades"])) == 0
    assert metrics.diagnostic == "预检无可交易候选"
    assert _report_metrics(metrics) == _report_metrics(full)


def test_context_dates_preserve_local_day_across_utc_boundary() -> None:
    adapter = FakeAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    frame = stock_frame([10, 11, 12])
    frame["date"] = pd.date_range(
        "1969-12-31 00:05", periods=len(frame), freq="D", tz="Asia/Shanghai"
    )

    base = service._build_context_base(
        ref, config(start_date=date(1969, 12, 31), end_date=date(1970, 1, 2)), frame, (), 14
    )

    assert base.dates.tolist() == [19691231, 19700101, 19700102]


@pytest.mark.parametrize("append", [False, True])
def test_unpinned_context_reads_revised_stock_on_next_run(append: bool) -> None:
    adapter = FakeAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(end_date=date(2024, 1, 6))
    before = service.run_stock(ref, settings)
    prices = [10, 11, 12, 13, 14, 15, 30] if append else [10, 11, 12, 13, 14, 25]
    adapter.frames[ref.code] = stock_frame(prices)
    if append:
        settings = config(end_date=date(2024, 1, 7))
    updated = service.run_stock(ref, settings)
    fresh = PortfolioBacktestService(adapter=adapter).run_stock(ref, settings)

    assert updated.data_fingerprint != before.data_fingerprint
    assert updated.to_dict() == fresh.to_dict()


def test_clearing_pinned_stock_snapshot_invalidates_cached_context(tmp_path: Path) -> None:
    from aquest.market_data.adapter import StoreMarketDataAdapter
    from aquest.market_data.store import MarketDataStore

    store = MarketDataStore(tmp_path / "market")
    adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    service = PortfolioBacktestService(adapter=adapter)
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        stock_frame([10, 11, 12, 13, 14, 15]).assign(bar_status="completed"),
    )
    ref = adapter.stock_ref("", "SH", "600000")
    settings = config()
    initial = service.run_stock(ref, settings)

    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        stock_frame([10, 11, 12, 13, 14, 25]).assign(bar_status="completed"),
    )
    assert service.run_stock(ref, settings).data_fingerprint == initial.data_fingerprint
    adapter.clear_thread_stock_cache()

    updated = service.run_stock(ref, settings)
    assert updated.data_fingerprint != initial.data_fingerprint
    assert (
        updated.to_dict()
        == PortfolioBacktestService(adapter=adapter).run_stock(ref, settings).to_dict()
    )


def test_context_base_cache_hits_within_same_window() -> None:
    """同股同窗口的逐候选评估复用底座：行情只读一次，结果逐字段一致。"""

    adapter = _CountingReadAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(max_positions=1, initial_cash=100_000.0)

    first = service.run_stock(ref, settings)
    assert adapter.read_calls == 1
    second = service.run_stock(ref, settings)
    assert adapter.read_calls == 1
    assert second.data_fingerprint == first.data_fingerprint
    assert _trade_directions(second) == _trade_directions(first)
    assert second.performance["total_return"] == first.performance["total_return"]


def test_context_base_cache_keeps_both_research_windows() -> None:
    """规则对初筛在训练/验证两个窗口间交替，两个底座都应保持全热。"""

    adapter = _CountingReadAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    train = config(max_positions=1, start_date=date(2024, 1, 1), end_date=date(2024, 1, 4))
    validation = config(max_positions=1, start_date=date(2024, 1, 5), end_date=date(2024, 1, 6))

    for _ in range(3):
        service.run_stock(ref, train)
        service.run_stock(ref, validation)

    # 两个窗口共享同一份行情预处理结果，适配器只读一次；底座仍按窗口各存一份。
    assert adapter.read_calls == 1
    assert len(service._context_base_cache) == 2  # type: ignore[attr-defined]


def test_prepared_stock_cache_reused_across_windows() -> None:
    """同一只票不同窗口复用预处理与全帧指纹，三个窗口只准备一次。"""

    adapter = _CountingReadAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    windows = [
        config(max_positions=1, start_date=date(2024, 1, 1), end_date=date(2024, 1, 2)),
        config(max_positions=1, start_date=date(2024, 1, 3), end_date=date(2024, 1, 4)),
        config(max_positions=1, start_date=date(2024, 1, 5), end_date=date(2024, 1, 6)),
    ]

    bases = [service._build_context_base(ref, window, None, (), 14) for window in windows]

    assert adapter.read_calls == 1
    assert len({base.data_fingerprint for base in bases}) == 1
    assert [base.dates.tolist() for base in bases] == [
        [20240101, 20240102],
        [20240103, 20240104],
        [20240105, 20240106],
    ]


def test_context_base_cache_evicts_oldest_entries() -> None:
    adapter = _CountingReadAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")

    for offset in range(5):
        service.run_stock(
            ref,
            config(
                max_positions=1,
                start_date=date(2024, 1, 1),
                end_date=date(2024, 1, 2 + offset),
            ),
        )

    assert len(service._context_base_cache) == 4  # type: ignore[attr-defined]


def test_context_base_cache_bypassed_for_explicit_frames() -> None:
    """批量路径自带窗口帧（含 warmup），语义与全历史帧不同，绝不能进同一缓存。"""

    adapter = FakeAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    ref = adapter.stock_ref("/tmp/vipdoc", "SH", "600000")
    settings = config(max_positions=1)
    frame = adapter.read_stock(ref)
    parsed = parse_formula(settings.formula_text) if settings.formula_text else None

    context = service._build_context(ref, settings, parsed, frame)

    assert context is not None
    assert getattr(service, "_context_base_cache", None) is None


def test_prepared_context_action_preload_caches_missing_events_as_empty() -> None:
    class BatchActionAdapter:
        batch_calls = 0
        single_calls = 0

        def load_corporate_actions(self, keys):
            self.batch_calls += 1
            return {}

        def read_corporate_actions(self, ref: StockRef):
            self.single_calls += 1
            return ()

    adapter = BatchActionAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    service._refresh_corporate_action_cache()
    service._preload_corporate_actions([("SH", "600000"), ("SH", "600001")])

    assert (
        service._corporate_actions(
            StockRef(market="SH", code="600000", path=Path("/tmp/600000.day"))
        )
        == ()
    )
    assert adapter.batch_calls == 1
    assert adapter.single_calls == 0


def test_prepared_runs_refresh_actions_once_per_context_batch() -> None:
    """一次寻优里上万个候选共用同一批 contexts：逐候选重查等于逐候选开一条库连接。

    「每次运行都能看到最新除权事件」的契约粒度是一次运行，不是一个 trial；换一批
    contexts（下一组规则对的寻优）必须立刻重查，否则新登记的除权进不了复权。
    """

    class CountingAdapter:
        def __init__(self) -> None:
            self.batch_calls = 0

        def load_corporate_actions(self, keys):
            self.batch_calls += 1
            return {}

    adapter = CountingAdapter()
    service = PortfolioBacktestService(adapter=adapter)
    dates = np.asarray([20240102, 20240103, 20240104], dtype=np.int64)
    context = _StockSeries(
        market="SH",
        code="600000",
        instrument_type="stock",
        board="main",
        dates=dates,
        opens=np.full(3, 10.0),
        highs=np.full(3, 10.0),
        lows=np.full(3, 10.0),
        closes=np.full(3, 10.0),
        atrs=np.full(3, np.nan),
        buy_mask=np.asarray([True, False, False]),
        sell_mask=np.zeros(3, dtype=bool),
        signals={},
        values={"price.close": np.full(3, 10.0)},
        date_to_index=SortedDateIndex(dates),
        data_fingerprint="batch-guard",
    )
    settings = config(
        formula_text=None,
        selected_signals=(),
        ranking_value="price.close",
        buy_rule=RuleGroup(
            conditions=(
                ScreenCondition(left_value="price.close", operator="gt", right_constant=0.0),
            ),
        ),
        sell_rule=RuleGroup(
            conditions=(
                ScreenCondition(left_value="price.close", operator="lt", right_constant=0.0),
            ),
        ),
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 4),
    )
    contexts = [context]

    service.run_prepared_metrics(settings, contexts)
    service.run_prepared_metrics(settings, contexts)
    assert adapter.batch_calls == 1

    service.run_prepared_metrics(settings, list(contexts))
    assert adapter.batch_calls == 2


@pytest.mark.parametrize("value", [20150105, 20240101, 20240229, 20261231])
def test_date_text_matches_the_pandas_formatting_it_replaces(value: int) -> None:
    """明细路径每根 bar 都转一次日期文本，纯切片必须与原来的 pandas 逐字符一致。"""

    assert _date_text(value) == pd.to_datetime(str(value), format="%Y%m%d").strftime("%Y-%m-%d")


@pytest.mark.parametrize("prefix_length", [2, 3, 4])
def test_halted_stock_applies_due_actions_on_its_next_bar_and_resumes_idempotently(
    prefix_length: int,
) -> None:
    global_dates = np.asarray([20240101, 20240102, 20240103, 20240104, 20240105], dtype=np.int64)
    stock_dates = np.asarray([20240101, 20240102, 20240104, 20240105], dtype=np.int64)
    context = _StockSeries(
        market="SH",
        code="600000",
        instrument_type="stock",
        board="main",
        dates=stock_dates,
        opens=np.asarray([20.0, 20.0, 5.0, 5.0]),
        highs=np.asarray([20.0, 20.0, 5.0, 5.0]),
        lows=np.asarray([20.0, 20.0, 5.0, 5.0]),
        closes=np.asarray([20.0, 20.0, 5.0, 5.0]),
        atrs=np.full(4, np.nan),
        buy_mask=np.asarray([True, False, False, False]),
        sell_mask=np.asarray([False, False, False, False]),
        signals={},
        values={"custom.rank": np.asarray([1.0, 1.0, 1.0, 1.0])},
        date_to_index={int(value): index for index, value in enumerate(stock_dates)},
        data_fingerprint="halted-action-context",
    )
    companion_dates = global_dates
    companion = _StockSeries(
        market="SH",
        code="600001",
        instrument_type="stock",
        board="main",
        dates=companion_dates,
        opens=np.full(5, 10.0),
        highs=np.full(5, 10.0),
        lows=np.full(5, 10.0),
        closes=np.full(5, 10.0),
        atrs=np.full(5, np.nan),
        buy_mask=np.zeros(5, dtype=bool),
        sell_mask=np.zeros(5, dtype=bool),
        signals={},
        values={"custom.rank": np.ones(5)},
        date_to_index={int(value): index for index, value in enumerate(companion_dates)},
        data_fingerprint="companion-context",
    )
    actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=date(2024, 1, 3),
            share_ratio=1.0,
            cash_per_share=0.0,
            factor_ratio=2.0,
            action_type="stock_dividend",
        ),
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=date(2024, 1, 4),
            share_ratio=1.0,
            cash_per_share=0.0,
            factor_ratio=2.0,
            action_type="stock_dividend",
        ),
    )

    class ActionReader:
        def read_corporate_actions(self, ref: StockRef):
            return actions if ref.code == "600000" else ()

    service = PortfolioBacktestService(adapter=ActionReader())
    settings = config(
        formula_text=None,
        selected_signals=(),
        buy_rule=RuleGroup(
            conditions=(
                ScreenCondition(left_value="price.close", operator="gt", right_constant=0.0),
            ),
        ),
        sell_rule=RuleGroup(
            conditions=(
                ScreenCondition(left_value="price.close", operator="lt", right_constant=0.0),
            ),
        ),
        stop_loss_pct=None,
        take_profit_pct=10.0,
        initial_cash=100_000.0,
        max_positions=1,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 5),
    )
    full = service._simulate(
        [context, companion],
        global_dates.tolist(),
        settings,
        data_fingerprint="halted-action-context",
    )
    prefix = service._simulate(
        [context, companion],
        global_dates[:prefix_length].tolist(),
        settings,
        data_fingerprint="halted-action-context",
    )
    prefix_checkpoint = prefix["checkpoint"]
    assert isinstance(prefix_checkpoint, SimulationCheckpoint)
    if prefix_length == 3:
        assert prefix["equity"][-1]["total"] == pytest.approx(100_000.0)
        assert not prefix_checkpoint.positions["SH600000"].applied_corporate_actions
    restored = SimulationCheckpoint.from_dict(prefix_checkpoint.to_dict())
    resumed = service._simulate(
        [context, companion],
        global_dates.tolist(),
        settings,
        checkpoint=restored,
        data_fingerprint="halted-action-context",
    )

    equity = full["equity"]
    assert [row["total"] for row in equity] == pytest.approx([100_000.0] * len(global_dates))
    assert resumed["equity"] == full["equity"]
    assert resumed["trades"] == full["trades"]
    assert resumed["states"] == full["states"]
    final_position = full["checkpoint"].positions["SH600000"]
    assert final_position.size == pytest.approx(20_000.0)
    assert len(final_position.applied_corporate_actions) == 2
