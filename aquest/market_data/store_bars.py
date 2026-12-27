"""Repository operations for instruments and daily bars."""

from __future__ import annotations

from .store_bars_read import _BarsReadMixin
from .store_bars_write import _BarsWriteMixin
from .store_base import _StoreBase
from .store_corporate_actions import corporate_actions_from_frame as corporate_actions_from_frame


class BarsStore(_BarsWriteMixin, _BarsReadMixin):
    """Read and write instrument metadata and daily bars."""

    def __init__(self, store: _StoreBase) -> None:
        self._store = store
