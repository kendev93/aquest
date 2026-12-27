"""Shared attributes and cross-mixin contracts for online market synchronization."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from aquest.market_data.models import InstrumentBoard, InstrumentType, MarketCode
from aquest.market_data.store import MarketDataStore

from .market_sync import AbortCheck, MarketSyncConfig
from .online_market_selection import _ExistingBars, _TargetSelection
from .online_provider import OnlineModuleFactory, OnlineTarget, SleepFunction, _RateLimiter

if TYPE_CHECKING:
    from .online_market_bars import _FetchedTarget


class _OnlineMarketSyncBase:
    """Shared instance attributes and cross-mixin method contracts."""

    _store: MarketDataStore
    _module_factory: OnlineModuleFactory
    _clock: Callable[[], datetime]
    _sleep: SleepFunction
    _rate_limiter: _RateLimiter
    _catalog_sources: tuple[str, ...]

    def provider_version(self) -> str | None:
        raise NotImplementedError

    def _prepare_targets(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[_TargetSelection, int, int]:
        raise NotImplementedError

    def _latest_existing_bars(
        self,
        targets: list[OnlineTarget],
    ) -> dict[tuple[str, str], _ExistingBars]:
        raise NotImplementedError

    def _fetch_target(
        self,
        module: Any,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        *,
        existing: _ExistingBars,
        requested_ranges: Sequence[tuple[date, date]] | None = None,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> _FetchedTarget:
        raise NotImplementedError
