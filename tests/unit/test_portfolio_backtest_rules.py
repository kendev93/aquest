from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pandas as pd
import pytest

from aquest.market_data.adjustment import CorporateAction, compute_factor_ratio
from aquest.market_data.models import StockRef
from aquest.portfolio_backtest.context import SortedDateIndex
from aquest.portfolio_backtest.models import (
    PortfolioBacktestConfig,
)
from aquest.portfolio_backtest.service import (
    PortfolioBacktestService,
    _StockSeries,
)
from aquest.portfolio_backtest.simulation import PortfolioSimulationMixin
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup
from tests.unit.portfolio_backtest_support import (
    BrokenAdapter,
    FakeAdapter,
    SparseAdapter,
    SpyIndicatorCache,
    StAdapter,
    StaggeredAdapter,
    _decision,
    _planning_report,
    config,
    stock_frame,
)


def test_portfolio_accepts_signed_indicator_thresholds() -> None:
    configured = config(
        formula_text="BUY:C>0; RANK:C; LEVEL:C-20;",
        ranking_value="custom.rank",
        sell_value="custom.level",
        sell_value_operator="lte",
        sell_value_threshold=-10.0,
        stop_loss_pct=None,
    )

    assert configured.sell_value_threshold == -10.0


def test_portfolio_supports_indicator_comparison_exit() -> None:
    service = PortfolioBacktestService(adapter=FakeAdapter())

    report = service.run(
        config(
            formula_text="BUY:C>0; RANK:C; FAST:C; SLOW:MA(C,2);",
            ranking_value="custom.rank",
            compare_left_value="custom.fast",
            compare_operator="lt",
            compare_right_value="custom.slow",
            stop_loss_pct=None,
        )
    )

    assert any(trade["direction"] == "SELL" for trade in report.trades)


def test_empty_portfolio_report_counts_failed_stocks_as_skipped() -> None:
    report = PortfolioBacktestService(adapter=BrokenAdapter()).run(config())

    assert report.total_candidates == 1
    assert report.processed == 0
    assert report.skipped == 1
    assert report.errors == 1


def test_portfolio_does_not_carry_an_unfilled_buy_into_a_later_bar() -> None:
    report = PortfolioBacktestService(adapter=SparseAdapter()).run(
        config(
            rebalance_frequency="monthly",
            max_positions=1,
            stop_loss_pct=None,
            take_profit_pct=0.5,
        )
    )

    assert report.trades == ()


def test_portfolio_holding_days_are_paired_per_stock() -> None:
    report = PortfolioBacktestService(adapter=StaggeredAdapter()).run(
        config(
            formula_text="BUY:C>0; RANK:C; LEVEL:C;",
            ranking_value="custom.rank",
            max_positions=2,
            stop_loss_pct=None,
            sell_value="custom.level",
            sell_value_operator="lte",
            sell_value_threshold=8.0,
        )
    )

    assert [(trade["code"], trade["direction"]) for trade in report.trades] == [
        ("600000", "BUY"),
        ("600001", "BUY"),
        ("600001", "SELL"),
    ]
    assert report.performance["avg_holding_days"] == 1.0


def test_portfolio_rejects_unknown_sell_comparison_operators() -> None:
    with pytest.raises(ValueError, match="指标阈值比较方式"):
        config(
            sell_value="custom.rank",
            sell_value_operator="unknown",
            sell_value_threshold=1.0,
        )

    with pytest.raises(ValueError, match="指标比较方式"):
        config(
            compare_left_value="custom.rank",
            compare_operator="unknown",
            compare_right_value="custom.rank",
        )


def test_portfolio_fitness_weight_uses_only_history_before_the_signal_date() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(
            fitness_rank_weight=0.5,
            fitness_min_trades=1,
            fitness_max_drawdown=1.0,
        )
    )

    first_event = report.ranking_events[0]
    assert first_event["date"] == "2024-01-01"
    assert first_event["candidates"]
    assert all(candidate["fitness_trades"] == 0 for candidate in first_event["candidates"])
    assert all("rank_score" in candidate for candidate in first_event["candidates"])


def test_zero_fitness_weight_leaves_ranking_untouched_and_unreported() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(config())

    assert report.fitness_rank_weight == 0.0
    for event in report.ranking_events:
        assert all("rank_score" not in candidate for candidate in event["candidates"])
        assert all("fitness_score" not in candidate for candidate in event["candidates"])


def test_fitness_weight_can_outweigh_the_plain_indicator_ranking() -> None:
    strong_indicator = (30.0, SimpleNamespace(symbol="SH600000"), _decision(0.0, 5))
    strong_fitness = (10.0, SimpleNamespace(symbol="SH600001"), _decision(100.0, 5))
    entries = [strong_indicator, strong_fitness]

    plain = PortfolioSimulationMixin._weighted_scores(
        entries, config(fitness_rank_weight=0.0, fitness_min_trades=5)
    )
    blended = PortfolioSimulationMixin._weighted_scores(
        entries, config(fitness_rank_weight=0.75, fitness_min_trades=5)
    )

    assert plain[0] > plain[1]
    assert blended[1] > blended[0]


def test_fitness_weight_fills_thin_history_with_the_pool_mean() -> None:
    fresh = (30.0, SimpleNamespace(symbol="SH600000"), _decision(0.0, 0))
    seasoned = (10.0, SimpleNamespace(symbol="SH600001"), _decision(100.0, 5))

    scores = PortfolioSimulationMixin._weighted_scores(
        [fresh, seasoned], config(fitness_rank_weight=0.5, fitness_min_trades=5)
    )

    assert scores[0] > scores[1]


def test_portfolio_uses_composable_buy_and_sell_rule_groups() -> None:
    service = PortfolioBacktestService(adapter=FakeAdapter())
    report = service.run(
        config(
            selected_signals=(),
            combine_mode="any",
            minimum_matches=None,
            buy_rule=RuleGroup(
                signals=("custom.buy",),
                conditions=(
                    ScreenCondition(
                        left_value="custom.rank",
                        operator="gte",
                        right_constant=10.0,
                    ),
                ),
                combine_mode="all",
            ),
            sell_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="custom.rank",
                        operator="gte",
                        right_constant=14.0,
                    ),
                )
            ),
            formula_text="BUY:C>0; RANK:C;",
            stop_loss_pct=None,
            take_profit_pct=None,
        )
    )

    assert any(trade["direction"] == "SELL" for trade in report.trades)


def test_portfolio_resolves_per_symbol_rules_risk_controls_and_priority() -> None:
    buy_up = RuleGroup(
        conditions=(ScreenCondition(left_value="custom.rank", operator="gt", right_constant=12),)
    )
    sell_up = RuleGroup(
        conditions=(ScreenCondition(left_value="custom.rank", operator="gt", right_constant=14),)
    )
    buy_down = RuleGroup(
        conditions=(ScreenCondition(left_value="custom.rank", operator="gte", right_constant=19),)
    )
    sell_down = RuleGroup(
        conditions=(ScreenCondition(left_value="custom.rank", operator="lt", right_constant=17),)
    )

    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(
            selected_signals=(),
            buy_rule=None,
            sell_rule=None,
            stop_loss_pct=None,
            max_positions=2,
            symbol_strategies={
                "SH600000": {"buy_rule": buy_up, "sell_rule": sell_up},
                "SH600001": {
                    "buy_rule": buy_down,
                    "sell_rule": sell_down,
                    "stop_loss_pct": 0.05,
                },
            },
            symbol_priority_scores={"SH600000": 2.0, "SH600001": 1.0},
        )
    )

    bought = {str(trade["code"]) for trade in report.trades if trade["direction"] == "BUY"}
    assert bought == {"600000", "600001"}
    assert any(
        trade.get("risk_trigger") == "stop_loss" and trade["code"] == "600001"
        for trade in report.trades
    )


def test_available_slot_uses_validation_priority_instead_of_cross_sectional_indicator() -> None:
    dates = np.asarray([20240101], dtype=np.int64)
    contexts = {
        f"SH{code}": _StockSeries(
            market="SH",
            code=code,
            instrument_type="stock",
            board="main",
            dates=dates,
            opens=np.asarray([10.0]),
            highs=np.asarray([10.5]),
            lows=np.asarray([9.5]),
            closes=np.asarray([10.0]),
            atrs=np.asarray([np.nan]),
            buy_mask=np.asarray([True]),
            sell_mask=np.asarray([False]),
            signals={},
            values={"custom.rank": np.asarray([cross_sectional_rank])},
            date_to_index={20240101: 0},
            data_fingerprint=code,
            priority_score=priority,
        )
        for code, cross_sectional_rank, priority in (
            ("600000", 1.0, 2.0),
            ("600001", 99.0, 1.0),
        )
    }

    pending, _event = PortfolioBacktestService(adapter=FakeAdapter())._select_candidates(
        20240101,
        positions={},
        pending_sells={},
        by_symbol=contexts,
        last_prices={},
        cash=10_000.0,
        total_value=10_000.0,
        config=config(max_positions=1),
        fitness_filter=None,
        cooldown_until={},
        date_index=0,
        include_event=False,
    )

    assert [item.symbol for item in pending] == ["SH600000"]


def test_portfolio_preloads_indicator_cache_in_bounded_chunks() -> None:
    cache = SpyIndicatorCache()
    service = PortfolioBacktestService(adapter=FakeAdapter(), indicator_cache=cache)
    config_with_rules = PortfolioBacktestConfig(
        vipdoc_path="/tmp/vipdoc",
        universe="all",
        selected_signals=(),
        combine_mode="all",
        minimum_matches=None,
        ranking_value="indicator_three.varo7",
        buy_rule=RuleGroup(
            conditions=(
                ScreenCondition(
                    left_value="indicator_three.var1",
                    operator="gt",
                    right_constant=8,
                ),
            )
        ),
        sell_rule=RuleGroup(
            conditions=(
                ScreenCondition(
                    left_value="indicator_three.var1",
                    operator="gt",
                    right_constant=90,
                ),
            )
        ),
        stop_loss_pct=None,
        take_profit_pct=None,
    )
    frames = {("SH", f"{600000 + index:06d}"): stock_frame([10, 11, 12]) for index in range(33)}

    service._preload_indicator_cache(frames, config_with_rules, None)

    assert [size for size, _ in cache.calls] == [32, 1]
    assert all(formulas == ("indicator_three",) for _, formulas in cache.calls)


def test_sorted_date_index_supports_mapping_lookup_without_a_python_date_dict() -> None:
    index = SortedDateIndex(np.asarray([20240101, 20240103, 20240105], dtype=np.int64))

    assert index.get(20240101) == 0
    assert index.get(20240105) == 2
    assert index.get(20240102) is None
    assert len(index) == 3


def test_codes_universe_limits_the_backtest_to_the_requested_symbols() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(universe="codes", codes=("SH:600000", "600002"), max_positions=1)
    )

    assert report.total_candidates == 2
    assert {trade["code"] for trade in report.trades} <= {"600000", "600002"}


def test_codes_universe_deduplicates_and_accepts_bare_codes() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(universe="codes", codes=("600000", "SH600000", "600000"), max_positions=1)
    )

    assert report.total_candidates == 1


def test_codes_universe_requires_at_least_one_code() -> None:
    with pytest.raises(ValueError, match="指定标的范围必须提供至少一个代码"):
        config(universe="codes", codes=())


def test_codes_are_rejected_outside_the_codes_universe() -> None:
    with pytest.raises(ValueError, match="只有指定标的范围才需要填写代码列表"):
        config(universe="all", codes=("600000",))


def test_codes_universe_reports_codes_that_never_reached_the_simulation() -> None:
    """点名指定的标的一个都不能悄悄丢掉。

    只有「一个都没找到」才报错的话，填 10 只实际跑 8 只时回测照样出报告，
    用户从结果里看不出样本少了。
    """

    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(universe="codes", codes=("600000", "600999"), max_positions=1)
    )

    assert report.total_candidates == 1
    assert report.missing_codes == ("SH600999",)
    assert report.filtered_codes == ()


def test_codes_universe_reports_codes_dropped_by_the_scope() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(universe="codes", codes=("600000",), boards=("star",), max_positions=1)
    )

    assert report.filtered_codes == ("SH600000",)
    assert report.missing_codes == ()


def test_exclude_st_leaves_the_pool_untouched_when_disabled() -> None:
    """开关默认关闭，老配置的回测结果不能悄悄变样。"""

    report = PortfolioBacktestService(adapter=StAdapter()).run(config(max_positions=2))

    assert report.total_candidates == 2
    assert report.excluded_st_count == 0
    assert report.excluded_st_codes == ()


def test_exclude_st_drops_risk_warning_symbols_from_the_pool() -> None:
    report = PortfolioBacktestService(adapter=StAdapter()).run(
        config(max_positions=2, exclude_st=True)
    )

    assert report.total_candidates == 1
    assert report.excluded_st_count == 1
    assert report.excluded_st_codes == ("SH600002",)
    assert {trade["code"] for trade in report.trades} == {"600000"}


def test_exclude_st_reports_the_dropped_codes_in_the_codes_universe() -> None:
    """点名指定的标的被剔除时必须说出来，不能只在候选数里少一只。"""

    report = PortfolioBacktestService(adapter=StAdapter()).run(
        config(universe="codes", codes=("600000", "600002"), max_positions=1, exclude_st=True)
    )

    assert report.total_candidates == 1
    assert report.excluded_st_codes == ("SH600002",)
    assert report.filtered_codes == ()


def test_unknown_codes_raise_a_readable_error() -> None:
    with pytest.raises(ValueError, match="找不到已导入的行情"):
        PortfolioBacktestService(adapter=FakeAdapter()).run(
            config(universe="codes", codes=("600999",))
        )


def test_fixed_position_mode_buys_a_constant_share_count() -> None:
    service = PortfolioBacktestService(adapter=FakeAdapter())

    fixed = service.run(
        config(
            universe="codes",
            codes=("600000",),
            max_positions=1,
            position_mode="fixed",
            fixed_size=200,
        )
    )
    scaled = service.run(
        config(universe="codes", codes=("600000",), max_positions=1, position_mode="full")
    )

    # 次日开盘价 11 元：等额模式按 10000 元预算买到 900 股（整手向下取整），固定模式仍只买 200 股。
    assert fixed.trades[0]["size"] == 200
    assert scaled.trades[0]["size"] == 900


def test_fixed_position_mode_requires_a_positive_size() -> None:
    with pytest.raises(ValueError, match="固定股数模式必须设置大于 0 的买入股数"):
        config(position_mode="fixed", fixed_size=None)


def test_next_plan_lists_the_orders_pending_for_the_next_session() -> None:
    """引擎是 T 日收盘判定、T+1 开盘撮合，所以收尾时还挂着的单就是明天的动作。"""

    plan = dict(_planning_report().next_plan)

    assert plan["as_of"] == "2024-01-06"
    assert plan["rebalance_due"] is True
    # 卖出量是持仓的实际股数，不是估算——它今天就已经确定了。
    sells = plan["sells"]
    assert sells and sells[0]["code"] == "600001"
    assert sells[0]["size"] == 2700.0
    assert sells[0]["signal_date"] == "2024-01-06"
    # 买入只有估算值：明天的开盘价今天还不存在，字段必须带 estimated_ 前缀，
    # 免得有人把它当实际成交。
    buys = plan["buys"]
    assert buys and buys[0]["code"] == "600000"
    assert buys[0]["estimated_size"] > 0
    assert buys[0]["estimated_cost"] > 0
    assert any("估算" in str(note) for note in plan["notes"])
    # 卖出回款要算进可用现金，否则会低估明天买得起多少。
    assert plan["estimated_cash_after_sells"] > plan["cash"]


def test_next_plan_withholds_buys_when_the_last_bar_is_not_a_rebalance_day() -> None:
    """月 / 周频策略在回测最后一棒也会选出候选（收尾的副产品），不能当成明日计划。

    ``_should_refresh`` 让最后一天恒为调仓日——否则回测收尾那天选不出票。这个
    副作用对回测无害（那些单没机会成交），但直接展示就等于每天给一份假计划。
    """

    plan = dict(_planning_report(rebalance_frequency="monthly").next_plan)

    assert plan["rebalance_due"] is False
    assert plan["buys"] == []
    assert any("不是调仓日" in str(note) for note in plan["notes"])
    # 卖出不受调仓频率影响：触发了就该卖。
    assert plan["sells"] or plan["holdings"]


def test_next_plan_prices_a_candidate_the_strategy_never_held() -> None:
    """买入候选按定义不在持仓里，估算价必须自己取末棒收盘。

    曾经从 ``last_prices`` 取价，而它只在遍历持仓时更新——从没买过的标的恒为 0，
    整笔单被 ``price <= 0`` 静默丢掉：候选明明上榜，计划里却空空如也。
    """

    # 600003 前五天最便宜（排名低、没被选中），最后一天暴涨到榜首，全程从未持有。
    adapter = FakeAdapter()
    adapter.frames["600003"] = stock_frame([1, 1, 1, 1, 1, 100])
    report = PortfolioBacktestService(adapter=adapter).run(
        config(
            formula_text="BUY:C>0; RANK:C; LEVEL:C;",
            ranking_value="custom.rank",
            sell_value="custom.level",
            sell_value_operator="gte",
            sell_value_threshold=14.0,
            stop_loss_pct=None,
            initial_cash=100_000.0,
            max_positions=1,
        )
    )
    plan = dict(report.next_plan)

    codes = {str(item["code"]) for item in plan["buys"]}
    assert "600003" in codes
    assert "600003" not in {str(h["code"]) for h in plan["holdings"]}
    buy = next(item for item in plan["buys"] if str(item["code"]) == "600003")
    assert float(buy["estimated_size"]) > 0
    assert float(buy["estimated_cost"]) > 0


def test_rebalance_due_compares_with_the_next_workday_not_the_next_calendar_day() -> None:
    """外推「下一个工作日」再比，否则周频永远拿不到计划、月频漏掉月末撞周末的月份。

    拿自然日 +1 比的话，周频只在 as_of 是周日时才判跨周，而 A 股没有周日交易；
    月频则会在月末落在周末时漏判（最后一根 bar 的次日仍在本月）。
    """

    due = PortfolioBacktestService(adapter=FakeAdapter())._rebalance_due

    # 2026-09-21 周一 … 2026-09-28 周一：只有周五（次日跨到下周）该给计划。
    assert due(20260921, "weekly") is False
    assert due(20260924, "weekly") is False
    assert due(20260925, "weekly") is True
    assert due(20260928, "weekly") is False
    # 2026-05-30 周六、31 周日：最后一个交易日是 29 日周五，真实次日已跨月。
    assert due(20260529, "monthly") is True
    # 月中的日子不该被判成调仓日。
    assert due(20260515, "monthly") is False
    assert due(20240106, "monthly") is False
    # daily 每天都调仓。
    assert due(20260515, "daily") is True


def test_portfolio_benchmark_credits_cash_dividends() -> None:
    """组合基准必须是分红再投资口径：现金分红不能凭空蒸发。

    这段行情除权后价格稳定在 19.5：raw 看是 20 → 19.5（-2.5%），可持有者手上多出
    0.5 元现金，真实收益是 0%。基准若用不复权价，-2.5% 这个数会被当成"这类股票的
    自然损耗"，策略只要不那么亏就算跑赢——超额收益系统性虚高。
    """

    before, cash_per_share = 20.0, 0.5
    after = before - cash_per_share
    ex_index = 30
    dates = pd.date_range("2024-01-02", periods=50, freq="B")
    close = np.where(np.arange(50) < ex_index, before, after)
    frame = pd.DataFrame(
        {
            "date": dates,
            "open": close,
            "high": close + 0.02,
            "low": close - 0.02,
            "close": close,
            "volume": np.full(50, 100_000.0),
            "amount": close * 100_000.0,
        }
    )
    actions = (
        CorporateAction(
            market="SH",
            code="600000",
            ex_date=dates[ex_index].date(),
            share_ratio=0.0,
            cash_per_share=cash_per_share,
            factor_ratio=compute_factor_ratio(
                prev_close=before,
                share_ratio=0.0,
                cash_per_share=cash_per_share,
            ),
            action_type="dividend",
        ),
    )

    class DividendAdapter(FakeAdapter):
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
        # 只为满足"至少一个卖出规则"的校验，这段行情里不会触发。
        take_profit_pct=10.0,
    )

    report = PortfolioBacktestService(adapter=DividendAdapter()).run(settings)

    assert report.benchmark is not None
    performance = cast("Mapping[str, object]", report.benchmark["performance"])
    # 不复权口径会是 (19.5 / 20) - 1 = -2.5%。
    assert float(cast("float", performance["total_return"])) == pytest.approx(0.0, abs=1e-9)
