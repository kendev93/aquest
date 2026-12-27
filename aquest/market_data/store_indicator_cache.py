"""Repository operations for persisted built-in and custom indicator caches."""

from __future__ import annotations

from .store_base import _StoreBase
from .store_indicator_cache_common import (
    _ADJUST_VERSION_MARKER as _ADJUST_VERSION_MARKER,
)
from .store_indicator_cache_common import (
    _CHUNK_FINGERPRINT_MARKER as _CHUNK_FINGERPRINT_MARKER,
)
from .store_indicator_cache_common import (
    _corporate_action_digests as _corporate_action_digests,
)
from .store_indicator_cache_common import (
    _fingerprint_matches_revision as _fingerprint_matches_revision,
)
from .store_indicator_cache_common import (
    _revision_text as _revision_text,
)
from .store_indicator_cache_read import _IndicatorCacheReadMixin
from .store_indicator_cache_write import _IndicatorCacheWriteMixin


class IndicatorCacheStore(_IndicatorCacheWriteMixin, _IndicatorCacheReadMixin):
    """Read and write versioned derived indicator generations."""

    def __init__(self, store: _StoreBase) -> None:
        self._store = store
