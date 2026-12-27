from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from aquest.market_data.adjustment import CorporateAction
from aquest.market_data.models import StockRef
from aquest.portfolio_backtest.service import (
    PortfolioBacktestService,
    SimulationCheckpoint,
    _StockSeries,
)
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup
from tests.unit.portfolio_backtest_support import (
    FakeAdapter,
    config,
)


@pytest.mark.parametrize(
    ("max_hold_days", "expected_sell_date"),
    [(1, "2024-01-07"), (2, "2024-01-09")],
)
def test_max_hold_days_counts_only_the_held_stock_bars(
    max_hold_days: int,
    expected_sell_date: str,
) -> None:
    global_dates = np.asarray(
        [
            20240101,
            20240102,
            20240103,
            20240104,
            20240105,
            20240106,
            20240107,
            20240108,
            20240109,
            20240110,
            20240111,
            20240112,
        ],
        dtype=np.int64,
    )
    target_dates = np.asarray([20240103, 20240104, 20240107, 20240109, 20240112], dtype=np.int64)

    def context(
        code: str,
        dates: np.ndarray,
        prices: np.ndarray,
        buy_mask: np.ndarray,
    ) -> _StockSeries:
        return _StockSeries(
            market="SH",
            code=code,
            instrument_type="stock",
            board="main",
            dates=dates,
            opens=prices.copy(),
            highs=prices.copy(),
            lows=prices.copy(),
            closes=prices.copy(),
            atrs=np.full(len(dates), np.nan),
            buy_mask=buy_mask,
            sell_mask=np.zeros(len(dates), dtype=bool),
            signals={},
            values={"price.close": prices},
            date_to_index={int(value): index for index, value in enumerate(dates)},
            data_fingerprint=f"{code}-bars",
        )

    target = context(
        "600000",
        target_dates,
        np.full(len(target_dates), 20.0),
        np.asarray([True, False, False, False, False]),
    )
    companion = context(
        "600001",
        global_dates,
        np.full(len(global_dates), 10.0),
        np.zeros(len(global_dates), dtype=bool),
    )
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
        initial_cash=100_000.0,
        commission=0.0,
        min_commission=0.0,
        stamp_tax=0.0,
        slippage=0.0,
        max_positions=1,
        max_hold_days=max_hold_days,
        ranking_value="price.close",
        stop_loss_pct=None,
        take_profit_pct=10.0,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 12),
    )

    report = PortfolioBacktestService().run_prepared_contexts(settings, [target, companion])
    trades = list(report.trades)

    assert [trade["direction"] for trade in trades] == ["BUY", "SELL"]
    assert trades[0]["date"] == "2024-01-04"
    assert trades[1]["date"] == expected_sell_date
    assert trades[1]["reason"] == "持有到期"


def test_corporate_actions_before_entry_and_simulation_start_are_ignored() -> None:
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
        date_to_index={int(value): index for index, value in enumerate(dates)},
        data_fingerprint="pre-entry-action-context",
    )
    action = CorporateAction(
        market="SH",
        code="600000",
        ex_date=date(2024, 1, 1),
        share_ratio=1.0,
        cash_per_share=0.0,
        factor_ratio=2.0,
        action_type="stock_dividend",
    )

    class ActionReader:
        def read_corporate_actions(self, ref: StockRef):
            return (action,)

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
        initial_cash=100_000.0,
        max_positions=1,
        ranking_value="price.close",
        stop_loss_pct=None,
        take_profit_pct=10.0,
        start_date=date(2024, 1, 2),
        end_date=date(2024, 1, 4),
    )

    result = service._simulate([context], dates.tolist(), settings)

    assert [row["total"] for row in result["equity"]] == pytest.approx([100_000.0] * 3)
    assert result["checkpoint"].positions["SH600000"].entry_date == 20240103
    assert not result["checkpoint"].positions["SH600000"].applied_corporate_actions


def test_indicators_stay_below_threshold_without_corporate_actions() -> None:
    """对照：同一段行情没有事件时，指标就是 raw 口径，一笔都不该做。"""

    dates = pd.date_range("2024-01-02", periods=60, freq="B")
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

    class PlainAdapter(FakeAdapter):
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

    report = PortfolioBacktestService(adapter=PlainAdapter()).run(
        config(
            formula_text="BUY:C>16; RANK:C;",
            max_positions=1,
            initial_cash=100_000.0,
            start_date=dates[0].date(),
            end_date=dates[-1].date(),
            stop_loss_pct=None,
            take_profit_pct=10.0,
        )
    )

    assert not report.trades


def test_portfolio_fills_a_vacated_slot_by_rank_after_stop_loss() -> None:
    service = PortfolioBacktestService(adapter=FakeAdapter())

    report = service.run(config())

    assert report.total_candidates == 3
    assert report.processed == 3
    assert [trade["direction"] for trade in report.trades] == [
        "BUY",
        "BUY",
        "SELL",
        "BUY",
    ]
    assert [(trade["code"], trade["date"]) for trade in report.trades] == [
        ("600001", "2024-01-02"),
        ("600000", "2024-01-02"),
        ("600001", "2024-01-04"),
        ("600002", "2024-01-04"),
    ]
    # 600001 在第 3 根收盘碰到止损线，但成交与规则卖出一样落在第 4 根开盘；
    # 槽位也直到那一刻才腾出来，所以替补 600002 与原口径同日买入却晚一根成交。
    sell = report.trades[2]
    assert sell["signal_date"] == "2024-01-03"
    assert sell["risk_trigger"] == "stop_loss"
    assert sell["reason"] == "止损"
    assert report.trades[3]["signal_date"] == "2024-01-03"
    assert report.trades[0]["name"] == "测试600001"
    assert {holding["code"] for holding in report.states[-1]["holdings"]} == {"600000", "600002"}
    assert {holding["name"] for holding in report.states[-1]["holdings"]} == {
        "测试600000",
        "测试600002",
    }
    assert report.states[-1]["positions_count"] == 2
    assert report.performance["end_value"] == 12_400.0
    json.dumps(report.to_dict(), ensure_ascii=False)


def test_daily_candidate_scan_is_independent_of_rebalance_day_and_reports_cross_values() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(
            formula_text="BUY:C>0; RANK:C;",
            selected_signals=(),
            ranking_value="custom.rank",
            rebalance_frequency="monthly",
            buy_rule=RuleGroup(
                signals=("custom.buy",),
                conditions=(
                    ScreenCondition(
                        left_value="custom.rank",
                        operator="cross_up",
                        right_constant=14.0,
                    ),
                ),
            ),
            sell_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="custom.rank",
                        operator="cross_down",
                        right_constant=0.0,
                    ),
                ),
            ),
            stop_loss_pct=None,
        )
    )

    scan = report.today_candidates

    assert scan["as_of"] == "2024-01-06"
    assert scan["total"] == 1
    assert [candidate["code"] for candidate in scan["rows"]] == ["600000"]
    candidate = scan["rows"][0]
    assert candidate["rank"] == 1
    assert candidate["score"] == 15.0
    assert candidate["buy_signal"]["matched"] is True
    condition = candidate["buy_conditions"][0]
    assert condition["operator"] == "cross_up"
    assert condition["previous_left_value"] == 14.0
    assert condition["current_left_value"] == 15.0
    assert condition["matched"] is True
    assert report.next_plan["rebalance_due"] is False
    assert report.next_plan["buys"] == []


def test_candidate_scan_limits_rows_but_keeps_the_full_match_count() -> None:
    dates = np.asarray([20240101, 20240102], dtype=np.int64)
    contexts = [
        _StockSeries(
            market="SH",
            code=f"{index:06d}",
            instrument_type="stock",
            board="main",
            dates=dates,
            opens=np.asarray([10.0, 10.0]),
            highs=np.asarray([10.0, 10.0]),
            lows=np.asarray([10.0, 10.0]),
            closes=np.asarray([10.0, 10.0]),
            atrs=np.asarray([np.nan, np.nan]),
            buy_mask=np.asarray([True, True]),
            sell_mask=np.asarray([False, False]),
            signals={"indicator_one.main_force_entry": np.asarray([True, True])},
            values={"indicator_one.var3": np.asarray([float(index), float(index)])},
            date_to_index={20240101: 0, 20240102: 1},
            data_fingerprint=f"fingerprint-{index}",
        )
        for index in range(25)
    ]

    report = PortfolioBacktestService().run_prepared_contexts(
        config(
            formula_text=None,
            selected_signals=("indicator_one.main_force_entry",),
            sell_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="indicator_one.var3", operator="gt", right_constant=100.0
                    ),
                )
            ),
            ranking_value="indicator_one.var3",
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 2),
            initial_cash=100_000.0,
        ),
        contexts,
    )

    scan = report.today_candidates
    assert scan["total"] == 25
    assert len(scan["rows"]) == 20
    assert [candidate["rank"] for candidate in scan["rows"]] == list(range(1, 21))
    assert scan["rows"][0]["code"] == "000024"
    assert scan["rows"][-1]["code"] == "000005"


def test_current_state_shows_sell_indicator_values_for_a_held_position() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(
            universe="codes",
            codes=("SH600001",),
            max_positions=1,
            sell_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="custom.rank",
                        operator="eq",
                        right_constant=15.0,
                    ),
                ),
            ),
            stop_loss_pct=None,
        )
    )

    state = report.current_state
    assert state is not None
    assert state["positions_count"] == 1
    holding = state["holdings"][0]
    assert holding["code"] == "600001"
    assert holding["latest_price"] == 15.0
    assert holding["entry_date"] == "2024-01-02"
    assert holding["market_value"] == holding["size"] * 15.0
    assert holding["sell_signal"]["matched"] is True
    condition = holding["sell_signal"]["conditions"][0]
    assert condition["current_left_value"] == 15.0
    assert condition["threshold"] == 15.0


def test_portfolio_uses_all_local_dates_when_date_window_is_blank() -> None:
    report = PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(start_date=None, end_date=None)
    )

    assert report.bars == 6
    assert report.start_date == "2024-01-01"
    assert report.end_date == "2024-01-06"


def test_prepared_backtest_skips_simulation_when_no_candidate_can_be_bought(monkeypatch) -> None:
    context = _StockSeries(
        market="SH",
        code="600000",
        instrument_type="stock",
        board="main",
        dates=np.asarray([20240101, 20240102, 20240103], dtype=np.int64),
        opens=np.asarray([10.0, 10.0, 10.0]),
        highs=np.asarray([10.0, 10.0, 10.0]),
        lows=np.asarray([10.0, 10.0, 10.0]),
        closes=np.asarray([10.0, 10.0, 10.0]),
        atrs=np.asarray([np.nan, np.nan, np.nan]),
        buy_mask=np.asarray([False, False, False]),
        sell_mask=np.asarray([False, False, False]),
        signals={},
        values={"technical.ma5": np.asarray([10.0, 10.0, 10.0])},
        date_to_index={20240101: 0, 20240102: 1, 20240103: 2},
        data_fingerprint="fingerprint",
    )
    service = PortfolioBacktestService()
    monkeypatch.setattr(
        service,
        "_simulate",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("simulation should skip")),
    )

    report = service.run_prepared_contexts(
        config(
            formula_text=None,
            selected_signals=(),
            buy_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="technical.ma5",
                        operator="gt",
                        right_constant=100.0,
                    ),
                ),
            ),
            ranking_value="technical.ma5",
            sell_rule=RuleGroup(
                conditions=(
                    ScreenCondition(
                        left_value="technical.ma5",
                        operator="lt",
                        right_constant=1.0,
                    ),
                ),
            ),
            start_date=date(2024, 1, 1),
            end_date=date(2024, 1, 3),
        ),
        [context],
        include_details=True,
    )

    assert report.performance["total_return"] == 0.0
    assert report.trades == ()
    assert report.diagnostic == "预检无可交易候选"
    assert report.current_state == {
        "as_of": "2024-01-03",
        "available": True,
        "equity": 10_000.0,
        "total_asset": 10_000.0,
        "cash": 10_000.0,
        "position_value": 0.0,
        "positions_count": 0,
        "holdings": [],
    }
    assert report.today_candidates["total"] == 0
    assert report.today_candidates["rows"] == []


def test_simulation_checkpoint_continuation_matches_full_run() -> None:
    dates = np.asarray([20240101, 20240102, 20240103, 20240104, 20240105, 20240106], dtype=np.int64)
    context = _StockSeries(
        market="SH",
        code="600000",
        instrument_type="stock",
        board="main",
        dates=dates,
        opens=np.asarray([10.0, 10.0, 10.5, 11.0, 11.5, 12.0]),
        highs=np.asarray([10.0, 10.2, 10.7, 11.2, 11.7, 12.2]),
        lows=np.asarray([9.8, 9.9, 10.2, 10.7, 11.2, 11.7]),
        closes=np.asarray([10.0, 10.5, 11.0, 11.5, 12.0, 12.5]),
        atrs=np.full(6, np.nan),
        buy_mask=np.asarray([True, True, True, True, True, True]),
        sell_mask=np.asarray([False, False, False, False, False, False]),
        signals={},
        values={"technical.ma5": np.asarray([10.0, 10.5, 11.0, 11.5, 12.0, 12.5])},
        date_to_index={int(value): index for index, value in enumerate(dates)},
        data_fingerprint="fingerprint",
    )
    service = PortfolioBacktestService()
    simulation_config = config(
        formula_text=None,
        selected_signals=(),
        buy_rule=RuleGroup(
            conditions=(
                ScreenCondition(
                    left_value="technical.ma5",
                    operator="gt",
                    right_constant=1.0,
                ),
            ),
        ),
        ranking_value="technical.ma5",
        sell_rule=RuleGroup(
            conditions=(
                ScreenCondition(
                    left_value="technical.ma5",
                    operator="lt",
                    right_constant=0.0,
                ),
            ),
        ),
        stop_loss_pct=None,
        trailing_stop_pct=0.05,
        trailing_stop_cooldown_days=2,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 1, 6),
    )

    full = service._simulate([context], dates.tolist(), simulation_config)
    prefix = service._simulate([context], dates[:3].tolist(), simulation_config)
    checkpoint = prefix["checkpoint"]
    assert isinstance(checkpoint, SimulationCheckpoint)
    restored = SimulationCheckpoint.from_dict(checkpoint.to_dict())
    resumed = service._simulate([context], dates.tolist(), simulation_config, checkpoint=restored)

    assert resumed["equity"] == full["equity"]
    assert resumed["trades"] == full["trades"]
    assert resumed["states"] == full["states"]
    assert resumed["ranking_events"] == full["ranking_events"]
    assert resumed["cash"] == full["cash"]
    json.dumps(restored.to_dict(), ensure_ascii=False)


def test_portfolio_supports_indicator_threshold_exit() -> None:
    service = PortfolioBacktestService(adapter=FakeAdapter())

    report = service.run(
        config(
            formula_text="BUY:C>0; RANK:C; LEVEL:C;",
            ranking_value="custom.rank",
            sell_value="custom.level",
            sell_value_operator="gte",
            sell_value_threshold=14.0,
            stop_loss_pct=None,
        )
    )

    assert any(
        trade["direction"] == "SELL" and trade["code"] == "600000" for trade in report.trades
    )
