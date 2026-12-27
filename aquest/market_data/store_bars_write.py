"""Write operations for instruments and daily bars."""

from __future__ import annotations

from .store_bars_instruments import _BarsInstrumentMixin
from .store_bars_local_write import _BarsLocalWriteMixin
from .store_bars_online_write import _BarsOnlineWriteMixin
from .store_bars_stage_merge import _BarsStageMergeMixin


class _BarsWriteMixin(
    _BarsInstrumentMixin,
    _BarsLocalWriteMixin,
    _BarsOnlineWriteMixin,
    _BarsStageMergeMixin,
):
    """Instrument metadata and daily-bar write operations."""
