"""Shared fixtures for strategy pool API integration tests."""

from __future__ import annotations

import numpy as np
import pandas as pd

from aquest.market_data.store import MarketDataStore

TOKEN = "pool-worker-test-token"


def _store(
    tmp_path, *, tail: tuple[tuple[float, float, float, float], ...] = ()
) -> MarketDataStore:
    """120 根上涨日线，最后一根砸到止损线以下；``tail`` 用来再追加几根。

    风控卖出与规则卖出一样要等下一根开盘成交，所以「触发当日」和「次日成交」是两条
    不同的断言，靠 ``tail`` 把回放终点推到成交那天。
    """

    store = MarketDataStore(tmp_path / "market-db")
    close = np.linspace(10.0, 15.0, 120)
    bars = pd.DataFrame(
        {
            "date": pd.date_range("2025-01-01", periods=120, freq="D"),
            "open": close,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
            "volume": 1_000.0,
            "amount": close * 1_000,
            "bar_status": "completed",
        }
    )
    bars.loc[bars.index[-1], ["open", "high", "low", "close"]] = [10.0, 10.2, 9.5, 10.0]
    if tail:
        dates = pd.date_range("2025-01-01", periods=120 + len(tail), freq="D")[120:]
        bars = pd.concat(
            [
                bars,
                pd.DataFrame(
                    {
                        "date": dates,
                        "open": [row[0] for row in tail],
                        "high": [row[1] for row in tail],
                        "low": [row[2] for row in tail],
                        "close": [row[3] for row in tail],
                        "volume": 1_000.0,
                        "amount": [row[3] * 1_000 for row in tail],
                        "bar_status": "completed",
                    }
                ),
            ],
            ignore_index=True,
        )
    store.replace_local_bars("SH", "600000", "stock", bars)
    return store
