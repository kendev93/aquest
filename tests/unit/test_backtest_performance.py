from __future__ import annotations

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
