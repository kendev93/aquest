"""Shared state and timing helpers for the indicator cache mixins."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from datetime import date
from threading import RLock

from aquest.formulas.registry import FormulaRegistry
from aquest.formulas.types import FormulaResult
from aquest.market_data.store import MarketDataStore

from .cache_keys import _CacheKey, _CustomCacheKey


class _IndicatorCacheBase:
    """Shared attributes and counters for the indicator cache mixins."""

    _store: MarketDataStore | None
    _persist_writes: bool
    _registry: FormulaRegistry
    _memory: OrderedDict[_CacheKey | _CustomCacheKey, tuple[FormulaResult, date | None]]
    _max_memory_entries: int
    _revisions: dict[tuple[str, str], str]
    _lock: RLock
    _hits: int
    _misses: int
    _persistent_hits: int
    _computed: int
    _compute_time_ms: float
    _persistent_read_time_ms: float
    _persistent_write_time_ms: float
    _latency_samples: deque[float]

    def _record_phase(self, attribute: str, started: float) -> None:
        elapsed = (time.perf_counter() - started) * 1000
        with self._lock:
            setattr(self, attribute, getattr(self, attribute) + elapsed)

    def _record_latency(self, started: float) -> None:
        elapsed = (time.perf_counter() - started) * 1000
        with self._lock:
            self._latency_samples.append(elapsed)
