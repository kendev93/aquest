"""Shared fakes and fixtures for portfolio backtest tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from aquest.market_data.models import StockRef
from aquest.portfolio_backtest.models import (
    PortfolioBacktestConfig,
    PortfolioBacktestReport,
)
from aquest.portfolio_backtest.service import (
    PortfolioBacktestService,
)
from aquest.strategy_fitness.rolling import RollingFitnessDecision


def stock_frame(close: list[float]) -> pd.DataFrame:
    values = np.asarray(close, dtype=float)
    return pd.DataFrame(
        {
            "date": pd.date_range("2024-01-01", periods=len(values), freq="D"),
            "open": values,
            "high": values + 0.5,
            "low": values - 0.5,
            "close": values,
            "volume": np.full(len(values), 100_000.0),
            "amount": values * 100_000.0,
        }
    )


class FakeAdapter:
    def __init__(self) -> None:
        self.frames = {
            "600000": stock_frame([10, 11, 12, 13, 14, 15]),
            "600001": stock_frame([20, 19, 18, 17, 16, 15]),
            "600002": stock_frame([5, 6, 7, 8, 9, 10]),
        }

    def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
        return [
            StockRef(
                market="SH",
                code=code,
                name=f"测试{code}",
                path=Path(vipdoc_path) / f"sh{code}.day",
            )
            for code in self.frames
        ]

    def stock_ref(self, vipdoc_path, market, code):
        normalized = code.strip()
        if normalized not in self.frames or market != "SH":
            raise ValueError(f"找不到已导入的行情: {market} {normalized}")
        return StockRef(
            market=market,
            code=normalized,
            name=f"测试{normalized}",
            path=Path(vipdoc_path) / f"sh{normalized}.day",
        )

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        return self.frames[ref.code].copy(deep=True)


class BrokenAdapter:
    def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
        return [StockRef(market="SH", code="600999", path=Path(vipdoc_path) / "sh600999.day")]

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        raise ValueError("读取失败")


class SparseAdapter:
    def __init__(self) -> None:
        sparse = stock_frame([10, 10])
        sparse["date"] = pd.to_datetime(["2024-01-01", "2024-01-03"])
        self.frames = {
            "600000": stock_frame([1, 1, 1]),
            "600001": sparse,
        }

    def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
        return [
            StockRef(market="SH", code=code, path=Path(vipdoc_path) / f"sh{code}.day")
            for code in self.frames
        ]

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        return self.frames[ref.code].copy(deep=True)


class StaggeredAdapter:
    def __init__(self) -> None:
        first = stock_frame([20, 20, 20, 20])
        second = stock_frame([10, 8, 8])
        second["date"] = pd.to_datetime(["2024-01-02", "2024-01-03", "2024-01-04"])
        self.frames = {"600000": first, "600001": second}

    def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
        return [
            StockRef(market="SH", code=code, path=Path(vipdoc_path) / f"sh{code}.day")
            for code in self.frames
        ]

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        return self.frames[ref.code].copy(deep=True)


class StAdapter:
    """候选池里混一只戴帽股：``600002`` 是 ``*ST``，``600000`` 正常。"""

    def __init__(self) -> None:
        self.frames = {
            "600000": stock_frame([10, 11, 12, 13, 14, 15]),
            "600002": stock_frame([5, 6, 7, 8, 9, 10]),
        }
        self.names = {"600000": "浦发银行", "600002": "*ST测试"}

    def _refs(self, vipdoc_path: str, codes: list[str]) -> list[StockRef]:
        return [
            StockRef(
                market="SH",
                code=code,
                name=self.names[code],
                path=Path(vipdoc_path) / f"sh{code}.day",
            )
            for code in codes
        ]

    def list_stock_refs(self, vipdoc_path, universe, universe_file=None):
        return self._refs(vipdoc_path, list(self.frames))

    def stock_ref(self, vipdoc_path, market, code):
        normalized = code.strip()
        if normalized not in self.frames or market != "SH":
            raise ValueError(f"找不到已导入的行情: {market} {normalized}")
        return self._refs(vipdoc_path, [normalized])[0]

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        return self.frames[ref.code].copy(deep=True)


class SpyIndicatorCache:
    def __init__(self) -> None:
        self.calls: list[tuple[int, tuple[str, ...]]] = []

    def preload(self, frames, formula_ids):
        self.calls.append((len(frames), tuple(formula_ids)))
        return len(frames)


def config(**overrides: object) -> PortfolioBacktestConfig:
    values: dict[str, object] = {
        "vipdoc_path": "/tmp/vipdoc",
        "universe": "all",
        "selected_signals": ("custom.buy",),
        "combine_mode": "any",
        "minimum_matches": None,
        "ranking_value": "custom.rank",
        "rank_order": "desc",
        "max_positions": 2,
        "rebalance_frequency": "daily",
        "formula_text": "BUY:C>0; RANK:C;",
        "start_date": date(2024, 1, 1),
        "end_date": date(2024, 1, 6),
        "stop_loss_pct": 0.05,
        "initial_cash": 10_000.0,
        "commission": 0.0,
        "min_commission": 0.0,
        "stamp_tax": 0.0,
        "slippage": 0.0,
    }
    values.update(overrides)
    return PortfolioBacktestConfig(**values)


def _trade_directions(report: PortfolioBacktestReport) -> list[tuple[str, bool]]:
    return [
        (str(trade["direction"]), bool(trade.get("rejected", False))) for trade in report.trades
    ]


class _CountingReadAdapter(FakeAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.read_calls = 0
        self.snapshot_token = object()

    def stock_read_snapshot_token(self, ref: StockRef) -> object:
        return self.snapshot_token

    def read_stock(self, ref: StockRef) -> pd.DataFrame:
        self.read_calls += 1
        return super().read_stock(ref)


def _decision(score: float, trades: int) -> RollingFitnessDecision:
    return RollingFitnessDecision(
        score=score,
        trades=trades,
        expectancy=None,
        profit_factor=None,
        total_return=None,
        max_drawdown=None,
        note="",
    )


def _planning_report(**overrides: object):
    return PortfolioBacktestService(adapter=FakeAdapter()).run(
        config(
            formula_text="BUY:C>0; RANK:C; LEVEL:C;",
            ranking_value="custom.rank",
            sell_value="custom.level",
            sell_value_operator="gte",
            sell_value_threshold=14.0,
            stop_loss_pct=None,
            initial_cash=100_000.0,
            max_positions=3,
            **overrides,
        )
    )
