"""Local market-data browsing and PostgreSQL storage services.

The package exposes a flat compatibility facade for embedders, but imports are
resolved lazily: importing ``aquest.market_data`` for one symbol must not pull
in the online sync service and every adapter.
"""

from __future__ import annotations

from importlib import import_module

_EXPORTS: dict[str, str] = {
    "BatchMarketDataAdapter": "aquest.market_data.adapter",
    "classify_board": "aquest.market_data.classification",
    "classify_instrument": "aquest.market_data.classification",
    "StoreMarketDataAdapter": "aquest.market_data.adapter",
    "MarketDataAdapter": "aquest.market_data.adapter",
    "DataStoreStatus": "aquest.market_data.models",
    "InstrumentBoard": "aquest.market_data.models",
    "InstrumentRef": "aquest.market_data.models",
    "InstrumentType": "aquest.market_data.models",
    "MarketCode": "aquest.market_data.models",
    "MarketDataProvider": "aquest.market_data.models",
    "ResolvedMarketDataProvider": "aquest.market_data.models",
    "StockRef": "aquest.market_data.models",
    "MarketDataRepository": "aquest.market_data.repository",
    "InstrumentScope": "aquest.market_data.scope",
    "ChartPeriod": "aquest.market_data.service",
    "LocalInstrumentPage": "aquest.market_data.service",
    "LocalMarketChart": "aquest.market_data.service",
    "LocalMarketDataService": "aquest.market_data.service",
    "MarketDataStore": "aquest.market_data.store",
    "MarketDataStoreError": "aquest.market_data.store",
    "default_data_dir": "aquest.market_data.store",
    "default_database_path": "aquest.market_data.store",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> object:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
