"""Shared constants and helpers for daily-bar store mixins."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from tempfile import SpooledTemporaryFile

import pandas as pd

from .postgres_state import PostgresStateSession
from .store_base import _BAR_COLUMNS, _StoreBase

# Snapshot builds request 64 symbols at a time. Small explicit reads keep the
# direct cursor path, where CSV setup would dominate the row conversion.
_BATCH_COPY_MIN_SYMBOLS = 32
#: 显式标的数不超过这个量级时，用逐标的 LATERAL + 索引扫描取行情。临时表没有
#: 统计信息，普通 JOIN 会被规划成全表顺序扫描 + 哈希连接，200 只标的读三年日线
#: 也要扫完整张表（实测 2.4 秒）；LATERAL 强制走 (market, code, trade_date) 索引
#: 后同一批降到约 0.3 秒。超过阈值（如全市场扫描）仍走普通 JOIN，避免上万次索引
#: 随机回表。
_BATCH_LATERAL_MAX_SYMBOLS = 1000
_DAILY_BAR_FLOAT_COLUMNS = frozenset(("open", "high", "low", "close", "volume", "amount"))
# Match pandas' inference for the native date and datetime objects from psycopg.
_DAILY_BAR_DATE_DTYPE = pd.to_datetime([date(2000, 1, 1)]).dtype
_DAILY_BAR_TIMESTAMP_DTYPE = pd.Series([datetime(2000, 1, 1)]).dtype


def _copy_daily_bars_frame(
    connection: PostgresStateSession, query: str, parameters: Sequence[object]
) -> pd.DataFrame:
    # A large history can exceed the size of the decoded frame on the wire.
    # Spill the encoded data to disk instead of retaining both in memory.
    dtypes = {
        name: "float64" if name in _DAILY_BAR_FLOAT_COLUMNS else "str" for name in _BAR_COLUMNS
    }
    pandas_version = tuple(int(part) for part in pd.__version__.split(".")[:2])
    with SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b") as stream:
        connection.copy_query_csv(query, parameters, stream)
        stream.seek(0)
        result = pd.read_csv(
            stream,
            names=_BAR_COLUMNS,
            header=None,
            dtype=dtypes,
            keep_default_na=False,
            na_values={name: ["NaN"] for name in _DAILY_BAR_FLOAT_COLUMNS},
            float_precision="round_trip" if pandas_version < (3, 1) else None,
        )
    if not result.empty:
        result["trade_date"] = pd.to_datetime(result["trade_date"], format="%Y-%m-%d").astype(
            _DAILY_BAR_DATE_DTYPE
        )
        result["imported_at"] = pd.to_datetime(result["imported_at"], format="ISO8601").astype(
            _DAILY_BAR_TIMESTAMP_DTYPE
        )
    return result


class _BarsStoreBase:
    """Shared repository handle for daily-bar read and write mixins."""

    _store: _StoreBase
