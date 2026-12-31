"""Cache keys, chunk planning and input fingerprinting for indicator results."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from aquest.market_data.store_base import DEFAULT_PRICE_BASIS
from aquest.market_data.store_indicator_cache import _CHUNK_FINGERPRINT_MARKER

_TIMEFRAME = "daily"
# 行情口径的全局默认（见 ``store_base.DEFAULT_PRICE_BASIS``，当前是 raw 不复权）。
# 仅当传入 frame 没有 price_basis 列时兜底；正常读取路径的 frame 自带该列，按实际
# 口径缓存。复权事件版本另由 adjust_version 列参与 key，两者互不替代。
_DEFAULT_PRICE_BASIS = DEFAULT_PRICE_BASIS
_FINGERPRINT_COLUMNS = ("date", "open", "high", "low", "close", "volume", "amount")
_OPTIONAL_FINGERPRINT_COLUMNS = ("bar_status", "price_basis")
_MAX_CACHE_BLOB_BYTES = 64 * 1024 * 1024
# v2：IF / CROSS / BARSLAST 的 NaN 口径改了（预热段不再凭空取真值分支、上穿要求前后
# 两根都有效）。自定义公式可以直接调用这三个函数，旧缓存行必须整体作废。
# v3：COUNT 同族 —— 以前把 NaN 当成「条件成立过一次」，预热段就能把
# ``COUNT(x, 5) >= 3`` 喂真；现在 NaN 不计数。注册指标里只有 indicator_two 用了
# COUNT，且喂的是 CROSS 的布尔输出，数值不变，所以只动引擎版本、不动 cache_version。
_CUSTOM_ENGINE_VERSION = "3"
# Keep this aligned with the precompute window: each annual result depends on
# the year's bars plus the preceding warm-up rows used to initialize rolling
# and recursive indicators.
INDICATOR_CACHE_WARMUP_BARS = 268
# 落库用 float32：价格只有两位小数、指标值不需要 float64 的 17 位有效数字，
# 实测缓存体积直接减半。读回来仍转成 float64，下游无感。
_VALUE_DTYPE = np.float32


@dataclass(frozen=True)
class Chunk:
    """缓存里的一个自然年分块。

    `offset` 是这一块在传入结果里的切片起点，`bar_offset` 是它写进库里的位置。
    两者多数时候相同；预计算是逐年算完就落库的，它手上的结果只有一年，切片
    起点恒为 0，而库里的位置要从前面几年累加出来——所以要分开记。
    """

    offset: int
    length: int
    start: date | None
    end: date | None
    bar_offset: int | None = None

    @property
    def store_offset(self) -> int:
        return self.offset if self.bar_offset is None else self.bar_offset


def _chunk_plan(frame: pd.DataFrame) -> tuple[Chunk, ...]:
    """Split one bar series into consecutive calendar-year chunks.

    缓存按自然年分块存储：行情每天只会在尾部多一根 K 线，整条重写意味着每天
    要把 5 年序列全部再写一遍（实测全市场约 13.6 秒）。分块之后只有当年那一块
    需要重写。块用「在全历史中的起始下标 + 长度」描述，读取时靠它校验连续性。
    """

    if frame.empty or "date" not in frame.columns:
        return ()
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if dates.isna().any():
        return ()
    years = dates.dt.year.to_numpy()
    chunks: list[Chunk] = []
    start = 0
    for index in range(1, len(years)):
        if years[index] != years[start]:
            chunks.append(_make_chunk(dates, start, index))
            start = index
    chunks.append(_make_chunk(dates, start, len(years)))
    return tuple(chunks)


def _make_chunk(dates: pd.Series, start: int, stop: int) -> Chunk:
    head = dates.iloc[start]
    tail = dates.iloc[stop - 1]
    return Chunk(
        offset=int(start),
        length=int(stop - start),
        start=head.date() if hasattr(head, "date") else None,
        end=tail.date() if hasattr(tail, "date") else None,
    )


@dataclass(frozen=True)
class _CacheKey:
    market: str
    code: str
    timeframe: str
    price_basis: str
    formula_id: str
    formula_version: str
    # 标的级数据版本号（不是传入 frame 的哈希）。同一个标的无论请求哪个
    # 时间窗口都得到同一个版本号，缓存里存的是全历史序列，读取时按长度
    # 从尾部切片。落库时仍写进 data_fingerprint 列（沿用旧列名，避免迁移）。
    data_revision: str


@dataclass(frozen=True)
class _CustomCacheKey:
    market: str
    code: str
    timeframe: str
    price_basis: str
    formula_hash: str
    parameter_hash: str
    engine_version: str
    data_revision: str


def frame_fingerprint(frame: pd.DataFrame) -> str:
    """Return a stable fingerprint for the ordered input series.

    Only data that can affect a formula result is included.  The row order is
    intentionally preserved because all supported formulas are causal arrays.
    """

    return _fingerprint_row_hashes(_frame_row_hashes(frame))


def _frame_row_hashes(frame: pd.DataFrame) -> np.ndarray:
    columns = [
        column
        for column in (*_FINGERPRINT_COLUMNS, *_OPTIONAL_FINGERPRINT_COLUMNS)
        if column in frame.columns
    ]
    missing = [column for column in _FINGERPRINT_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"行情数据缺少字段: {', '.join(missing)}")
    canonical = frame.loc[:, columns].copy(deep=True)
    canonical["date"] = pd.to_datetime(canonical["date"], errors="coerce")
    for column in _FINGERPRINT_COLUMNS[1:]:
        if column in canonical:
            canonical[column] = pd.to_numeric(canonical[column], errors="coerce")
    return np.ascontiguousarray(
        pd.util.hash_pandas_object(canonical, index=False).to_numpy(dtype=np.uint64, copy=False)
    )


def _fingerprint_row_hashes(hashes: np.ndarray) -> str:
    digest = hashlib.sha256()
    digest.update(str(len(hashes)).encode("ascii"))
    digest.update(b"\0")
    digest.update(memoryview(hashes).cast("B"))
    return digest.hexdigest()


def frame_prefix_fingerprints(frame: pd.DataFrame, lengths: Sequence[int]) -> tuple[str, ...]:
    """Compute the existing fingerprints for several positional prefixes."""
    # Object prices and date strings can be inferred differently on a shorter
    # sample. Reuse row hashes only for inputs with stable canonical types.
    can_share = (
        len(lengths) > 1
        and "date" in frame
        and pd.api.types.is_datetime64_any_dtype(frame["date"])
        and all(
            column in frame and frame[column].dtype.kind in "bifu"
            for column in _FINGERPRINT_COLUMNS[1:]
        )
        and all(
            column not in frame
            or pd.api.types.infer_dtype(frame[column], skipna=True) in {"string", "empty"}
            for column in _OPTIONAL_FINGERPRINT_COLUMNS
        )
    )
    if can_share:
        hashes = _frame_row_hashes(frame.iloc[: max(lengths)])
        return tuple(_fingerprint_row_hashes(hashes[:length]) for length in lengths)
    return tuple(frame_fingerprint(frame.iloc[:length]) for length in lengths)


def chunk_data_fingerprint(
    revision: str,
    input_frame: pd.DataFrame,
    *,
    source_hash: str | None = None,
) -> str:
    """Bind an annual cache chunk to both the instrument revision and its inputs."""

    digest = source_hash if source_hash is not None else frame_fingerprint(input_frame)
    return f"{revision}{_CHUNK_FINGERPRINT_MARKER}{digest}"


def chunk_source_hash(data_fingerprint: object) -> str | None:
    """Return the source-frame hash embedded in an incremental chunk key."""

    value = str(data_fingerprint)
    _revision, separator, digest = value.partition(_CHUNK_FINGERPRINT_MARKER)
    return digest.partition("~years:")[0] if separator and digest else None


def _price_basis(frame: pd.DataFrame) -> str:
    if "price_basis" not in frame.columns:
        return _DEFAULT_PRICE_BASIS
    values = tuple(frame["price_basis"].dropna().astype(str).unique())
    if len(values) > 1:
        raise ValueError("同一行情序列不能混用多个价格口径")
    return values[0] if values else _DEFAULT_PRICE_BASIS


def _date_bounds(frame: pd.DataFrame) -> tuple[date | None, date | None]:
    if frame.empty:
        return None, None
    dates = pd.to_datetime(frame["date"], errors="coerce")
    if dates.isna().any():
        raise ValueError("行情数据包含无效日期")
    return dates.iloc[0].date(), dates.iloc[-1].date()


def _revision_bar_count(revision: str) -> int | None:
    """Extract the stored bar count from a revision, if it has one."""

    head = revision.split("|", 1)[0]
    try:
        return int(head)
    except ValueError:
        return None
