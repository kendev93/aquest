"""Shared fixtures for market data store tests."""

from __future__ import annotations

import pandas as pd


def _bars(*rows: tuple[str, str, str, float, str]) -> pd.DataFrame:
    values = rows or (
        ("SH", "600000", "2024-01-02", 10.0, "local"),
        ("SH", "600000", "2024-01-03", 11.0, "local"),
    )
    return pd.DataFrame(
        [
            {
                "market": market,
                "code": code,
                "instrument_type": "stock",
                "date": pd.Timestamp(day),
                "open": close - 0.5,
                "high": close + 0.5,
                "low": close - 1.0,
                "close": close,
                "volume": 1000.0,
                "amount": close * 1000,
                "source": source,
                "price_basis": "raw",
                "bar_status": "completed",
            }
            for market, code, day, close, source in values
        ]
    )
