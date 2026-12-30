from __future__ import annotations

from datetime import date

import pytest

from scripts.rank_seasonality import (
    DEFAULT_SKIP_SETS,
    RANKING_ORDER,
    MonthStat,
    RotationResult,
    SkipResult,
    StrategySpec,
    _parse_limits,
    _parse_rankings,
    _parse_skip_sets,
    max_drawdown,
    month_end_values,
    monthly_returns,
    rank_strategies,
    render_report,
    skip_month_performance,
    summarize_months,
)


def _spec(symbol: str, **metrics: float) -> StrategySpec:
    return StrategySpec(
        market=symbol[:2],
        code=symbol[2:],
        symbol=symbol,
        closed_trades=30,
        metrics={
            "annual_return": metrics["annual_return"],
            "sharpe": metrics["sharpe"],
            "win_rate": metrics["win_rate"],
            "payoff_ratio": metrics["payoff_ratio"],
        },
        strategy={},
    )


def test_month_end_values_and_monthly_returns_cross_year() -> None:
    values = month_end_values(
        [
            {"date": "2020-12-31", "total": 100.0},
            {"date": "2021-01-15", "total": 105.0},
            {"date": "2021-01-29", "total": 110.0},
            {"date": "2021-02-26", "total": 99.0},
            {"date": "2021-03-01", "total": "bad"},
        ]
    )

    assert values == {(2020, 12): 100.0, (2021, 1): 110.0, (2021, 2): 99.0}
    returns = monthly_returns(values)
    assert returns[1] == [pytest.approx(0.10)]
    assert returns[2] == [pytest.approx(-0.10)]

    stats = summarize_months({1: [0.10, -0.02], 2: [0.10, 0.10, 0.10]})
    assert stats[0] == MonthStat(
        month=1, samples=2, mean=0.04, median=0.04, win_rate=0.5, worst=-0.02
    )
    assert stats[1].win_rate == 1.0
    assert stats[1].samples == 3


def test_skip_month_performance_skips_negative_month() -> None:
    values = {(2020, 1): 100.0, (2020, 2): 110.0, (2020, 3): 99.0}

    total, annual, drawdown = skip_month_performance(values, set())
    assert total == pytest.approx(-0.01)
    # 只有 3 个月末点，折算年数按 len(keys) / 12 = 0.25 年。
    assert annual == pytest.approx(0.99**4 - 1)
    assert drawdown == pytest.approx(0.10)
    assert max_drawdown([100.0, 120.0, 90.0]) == pytest.approx(0.25)

    total, annual, drawdown = skip_month_performance(values, {3})
    assert total == pytest.approx(0.10)
    assert annual == pytest.approx(1.1**4 - 1)
    assert drawdown == pytest.approx(0.0)


def test_rank_strategies_supports_single_metric_and_composite() -> None:
    specs = [
        _spec("SH600001", annual_return=1.0, sharpe=1.0, win_rate=0.5, payoff_ratio=1.0),
        _spec("SH600002", annual_return=2.0, sharpe=0.5, win_rate=0.8, payoff_ratio=2.0),
        _spec("SH600003", annual_return=1.5, sharpe=1.5, win_rate=0.7, payoff_ratio=3.0),
    ]

    annual = rank_strategies(specs, "annual_return", 2)
    assert [spec.symbol for spec, _ in annual] == ["SH600002", "SH600003"]

    composite = rank_strategies(specs, "composite", 3)
    assert [spec.symbol for spec, _ in composite] == ["SH600003", "SH600002", "SH600001"]
    with pytest.raises(ValueError, match="未知榜单"):
        rank_strategies(specs, "unknown", 1)


def test_parse_helpers_validate_cli_values() -> None:
    assert _parse_rankings("all") == RANKING_ORDER
    assert _parse_rankings("composite, win_rate") == ("composite", "win_rate")
    assert _parse_limits("all") == (100, 200, 500, 1000)
    assert _parse_limits("100, 500") == (100, 500)
    assert _parse_skip_sets(None) == DEFAULT_SKIP_SETS
    assert _parse_skip_sets("1+4+12, 7") == ((1, 4, 12), (7,))
    with pytest.raises(ValueError, match="未知榜单"):
        _parse_rankings("bad")
    with pytest.raises(ValueError, match="月份"):
        _parse_skip_sets("13")
    with pytest.raises(ValueError, match="策略数量"):
        _parse_limits("0")


def test_render_report_contains_overview_and_tables() -> None:
    result = RotationResult(
        ranking="composite",
        limit=100,
        top_n=5,
        start=date(2015, 1, 1),
        latest=date(2026, 12, 29),
        performance={"annual_return": 0.5, "max_drawdown": -0.3, "sharpe": 1.6},
        month_stats=(
            MonthStat(month=4, samples=12, mean=0.01, median=0.0, win_rate=0.5, worst=-0.1),
            MonthStat(month=12, samples=12, mean=-0.02, median=-0.03, win_rate=0.4, worst=-0.1),
        ),
        skip_results=(
            SkipResult(
                months=(), label="基准", total_return=1.0, annual_return=0.5, max_drawdown=-0.3
            ),
            SkipResult(
                months=(1, 4, 12),
                label="1+4+12月空仓",
                total_return=1.1,
                annual_return=0.52,
                max_drawdown=-0.2,
            ),
        ),
        sample_months=144,
    )

    text = render_report([result])

    assert "榜单季节效应回放总览" in text
    assert "综合榜" in text
    assert "12月均值" in text
    assert "1+4+12月空仓" in text
    assert "有效月末 144 个" in text
