from __future__ import annotations

import pytest

from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.strategy_pool.simulation_orders import (
    execute_orders,
    month_position_rule,
    month_reentry_pending,
)


def _config() -> PortfolioBacktestConfig:
    return PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=("SH:600000", "SH:600001"),
        selected_signals=("technical.macd",),
        combine_mode="all",
        minimum_matches=None,
        ranking_value="price.close",
        stop_loss_pct=0.2,
    )


def _state() -> dict[str, object]:
    return {
        "cash": 5_000.0,
        "started": True,
        "cooldown": {},
        "trades": [],
        "pending": {},
        "positions": {
            "SH600000": {
                "market": "SH",
                "code": "600000",
                "name": "浦发银行",
                "size": 1_000,
                "cost": 8_000.0,
                "mark": 10.0,
                "entry_price": 8.0,
                "highest_price": 10.0,
                "tracking_version_id": "A",
            }
        },
    }


def test_month_position_rule_reads_empty_and_reduced_months() -> None:
    config = {"empty_months": [1, 4, 12], "reduced_months": [7], "reduced_position_pct": 40}

    assert month_position_rule(config, "2026-04-01") == (0.0, "月份空仓")
    assert month_position_rule(config, "2026-07-15") == (0.4, "月份降仓")
    assert month_position_rule(config, "2026-06-01") == (1.0, None)
    # 非法配置项忽略，降仓比例回退默认 50%。
    assert month_position_rule({"empty_months": ["x", 13, 1]}, "2026-01-05") == (
        0.0,
        "月份空仓",
    )
    bad_config = {"reduced_months": [3], "reduced_position_pct": "oops"}
    assert month_position_rule(bad_config, "2026-03-01") == (0.5, "月份降仓")


def test_execute_orders_empty_month_liquidates_and_skips_buys() -> None:
    state = _state()
    config = _config()
    buys = [
        {"market": "SH", "code": "600001", "name": "邯郸钢铁", "tracking_version_id": "B"},
    ]

    execute_orders(
        state,
        buys,
        "2026-03-31",
        "2026-04-01",
        lambda _symbol: (10.0, 10.0),
        lambda _row: config,
        slots=2,
        exposure_scale=0.0,
        exposure_reason="月份空仓",
    )

    assert state["positions"] == {}
    assert state["trades"] == [
        {
            "symbol": "SH600000",
            "name": "浦发银行",
            "date": "2026-04-01",
            "signal_date": "2026-03-31",
            "direction": "SELL",
            "price": 10.0,
            "size": 1_000,
            "reason": "月份空仓",
            "pnl": 2_000.0,
            "version_id": "A",
        }
    ]
    assert state["cash"] == 15_000.0


def test_execute_orders_reduced_month_trims_position_to_scaled_target() -> None:
    state = _state()
    config = _config()
    # 总权益 15,000，2 个仓位 × 50% 降仓 ⇒ 单仓目标 3,750，卖 600 股后剩 400 股。
    execute_orders(
        state,
        [],
        "2026-07-01",
        "2026-07-02",
        lambda _symbol: (10.0, 10.0),
        lambda _row: config,
        slots=2,
        exposure_scale=0.5,
        exposure_reason="月份降仓",
    )

    position = state["positions"]["SH600000"]
    assert position["size"] == 400
    trade = state["trades"][0]
    assert trade["reason"] == "月份降仓"
    assert trade["size"] == 600
    assert state["cash"] == 11_000.0


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"empty_months": [0]}, "月份必须在 1–12 之间"),
        ({"reduced_months": [13]}, "月份必须在 1–12 之间"),
        ({"empty_months": [4], "reduced_months": [4]}, "空仓月份与降仓月份不能重叠"),
    ],
)
def test_simulation_create_validates_month_rules(payload: dict[str, object], message: str) -> None:
    from aquest.web.routers.pool_simulations import SimulationCreate

    base: dict[str, object] = {
        "name": "测试盘",
        "objective": "annual_return",
        "ranking": "composite",
        "start_date": "2026-01-05",
        **payload,
    }
    with pytest.raises(ValueError, match=message):
        SimulationCreate.model_validate(base)


def test_simulation_create_normalizes_month_rules() -> None:
    from aquest.web.routers.pool_simulations import SimulationCreate

    payload = SimulationCreate.model_validate(
        {
            "name": "测试盘",
            "objective": "annual_return",
            "ranking": "composite",
            "start_date": "2026-01-05",
            "empty_months": [12, 1, 1],
            "reduced_months": [7, 4],
            "reduced_position_pct": 40,
        }
    )

    assert payload.empty_months == [1, 12]
    assert payload.reduced_months == [4, 7]
    assert payload.reduced_position_pct == 40


@pytest.mark.parametrize("legacy", [False, True])
def test_can_buy_again_after_leaving_an_empty_month(legacy: bool) -> None:
    state = _state()
    config = _config()
    month_config = {"empty_months": [4]}

    def quote(_symbol):
        return (10.0, 10.0)

    def version(_row):
        return config

    execute_orders(state, [], "2026-03-31", "2026-04-01", quote, version, slots=2, exposure_scale=0)
    if legacy:
        state.pop("month_reentry_pending")
    assert month_reentry_pending(state, month_config)
    execute_orders(
        state,
        [],
        "2026-04-30",
        "2026-05-06",
        quote,
        version,
        slots=2,
        reentry_pending=month_reentry_pending(state, month_config),
    )
    assert month_reentry_pending(state, month_config)
    buy = {"market": "SH", "code": "600001", "tracking_version_id": "B"}
    execute_orders(
        state,
        [buy],
        "2026-05-06",
        "2026-05-07",
        quote,
        version,
        slots=2,
        reentry_pending=month_reentry_pending(state, month_config),
    )
    assert "SH600001" in state["positions"]
    assert not month_reentry_pending(state, month_config)
