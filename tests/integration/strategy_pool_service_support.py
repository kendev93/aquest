"""Shared fakes and fixtures for strategy pool service integration tests."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd

from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import MarketDataStoreError
from aquest.strategy_pool.store import StrategyPoolStore


class FakeIndividualResearchService:
    def __init__(self) -> None:
        self.configs = []
        self.full_period_ranges = []

    def run(self, config, progress_callback=None, abort_check=None):
        self.configs.append(config)
        if progress_callback is not None:
            progress_callback(100, 100)
        stock_start = date(2020, 1, 11) if config.code == "000001" else date(2020, 1, 1)
        candidate = {
            "candidate_id": f"candidate-{config.code}",
            "candidate_hash": f"hash-{config.code}",
            "buy_rule": {"signals": ["technical.macd"]},
            "sell_rule": {"signals": ["technical.rsi14"]},
            "config": {"stop_loss_pct": 0.08},
            "metrics": {
                "validation": {
                    "annual_return": 0.2,
                    "sharpe": 1.1,
                    "max_drawdown": -0.12,
                    "closed_trades": 8,
                },
                "holdout": {"closed_trades": 4},
            },
        }
        return {
            "data_fingerprint": f"result-{config.code}",
            "split_metadata": {
                "method": "按该股交易日顺序切分",
                "observed_windows": {
                    "train": {
                        "start_date": stock_start.isoformat(),
                        "end_date": date(2020, 6, 30).isoformat(),
                    },
                    "validation": {
                        "start_date": date(2020, 7, 1).isoformat(),
                        "end_date": date(2020, 12, 31).isoformat(),
                    },
                    "holdout": {
                        "start_date": date(2021, 1, 1).isoformat(),
                        "end_date": date(2022, 1, 31).isoformat(),
                    },
                },
            },
            "results_by_return": [candidate],
            "results_by_sharpe": [candidate],
        }

    def full_period_metrics(self, candidate, start_date, end_date):
        del candidate
        self.full_period_ranges.append((start_date, end_date))
        return {"total_return": 0.31, "annual_return": 0.11}


class FakePortfolioBacktestService:
    def __init__(self) -> None:
        self.configs = []

    def run(self, config, progress_callback=None, abort_check=None):
        self.configs.append(config)
        if progress_callback is not None:
            progress_callback(2, 2)
        return SimpleNamespace(
            start_date=config.start_date.isoformat(),
            end_date=config.end_date.isoformat(),
            performance={"annual_return": 0.12, "sharpe": 1.1},
            benchmark={"total_return": 0.1},
            risk_controls={},
            trades=({"direction": "BUY"}, {"direction": "SELL"}),
            data_fingerprint="portfolio-bars-v1",
        )


def _bars(start: str, count: int) -> pd.DataFrame:
    close = np.linspace(10.0, 16.0, count)
    # 测试标的的历史跨度必须跨过研究准入门槛（全市场统一 730 天，见
    # MIN_LISTING_HISTORY_DAYS）：条数少的夹具按更大的日距展开，保证
    # 首根到末根 ≥ 740 天，否则所有短夹具都会被「上市历史不足」拦下，
    # 测的就不再是它们本来要测的东西。
    step = max(1, -(-740 // max(count - 1, 1)))
    return pd.DataFrame(
        {
            "date": pd.date_range(start, periods=count, freq=f"{step}D"),
            "open": close,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": np.full(count, 5_000.0),
            "amount": close * 5_000,
            "bar_status": "completed",
        }
    )


def _automatic_candidate(
    candidate_id: str,
    annual_return: float,
    sharpe: float,
    holdout_return: float,
) -> dict[str, object]:
    return {
        "candidate_id": candidate_id,
        "candidate_hash": candidate_id,
        "replayable": True,
        "metrics": {
            "validation": {"annual_return": annual_return, "sharpe": sharpe},
            "holdout": {"total_return": holdout_return},
        },
    }


def _young_bars(start: str, count: int) -> pd.DataFrame:
    """按真实日距展开的短历史（上市未满两年），用来测排期而不是研究本身。"""

    close = np.linspace(10.0, 12.0, count)
    return pd.DataFrame(
        {
            "date": pd.date_range(start, periods=count, freq="D"),
            "open": close,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": np.full(count, 5_000.0),
            "amount": close * 5_000,
            "bar_status": "completed",
        }
    )


class _BusyMarketResearchService(FakeIndividualResearchService):
    """前 N 次运行报「行情库被占用」，模拟 backend 独占写库时拿不到只读句柄。"""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.calls = 0

    def run(self, config, progress_callback=None, abort_check=None):  # noqa: ANN001
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise MarketDataStoreError(
                "行情数据库当前被其它进程占用或存在瞬态 I/O 错误，请稍后重试"
            )
        return super().run(config, progress_callback, abort_check)


def _busy_market_setup(tmp_path):  # noqa: ANN001, ANN202
    store = MarketDataStore(tmp_path / "market-db")
    store.replace_local_bars("SH", "600000", "stock", _bars("2020-01-01", 60))
    store.replace_local_bars("SZ", "000001", "stock", _bars("2020-01-11", 50))
    pool_store = StrategyPoolStore(store)
    pool_store.initialize()
    return store, pool_store
