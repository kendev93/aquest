from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from aquest.backtest.performance import PerformanceAnalyzer


def _analyzer(pnl: list[float]) -> PerformanceAnalyzer:
    equity = pd.DataFrame({"total": [100.0, 110.0, 120.0, 130.0]})
    trades = pd.DataFrame(
        {
            "direction": ["SELL"] * len(pnl),
            "pnl": pnl,
            "cost_basis": [1_000.0] * len(pnl),
        }
    )
    return PerformanceAnalyzer(equity, trades)


def test_win_rate_excludes_break_even_trades_from_denominator() -> None:
    metrics = _analyzer([10.0, -5.0, 0.0]).compute()

    assert metrics["win_trades"] == 1.0
    assert metrics["lose_trades"] == 1.0
    assert metrics["total_trades"] == 3.0
    # 保本单既不进分子也不进分母。只修 losses = pnl < 0 而分母仍用全部平仓单的话，
    # 保本单只占分母，照样压低胜率，且 win_trades + lose_trades 与分母对不上账。
    assert metrics["win_rate"] == 0.5


def test_win_rate_is_zero_when_no_trade_is_decided() -> None:
    assert _analyzer([0.0, 0.0]).compute()["win_rate"] == 0.0


def test_win_rate_counts_every_decided_trade() -> None:
    assert _analyzer([10.0, 20.0, -5.0]).compute()["win_rate"] == 2 / 3


def test_annual_return_is_none_for_short_samples() -> None:
    """3 个收益点按 252 次幂年化会给出天文数字，宁可不给。"""

    metrics = _analyzer([10.0, -5.0, 0.0]).compute()

    assert metrics["annual_return"] is None
    # 其它指标照常输出，不能因为一个字段缺失就把整份报告变成空。
    assert metrics["total_return"] == pytest.approx(0.3)


def test_annual_return_is_reported_after_enough_samples() -> None:
    equity = pd.DataFrame({"total": [100.0 * (1.001**index) for index in range(25)]})
    metrics = PerformanceAnalyzer(equity, pd.DataFrame()).compute()

    assert isinstance(metrics["annual_return"], float)
    assert metrics["annual_return"] > 0


def test_zero_downside_and_drawdown_use_none_instead_of_sentinel() -> None:
    """没有下行波动/回撤时比率无穷大；999 会被当成真实数值参与比较。"""

    equity = pd.DataFrame({"total": [100.0 * (1.001**index) for index in range(25)]})
    metrics = PerformanceAnalyzer(equity, pd.DataFrame()).compute()

    assert metrics["sortino"] is None
    assert metrics["calmar"] is None


def test_holding_days_reports_both_calendar_and_trading_days() -> None:
    dates = pd.bdate_range("2024-01-01", periods=30)
    equity = pd.DataFrame({"date": dates, "total": np.linspace(100.0, 130.0, 30)})
    trades = pd.DataFrame(
        [
            {
                "datetime": dates[0],
                "market": "SH",
                "code": "600000",
                "direction": "BUY",
                "size": 100.0,
            },
            {
                "datetime": dates[10],
                "market": "SH",
                "code": "600000",
                "direction": "SELL",
                "size": 100.0,
            },
        ]
    )

    metrics = PerformanceAnalyzer(equity, trades).compute()

    assert metrics["avg_holding_days"] == pytest.approx((dates[10] - dates[0]).days)
    assert metrics["avg_holding_calendar_days"] == metrics["avg_holding_days"]
    assert metrics["avg_holding_trading_days"] == 10


def test_trading_holding_days_is_none_without_a_calendar() -> None:
    equity = pd.DataFrame({"total": np.linspace(100.0, 130.0, 30)})
    trades = pd.DataFrame(
        [
            {
                "datetime": "2024-01-02",
                "market": "SH",
                "code": "600000",
                "direction": "BUY",
                "size": 100.0,
            },
            {
                "datetime": "2024-01-16",
                "market": "SH",
                "code": "600000",
                "direction": "SELL",
                "size": 100.0,
            },
        ]
    )

    metrics = PerformanceAnalyzer(equity, trades).compute()

    assert metrics["avg_holding_days"] == 14
    assert metrics["avg_holding_trading_days"] is None


def test_holding_days_keep_fifo_and_rejected_trades_with_nullable_columns() -> None:
    trades = pd.DataFrame(
        {
            "datetime": ["20240101", "20240102", "20240105", "20240108"],
            "direction": ["BUY", "SELL", "BUY", "SELL"],
            "size": pd.array([100, 100, 50, 130], dtype="Int64"),
            "rejected": pd.array([False, True, False, False], dtype="boolean"),
        }
    )
    equity = pd.DataFrame({"total": [1000.0, 1001.0, 1002.0]})

    metrics = PerformanceAnalyzer(equity, trades).compute()

    assert metrics["avg_holding_days"] == (100 * 7 + 30 * 3) / 130
    assert metrics["avg_holding_trading_days"] is None
    assert metrics["rejected_trades"] == 1.0
