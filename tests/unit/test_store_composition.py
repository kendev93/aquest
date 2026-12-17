from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_bars import BarsStore
from aquest.market_data.store_history import HistoryStore
from aquest.market_data.store_indicator_cache import IndicatorCacheStore


def test_store_facade_is_composed_of_domain_repositories(tmp_path) -> None:
    store = MarketDataStore(tmp_path / "market-db")

    assert isinstance(store._bars, BarsStore)
    assert isinstance(store._history, HistoryStore)
    assert isinstance(store._indicator_cache, IndicatorCacheStore)
    assert store.indicator_cache_backend == "postgres"
