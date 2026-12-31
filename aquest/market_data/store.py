"""PostgreSQL 行情存储门面。"""

from __future__ import annotations

from pathlib import Path

from .health import DEFAULT_EXAMPLE_LIMIT, HealthReport
from .store_bars import BarsStore
from .store_base import (
    BACKTEST_HISTORY_LIMIT as BACKTEST_HISTORY_LIMIT,
)
from .store_base import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from .store_base import (
    SCREEN_HISTORY_LIMIT as SCREEN_HISTORY_LIMIT,
)
from .store_base import (
    STRATEGY_DISCOVERY_HISTORY_LIMIT as STRATEGY_DISCOVERY_HISTORY_LIMIT,
)
from .store_base import (
    MarketDataStoreError as MarketDataStoreError,
)
from .store_base import (
    _StoreBase,
)
from .store_base import (
    default_data_dir as default_data_dir,
)
from .store_base import (
    default_database_path as default_database_path,
)
from .store_benchmarks import BenchmarkBarsStore
from .store_calendar import TradingCalendarStore
from .store_corporate_actions import CorporateActionsStore
from .store_facade_bars import _MarketDataStoreBarsMixin
from .store_facade_cache import _MarketDataStoreIndicatorCacheMixin
from .store_facade_history import _MarketDataStoreHistoryMixin
from .store_health import HealthStore, build_report
from .store_history import HistoryStore
from .store_indicator_cache import IndicatorCacheStore
from .store_market_caps import MarketCapsStore


class MarketDataStore(
    _MarketDataStoreBarsMixin,
    _MarketDataStoreHistoryMixin,
    _MarketDataStoreIndicatorCacheMixin,
    _StoreBase,
):
    """面向调用方的稳定存储门面，内部按领域拆分仓储。"""

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        read_only: bool = False,
        pool_read_connections: bool = False,
    ) -> None:
        super().__init__(
            database_path, read_only=read_only, pool_read_connections=pool_read_connections
        )
        self._bars = BarsStore(self)
        self._actions = CorporateActionsStore(self)
        self._calendar = TradingCalendarStore(self)
        self._benchmarks = BenchmarkBarsStore(self)
        self._market_caps = MarketCapsStore(self)
        self._history = HistoryStore(self)
        self._health = HealthStore(self)
        self._indicator_cache = IndicatorCacheStore(self)

    @property
    def indicator_cache_backend(self) -> str:
        """派生指标缓存的存储后端，固定为 PostgreSQL。"""

        return "postgres"

    @property
    def health(self) -> HealthStore:
        """Read-only health scan over the stored daily bars."""

        return self._health

    def health_report(
        self,
        *,
        generated_at: str,
        duration_seconds: float = 0.0,
        example_limit: int = DEFAULT_EXAMPLE_LIMIT,
    ) -> HealthReport:
        """Run every health check and return the assembled report."""

        return build_report(
            self._health,
            generated_at=generated_at,
            duration_seconds=duration_seconds,
            example_limit=example_limit,
        )

    def get_meta(self, key: str) -> str | None:
        return super().get_meta(key)


__all__ = [
    "BACKTEST_HISTORY_LIMIT",
    "SCREEN_HISTORY_LIMIT",
    "SCHEMA_VERSION",
    "STRATEGY_DISCOVERY_HISTORY_LIMIT",
    "MarketDataStore",
    "MarketDataStoreError",
    "default_data_dir",
    "default_database_path",
]
