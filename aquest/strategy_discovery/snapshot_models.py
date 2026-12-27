"""Shared constants and dataclasses for discovery market snapshots."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

import numpy as np

from aquest.market_data.models import InstrumentBoard, InstrumentType

#: 快照行情数组的行名。``adjusted_close``（第 6 行，索引 5）是给**买入持有基准**
#: 用的复权收盘价：持有者会收到分红，不复权 close 会把这部分收益全部漏掉，基准
#: 会被系统性低估（浦发银行 2015~2026 名义 -41%，含分红实际 +31%）。成交、整手、
#: ATR 仍然只认 raw 的 ``close``，两边各答各的问题。
_BAR_ARRAY_NAMES = ("open", "high", "low", "close", "atr", "adjusted_close")
#: 1 → 2：新增 ``adjusted_close`` 行。旧快照行数不对，版本号不匹配会让它们重建
#: 而不是被误读成旧口径。
_SNAPSHOT_VERSION = 2
SNAPSHOT_SYMBOL_BATCH_SIZE = 64


@dataclass(frozen=True)
class _ArrayFormulaResult:
    """Small duck-typed subset consumed by ``evaluate_rule_group``."""

    values: Mapping[str, np.ndarray]
    signals: Mapping[str, np.ndarray]


@dataclass(frozen=True)
class _SnapshotSymbol:
    market: str
    code: str
    instrument_type: InstrumentType
    board: InstrumentBoard
    offset: int
    length: int
    data_fingerprint: str

    @property
    def symbol(self) -> str:
        return f"{self.market}{self.code}"


@dataclass(frozen=True)
class _SnapshotBaseSeries:
    """Read-only per-symbol arrays shared by all candidates in one worker."""

    market: str
    code: str
    instrument_type: InstrumentType
    board: InstrumentBoard
    dates: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    atrs: np.ndarray
    buy_required: np.ndarray
    sell_required: np.ndarray
    signals: Mapping[str, np.ndarray]
    values: Mapping[str, np.ndarray]
    formula_results: Mapping[str, _ArrayFormulaResult]
    date_to_index: Mapping[int, int]
    data_fingerprint: str
    #: 复权收盘价（快照数组第 6 行），仅供买入持有基准；拿不到时退回 ``closes``。
    adjusted_closes: np.ndarray | None = None

    @property
    def symbol(self) -> str:
        return f"{self.market}{self.code}"


@dataclass(frozen=True)
class SnapshotWindow:
    """The inclusive date window materialized into one discovery snapshot."""

    start: date
    end: date
