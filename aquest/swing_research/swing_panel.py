"""Panel scratch-file budget checks and per-stock panel filling helpers."""

from __future__ import annotations

import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from tempfile import gettempdir

import numpy as np
import pandas as pd

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.market_data.adjustment import CorporateAction, mark_adjusted
from aquest.runtime_settings import auto_int_setting

from .labels import bar_labels
from .models import MAX_PANEL_BYTES, SwingIndicatorConfig
from .segments import atr_percent, split_swings

PANEL_DTYPE = np.float32
PANEL_DIR_PREFIX = "swing-panel-"
#: How much free RAM a panel must leave for itself. The memmap's page cache, the
#: resident label array and the float64 slice the scoring pass copies all sit on
#: top of the file size, so peak memory is roughly twice ``required``. Measured
#: the hard way: a 6 GB panel on an 8 GB container killed the backend.
PANEL_MEMORY_SAFETY = 2
#: A panel directory older than this can only be debris from a killed run.
STALE_PANEL_SECONDS = 3600.0


def _clear_stale_panels() -> None:
    """Delete panel scratch directories that a crashed run left behind.

    A healthy run removes its own directory, but an OOM kill arrives as
    SIGKILL and skips that cleanup, potentially leaving gigabytes in the temp
    root. Anything older than an hour is debris; a run still in progress is
    skipped because its directory is recent. On POSIX, unlinking a file that a
    live process has mmap'd is harmless - the mapper keeps its descriptor.
    """

    cutoff = time.time() - STALE_PANEL_SECONDS
    for entry in Path(gettempdir()).glob(f"{PANEL_DIR_PREFIX}*"):
        try:
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _available_memory_bytes() -> int | None:
    """Free RAM as the kernel sees it, or None where that cannot be read."""

    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        return None
    return None


def _check_panel_budget(required: int, *, memory_extra_bytes: int = 0) -> None:
    """Refuse a run that cannot fit, naming the wall it hit.

    Three different walls, and they need different advice.

    ``MAX_PANEL_BYTES`` is our own ceiling: a request past it is not dangerous,
    just slow enough that finishing was never the likely outcome. The free space
    in the temp root is next - the panel is a real file, and discovering that
    halfway through, as the run dies on ENOSPC, is much worse than hearing it up
    front.

    RAM is the one that bites. The panel is a memmap, but the kernel caches it,
    the labels are resident, and scoring copies slices and a bounded set of
    percentile-rank panels into memory. Refusing before the run beats taking the
    whole process down with it.
    """

    gib = 1024**3
    if required > MAX_PANEL_BYTES:
        raise ValueError(
            f"面板需要 {required / gib:.1f} GB 临时空间，超出上限 "
            f"{MAX_PANEL_BYTES / gib:.0f} GB；请缩短区间、减少股票数或"
            "减少指标数量后重试"
        )

    configured_ceiling = auto_int_setting("swing_panel_max_memory_mb")
    memory_ceiling = 0 if configured_ceiling == "auto" else configured_ceiling * 1024**2
    if memory_ceiling == 0:
        available = _available_memory_bytes()
        memory_ceiling = available // PANEL_MEMORY_SAFETY if available is not None else 0
    projected_panel_equivalent = required + memory_extra_bytes // PANEL_MEMORY_SAFETY
    if memory_ceiling > 0 and projected_panel_equivalent > memory_ceiling:
        raise ValueError(
            f"面板和双指标打分暂存预计需要 "
            f"{(required * PANEL_MEMORY_SAFETY + memory_extra_bytes) / gib:.1f} GB，"
            "但当前可用内存 "
            f"{memory_ceiling * PANEL_MEMORY_SAFETY / gib:.1f} GB 不足以安全容纳，"
            "运行中很可能把后端拖垮；请减少股票数或缩短区间"
            "（确要强行运行可在设置页调大「波段研究内存上限」）"
        )

    try:
        free = shutil.disk_usage(gettempdir()).free
    except OSError:  # pragma: no cover - a temp root we cannot stat is exotic
        return
    if required > free:
        raise ValueError(
            f"面板需要 {required / gib:.1f} GB 临时空间，但临时目录只剩 "
            f"{free / gib:.1f} GB；请清理磁盘后重试"
        )


def _write_stock(
    group: pd.DataFrame,
    config: SwingIndicatorConfig,
    groups: dict[str, list[tuple[int, str]]],
    column_count: int,
    calendar_index: pd.DatetimeIndex,
    start_timestamp: pd.Timestamp | None,
    end_timestamp: pd.Timestamp | None,
    panel: np.memmap,
    labels: np.ndarray,
    row: int,
    actions: Sequence[CorporateAction] = (),
) -> bool:
    """Write one stock's indicator rows and swing labels into the panel.

    Each formula is evaluated once per stock and its requested outputs are
    scattered into their own panel columns. A formula that cannot produce
    values for this stock (too few bars, or a denominator it refuses to
    divide by) leaves those columns NaN rather than aborting the row: the
    study scores each column independently, and one silent formula should not
    cost the stock its swing labels.
    """

    if len(group) < 2:
        return False
    timestamps = pd.DatetimeIndex(pd.to_datetime(group["date"]))
    keep = np.ones(len(group), dtype=bool)
    if start_timestamp is not None:
        keep &= timestamps >= start_timestamp
    if end_timestamp is not None:
        keep &= timestamps <= end_timestamp
    kept = np.nonzero(keep)[0]
    if kept.size == 0:
        return False

    # 指标按除权校正后的价格算：除权日的 raw 跳空是价格序列里的假断崖，拿它算
    # 动量类指标会把那天当成暴跌或暴涨。波段切分（``split_swings``）仍然用 raw ——
    # 它的 ATR 阈值要和同一份价格序列同单位，混用会让波段边界整体偏移。
    metric_group = mark_adjusted(group, actions) if actions else group
    values = np.full((len(group), column_count), np.nan, dtype=float)
    for formula_id, items in groups.items():
        result = FORMULA_REGISTRY.formula(formula_id).calculate(metric_group)
        for index, name in items:
            array = np.asarray(result.values.get(name), dtype=float)
            if array.shape == (len(group),):
                values[:, index] = array
    segments = split_swings(
        group,
        reversal_multiple=config.reversal_multiple,
        atr_window=config.atr_window,
        include_pending=False,
        atr=atr_percent(group, window=config.atr_window),
    )
    targets = bar_labels(group, segments, min_bars=config.min_bars, horizon=config.horizon)

    positions = calendar_index.get_indexer(timestamps[keep])
    valid = positions >= 0
    if not valid.any():
        return False
    columns = positions[valid]
    source = kept[valid]
    panel[:, row, columns] = values[source, :].T
    for index, label in enumerate(config.labels):
        labels[index, row, columns] = targets[label][source]
    return bool(np.isfinite(panel[:, row, columns]).any())
