"""Snapshot cache key computation and on-disk materialization for strategy discovery."""

from __future__ import annotations

import gc
import hashlib
import json
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

import numpy as np
import pandas as pd

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.formulas.types import FormulaResult
from aquest.indicators.cache import IndicatorCache, frame_fingerprint
from aquest.market_data.adapter import (
    BatchMarketDataAdapter,
    MarketDataAdapter,
    StoreMarketDataAdapter,
)
from aquest.market_data.adjustment import mark_adjusted
from aquest.market_data.classification import classify_board
from aquest.market_data.models import InstrumentBoard, InstrumentType, MarketCode, StockRef
from aquest.market_data.store import MarketDataStore
from aquest.portfolio_backtest.service import PortfolioBacktestService, _atr_series
from aquest.screening.rules import RuleGroup

from .catalog import default_indicator_catalog
from .models import DiscoveryRequest
from .snapshot_helpers import (
    _condition_to_dict,
    _evaluate_required_mask,
    _iter_ref_batches,
    _open_snapshot_memmap,
    _request_refs,
    _required_rule,
    _snapshot_warmup_bars,
    _string_tuple,
    snapshot_window,
)
from .snapshot_models import (
    _BAR_ARRAY_NAMES,
    _SNAPSHOT_VERSION,
    SNAPSHOT_SYMBOL_BATCH_SIZE,
    SnapshotWindow,
)

if TYPE_CHECKING:
    from .snapshot import DiscoverySnapshot, DiscoverySnapshotCache


def _snapshot_atr_period(base: Mapping[str, object]) -> int:
    """快照里那条 ``atr`` 数组用的周期，与候选风控 ATR 同源。

    写死 14 会让「研究配置声明了别的周期」时搜索用的线和最终回放用的线不是同一条；
    寻优本身不搜周期（只搜模式与倍数），所以这里跟着请求走就够了。
    """

    value = base.get("atr_period")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 14
    return int(value)


def _discovery_snapshot_cache_key(
    store: MarketDataStore,
    request: DiscoveryRequest,
    adapter: BatchMarketDataAdapter,
) -> str:
    base = request.base_config
    instrument_types = _string_tuple(base.get("instrument_types"))
    boards = _string_tuple(base.get("boards"))
    universe = str(base.get("universe") or "all")
    universe_file = str(base["universe_file"]) if base.get("universe_file") else None
    refs = _request_refs(
        adapter,
        base,
        universe=universe,
        universe_file=universe_file,
        instrument_types=cast(tuple[InstrumentType, ...] | None, instrument_types),
        boards=cast(tuple[InstrumentBoard, ...] | None, boards),
    )
    revisions = store.data_revisions((ref.market, ref.code) for ref in refs)
    window = snapshot_window(request)
    catalog = default_indicator_catalog()
    payload = {
        "snapshot_version": _SNAPSHOT_VERSION,
        # 事件补录或修正不会动任何一根 bar，但复权后的指标序列会变，所以快照缓存
        # 必须跟着事件表的内容走，否则事件表更新后策略实验仍在用旧的 raw 指标。
        "corporate_actions_version": store.corporate_actions_version(),
        "window": (window.start.isoformat(), window.end.isoformat()),
        "warmup_bars": _snapshot_warmup_bars(),
        "scope": {
            "universe": universe,
            "universe_file": universe_file,
            "instrument_types": instrument_types,
            "boards": boards,
            "codes": base.get("codes"),
            "exclude_st": base.get("exclude_st", False),
            "formula_text": base.get("formula_text"),
            "formula_parameters": base.get("formula_parameters", {}),
        },
        "symbols": [
            (
                ref.market,
                ref.code,
                ref.instrument_type,
                ref.board,
                revisions.get((str(ref.market).upper(), str(ref.code).strip())),
            )
            for ref in sorted(refs, key=lambda item: (item.market, item.code))
        ],
        "required_buy_conditions": [
            _condition_to_dict(condition) for condition in request.required_buy_conditions
        ],
        "required_sell_conditions": [
            _condition_to_dict(condition) for condition in request.required_sell_conditions
        ],
        "value_ids": list(catalog.value_ids),
        "signal_ids": list(catalog.signal_ids),
        "formula_versions": [
            (
                formula_id,
                FORMULA_REGISTRY.formula(formula_id).cache_version,
                FORMULA_REGISTRY.formula(formula_id).minimum_bars,
                FORMULA_REGISTRY.formula(formula_id).recommended_bars,
            )
            for formula_id in FORMULA_REGISTRY.all_formula_ids()
        ],
        "atr_period": _snapshot_atr_period(base),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@contextmanager
def build_discovery_snapshot(
    store: MarketDataStore,
    request: DiscoveryRequest,
    *,
    adapter: MarketDataAdapter | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    abort_check: Callable[[], bool] | None = None,
    persist_indicator_cache: bool = True,
    cache: DiscoverySnapshotCache | None = None,
    before_snapshot_replace: Callable[[], None] | None = None,
) -> Iterator[DiscoverySnapshot]:
    """Materialize one run snapshot and keep it alive for all workers."""

    from .snapshot import DiscoverySnapshot

    selected_adapter = cast(
        BatchMarketDataAdapter,
        adapter or StoreMarketDataAdapter(MarketDataStore(store.database_path, read_only=True)),
    )

    def build(root: Path) -> None:
        _write_snapshot(
            root,
            store,
            request,
            adapter=selected_adapter,
            progress_callback=progress_callback,
            abort_check=abort_check,
            persist_indicator_cache=persist_indicator_cache,
        )

    if cache is not None:
        if abort_check is not None and abort_check():
            raise RuntimeError("策略实验已取消")
        cache_key = _discovery_snapshot_cache_key(store, request, selected_adapter)
        root, cache_hit = cache.get_or_build(
            cache_key, build, before_replace=before_snapshot_replace
        )
        try:
            snapshot = DiscoverySnapshot(root)
        except (OSError, ValueError, KeyError, EOFError):
            if not cache_hit:
                raise
            if before_snapshot_replace is not None:
                before_snapshot_replace()
            cache.invalidate()
            root, _ = cache.get_or_build(cache_key, build)
            snapshot = DiscoverySnapshot(root)
            cache_hit = False
        snapshot.build_metadata["snapshot_cache_hit"] = cache_hit
        try:
            yield snapshot
        finally:
            snapshot.close()
        return

    with TemporaryDirectory(prefix="aquest-discovery-") as temporary_root:
        root = Path(temporary_root)
        build(root)
        snapshot = DiscoverySnapshot(root)
        try:
            yield snapshot
        finally:
            snapshot.close()


@dataclass
class _SnapshotBuffers:
    """快照写入使用的 memmap 数组集合。"""

    bars: np.memmap
    dates: np.memmap
    values: np.memmap
    signals: np.memmap
    required_buy: np.memmap
    required_sell: np.memmap

    def arrays(self) -> tuple[np.memmap, ...]:
        """按固定顺序返回全部数组，便于整体刷新与字节统计。"""

        return (
            self.bars,
            self.dates,
            self.values,
            self.signals,
            self.required_buy,
            self.required_sell,
        )


@dataclass(frozen=True)
class _SnapshotWriteSchema:
    """单只标的写入快照时保持不变的字段与必选条件定义。"""

    atr_period: int
    value_ids: tuple[str, ...]
    signal_ids: tuple[str, ...]
    required_buy_rule: RuleGroup | None
    required_sell_rule: RuleGroup | None


@dataclass
class _SnapshotWriteState:
    """快照批次写入过程中的游标、进度与符号偏移表。"""

    cursor: int = 0
    group_index: int = 0
    symbol_rows: list[dict[str, object]] = field(default_factory=list)


@dataclass(frozen=True)
class _SnapshotBuildContext:
    """写入快照批次时跨批共享的只读上下文。"""

    adapter: BatchMarketDataAdapter
    window: SnapshotWindow
    refs: list[StockRef]
    buffers: _SnapshotBuffers
    schema: _SnapshotWriteSchema
    formula_ids: tuple[str, ...]
    memory_cache: IndicatorCache
    persist_indicator_cache: bool
    progress_callback: Callable[[int, int], None] | None
    abort_check: Callable[[], bool] | None
    warmup_bars: int


@dataclass(frozen=True)
class _SnapshotInputs:
    """快照构建开始前解析出的适配器、窗口、标的与总行数。"""

    adapter: BatchMarketDataAdapter
    window: SnapshotWindow
    refs: list[StockRef]
    total_rows: int
    atr_period: int


def _resolve_snapshot_inputs(
    store: MarketDataStore,
    request: DiscoveryRequest,
    adapter: MarketDataAdapter | None,
    abort_check: Callable[[], bool] | None,
) -> _SnapshotInputs:
    """解析标的范围、日期窗口与总行数，并校验数据非空与任务未取消。"""

    base = request.base_config
    atr_period = _snapshot_atr_period(base)
    window = snapshot_window(request)
    instrument_types = _string_tuple(base.get("instrument_types"))
    boards = _string_tuple(base.get("boards"))
    selected_adapter = cast(
        BatchMarketDataAdapter,
        adapter or StoreMarketDataAdapter(MarketDataStore(store.database_path, read_only=True)),
    )
    refs = _request_refs(
        selected_adapter,
        base,
        universe=str(base.get("universe") or "all"),
        universe_file=str(base["universe_file"]) if base.get("universe_file") else None,
        instrument_types=cast(tuple[InstrumentType, ...] | None, instrument_types),
        boards=cast(tuple[InstrumentBoard, ...] | None, boards),
    )
    total_rows = selected_adapter.count_many_stocks(
        refs,
        start_date=window.start,
        end_date=window.end,
    )
    if total_rows <= 0:
        raise ValueError("行情数据库没有可用日线，请先同步行情")
    if abort_check is not None and abort_check():
        raise RuntimeError("策略实验已取消")
    return _SnapshotInputs(
        adapter=selected_adapter,
        window=window,
        refs=refs,
        total_rows=total_rows,
        atr_period=atr_period,
    )


def _open_snapshot_buffers(
    root: Path,
    total_rows: int,
    value_ids: tuple[str, ...],
    signal_ids: tuple[str, ...],
) -> _SnapshotBuffers:
    """打开快照各字段的 memmap，写入方按游标偏移填充。"""

    return _SnapshotBuffers(
        bars=_open_snapshot_memmap(
            root / "bars.npy",
            dtype=np.float64,
            shape=(len(_BAR_ARRAY_NAMES), total_rows),
        ),
        dates=_open_snapshot_memmap(root / "dates.npy", dtype=np.int64, shape=(total_rows,)),
        values=_open_snapshot_memmap(
            root / "values.npy",
            dtype=np.float64,
            shape=(len(value_ids), total_rows),
        ),
        signals=_open_snapshot_memmap(
            root / "signals.npy",
            dtype=np.bool_,
            shape=(len(signal_ids), total_rows),
        ),
        required_buy=_open_snapshot_memmap(
            root / "required_buy.npy", dtype=np.bool_, shape=(total_rows,)
        ),
        required_sell=_open_snapshot_memmap(
            root / "required_sell.npy", dtype=np.bool_, shape=(total_rows,)
        ),
    )


def _window_positions(timestamps: pd.Series, window: SnapshotWindow) -> np.ndarray:
    """返回落在快照日期窗口内的行号。"""

    selected = (timestamps >= pd.Timestamp(window.start)) & (timestamps <= pd.Timestamp(window.end))
    return np.flatnonzero(selected.to_numpy(dtype=bool, copy=False))


def _adjusted_metric_frames(
    adapter: BatchMarketDataAdapter,
    frames_batch: Mapping[tuple[str, str], pd.DataFrame],
) -> dict[tuple[str, str], pd.DataFrame]:
    """按除权事件校正这一批行情，指标计算与基准口径共用。"""

    # 指标按除权校正后的价格算，成交价与 ATR 仍用 raw（ATR 的单位是"元"，会和
    # 成交价直接加减运算）。事件跟着这一批行情一次拉回来：逐标的查会在全市场
    # 5000+ 只的规模下变成 5000 次查询。
    action_loader = getattr(adapter, "load_corporate_actions", None)
    actions_by_key = dict(action_loader(frames_batch.keys())) if callable(action_loader) else {}
    return {
        key: mark_adjusted(frame, actions_by_key.get(key, ()))
        for key, frame in frames_batch.items()
    }


def _write_symbol_snapshot_rows(
    buffers: _SnapshotBuffers,
    schema: _SnapshotWriteSchema,
    *,
    cursor: int,
    prepared: pd.DataFrame,
    metric_frame: pd.DataFrame,
    timestamps: pd.Series,
    positions: np.ndarray,
    result_by_formula: Mapping[str, FormulaResult],
) -> int:
    """把一只标的的窗口数据写入快照数组，返回写入后的游标。"""

    length = len(positions)
    end = cursor + length
    buffers.dates[cursor:end] = np.asarray(
        timestamps.iloc[positions].dt.strftime("%Y%m%d"), dtype=np.int64
    )
    for index, column in enumerate(("open", "high", "low", "close")):
        buffers.bars[index, cursor:end] = prepared[column].to_numpy(dtype=float, copy=False)[
            positions
        ]
    buffers.bars[4, cursor:end] = _atr_series(prepared, schema.atr_period)[positions]
    # 基准口径：复权收盘价。metric_frames 已经在上面按事件校正过，
    # 这里只是把同一段窗口搬进快照数组，避免基准再单独做一次复权。
    buffers.bars[5, cursor:end] = metric_frame["close"].to_numpy(dtype=float, copy=False)[positions]
    required_buy_mask = _evaluate_required_mask(
        schema.required_buy_rule, result_by_formula, len(prepared)
    )
    required_sell_mask = _evaluate_required_mask(
        schema.required_sell_rule, result_by_formula, len(prepared)
    )
    buffers.required_buy[cursor:end] = required_buy_mask[positions]
    buffers.required_sell[cursor:end] = required_sell_mask[positions]
    for index, value_id in enumerate(schema.value_ids):
        formula_id, _, value_name = value_id.partition(".")
        value = result_by_formula[formula_id].values.get(value_name)
        value_array = np.asarray(value, dtype=float) if value is not None else None
        buffers.values[index, cursor:end] = (
            value_array[positions]
            if value_array is not None and len(value_array) == len(prepared)
            else np.nan
        )
    for index, signal_id in enumerate(schema.signal_ids):
        formula_id = FORMULA_REGISTRY.signal(signal_id).formula_id
        signal_name = signal_id.split(".", 1)[1]
        signal = result_by_formula[formula_id].signals.get(signal_name)
        signal_array = np.asarray(signal, dtype=bool) if signal is not None else None
        buffers.signals[index, cursor:end] = (
            signal_array[positions]
            if signal_array is not None and len(signal_array) == len(prepared)
            else False
        )
    return end


def _write_snapshot_symbol(
    context: _SnapshotBuildContext,
    state: _SnapshotWriteState,
    ref_by_key: Mapping[tuple[MarketCode, str], StockRef],
    *,
    market: str,
    code: str,
    prepared: pd.DataFrame,
    metric_frame: pd.DataFrame,
) -> Mapping[str, FormulaResult] | None:
    """计算并写入一只标的的快照行，窗口内无数据时返回 None。"""

    timestamps = pd.to_datetime(prepared["date"], errors="coerce")
    positions = _window_positions(timestamps, context.window)
    if len(positions) == 0:
        return None
    result_by_formula = context.memory_cache.get_or_compute(
        metric_frame,
        context.formula_ids,
        market=market,
        code=code,
        persistent_read=False,
        persist=False,
    )
    offset = state.cursor
    state.cursor = _write_symbol_snapshot_rows(
        context.buffers,
        context.schema,
        cursor=offset,
        prepared=prepared,
        metric_frame=metric_frame,
        timestamps=timestamps,
        positions=positions,
        result_by_formula=result_by_formula,
    )
    ref = ref_by_key[(cast(MarketCode, market), code)]
    state.symbol_rows.append(
        {
            "market": market,
            "code": code,
            "instrument_type": str(getattr(ref, "instrument_type", "stock")),
            "board": str(classify_board(market, code) or getattr(ref, "board", "main")),
            "offset": offset,
            "length": len(positions),
            "data_fingerprint": frame_fingerprint(prepared),
        }
    )
    if context.progress_callback is not None and (
        state.group_index % 25 == 0 or state.group_index >= len(context.refs)
    ):
        context.progress_callback(min(state.group_index, len(context.refs)), len(context.refs))
    return result_by_formula


def _write_snapshot_batch(
    context: _SnapshotBuildContext,
    state: _SnapshotWriteState,
    ref_batch: list[StockRef],
    ref_by_key: Mapping[tuple[MarketCode, str], StockRef],
) -> None:
    """写入一批标的的快照行；空批次直接跳过。"""

    combined = context.adapter.read_many_stocks(
        ref_batch,
        start_date=context.window.start,
        end_date=context.window.end,
        warmup_bars=context.warmup_bars,
    )
    if combined.empty:
        state.group_index += len(ref_batch)
        del combined
        return
    prepared_batch = [
        ((str(key[0]), str(key[1])), PortfolioBacktestService._prepare_frame(group))
        for key, group in combined.groupby(["market", "code"], sort=False)
    ]
    frames_batch = dict(prepared_batch)
    metric_frames = _adjusted_metric_frames(context.adapter, frames_batch)
    context.memory_cache.preload(metric_frames, context.formula_ids)
    computed_before = int(context.memory_cache.metrics()["computed"])
    results_batch: dict[tuple[str, str], Mapping[str, FormulaResult]] = {}
    for (market, code), prepared in prepared_batch:
        state.group_index += 1
        if context.abort_check is not None and context.abort_check():
            raise RuntimeError("策略实验已取消")
        result_by_formula = _write_snapshot_symbol(
            context,
            state,
            ref_by_key,
            market=market,
            code=code,
            prepared=prepared,
            metric_frame=metric_frames[(market, code)],
        )
        if result_by_formula is not None:
            results_batch[(market, code)] = result_by_formula
    if (
        context.persist_indicator_cache
        and int(context.memory_cache.metrics()["computed"]) > computed_before
    ):
        context.memory_cache.persist_results(frames_batch, results_batch)
    del results_batch, frames_batch, prepared_batch, combined
    gc.collect()


def _fill_snapshot_batches(
    context: _SnapshotBuildContext,
    state: _SnapshotWriteState,
) -> float:
    """逐批读取行情并计算指标写入快照，返回指标计算耗时（秒）。"""

    ref_by_key = {(ref.market, ref.code): ref for ref in context.refs}
    indicator_compute_started = time.perf_counter()
    if context.progress_callback is not None:
        context.progress_callback(0, len(context.refs))
    for ref_batch in _iter_ref_batches(context.refs):
        if context.abort_check is not None and context.abort_check():
            raise RuntimeError("策略实验已取消")
        _write_snapshot_batch(context, state, ref_batch, ref_by_key)
    return time.perf_counter() - indicator_compute_started


def _flush_snapshot_buffers(buffers: _SnapshotBuffers) -> int:
    """刷新全部 memmap 并返回快照总字节数。"""

    arrays = buffers.arrays()
    for mapped in arrays:
        mapped.flush()
    return sum(int(mapped.nbytes) for mapped in arrays)


def _write_snapshot_manifest(
    root: Path,
    *,
    request: DiscoveryRequest,
    refs: Sequence[StockRef],
    value_ids: tuple[str, ...],
    signal_ids: tuple[str, ...],
    window: SnapshotWindow,
    symbol_rows: list[dict[str, object]],
    snapshot_started: float,
    indicator_compute_seconds: float,
    snapshot_bytes: int,
    warmup_bars: int,
    total_rows: int,
    cache_metrics: Mapping[str, int | float],
) -> None:
    """写出 manifest.json，记录窗口、缓存统计与逐标的偏移。"""

    (root / "manifest.json").write_text(
        json.dumps(
            {
                "version": _SNAPSHOT_VERSION,
                "total_candidates": len(refs),
                "value_ids": list(value_ids),
                "signal_ids": list(signal_ids),
                "required_buy_conditions": [
                    _condition_to_dict(condition) for condition in request.required_buy_conditions
                ],
                "required_sell_conditions": [
                    _condition_to_dict(condition) for condition in request.required_sell_conditions
                ],
                "build_metadata": {
                    "snapshot_seconds": time.perf_counter() - snapshot_started,
                    "indicator_compute_seconds": indicator_compute_seconds,
                    "indicator_cache_lookups": cache_metrics["lookups"],
                    "indicator_cache_hits": cache_metrics["hits"],
                    "indicator_cache_misses": cache_metrics["misses"],
                    "indicator_persistent_hits": cache_metrics["persistent_hits"],
                    "indicator_computed": cache_metrics["computed"],
                    "indicator_cache_hit_rate": cache_metrics["hit_rate"],
                    "indicator_persistent_read_seconds": (
                        float(cache_metrics["persistent_read_time_ms"]) / 1000.0
                    ),
                    "indicator_persistent_write_seconds": (
                        float(cache_metrics["persistent_write_time_ms"]) / 1000.0
                    ),
                    "snapshot_start_date": window.start.isoformat(),
                    "snapshot_end_date": window.end.isoformat(),
                    "snapshot_rows": total_rows,
                    "snapshot_batch_size": SNAPSHOT_SYMBOL_BATCH_SIZE,
                    "warmup_bars": warmup_bars,
                    "snapshot_bytes": snapshot_bytes,
                },
                "symbols": symbol_rows,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


def _write_snapshot(
    root: Path,
    store: MarketDataStore,
    request: DiscoveryRequest,
    *,
    adapter: MarketDataAdapter | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    abort_check: Callable[[], bool] | None = None,
    persist_indicator_cache: bool = True,
) -> None:
    snapshot_started = time.perf_counter()
    inputs = _resolve_snapshot_inputs(store, request, adapter, abort_check)
    catalog = default_indicator_catalog()
    # Warm every numeric output, not just the rankable ones. Snapshot columns
    # are a compute cache: a candidate may legitimately reference a price-scaled
    # value in a condition ("close 上穿 MA20") even though that value must never
    # be mined into a cross-stock threshold.
    value_ids = tuple(catalog.value_ids)
    signal_ids = tuple(catalog.signal_ids)
    formula_ids = tuple(FORMULA_REGISTRY.all_formula_ids())
    buffers = _open_snapshot_buffers(root, inputs.total_rows, value_ids, signal_ids)
    schema = _SnapshotWriteSchema(
        atr_period=inputs.atr_period,
        value_ids=value_ids,
        signal_ids=signal_ids,
        required_buy_rule=_required_rule(request.required_buy_conditions),
        required_sell_rule=_required_rule(request.required_sell_conditions),
    )
    # 指纹取自"窗口 + 预热"这份 frame，跟组合回测读的是同一份。早先为了对齐"用全
    # 历史复核"的回测，这里会先把全历史整读一遍来算指纹——多一次全市场扫描，而现在
    # 回测本身也只读窗口，那份指纹反而是唯一对不上的东西。
    warmup_bars = _snapshot_warmup_bars()
    memory_cache = IndicatorCache(
        store,
        persist_writes=persist_indicator_cache,
        max_memory_entries=max(128, len(formula_ids) * 64),
    )
    context = _SnapshotBuildContext(
        adapter=inputs.adapter,
        window=inputs.window,
        refs=inputs.refs,
        buffers=buffers,
        schema=schema,
        formula_ids=formula_ids,
        memory_cache=memory_cache,
        persist_indicator_cache=persist_indicator_cache,
        progress_callback=progress_callback,
        abort_check=abort_check,
        warmup_bars=warmup_bars,
    )
    state = _SnapshotWriteState()
    indicator_compute_seconds = _fill_snapshot_batches(context, state)
    if state.cursor != inputs.total_rows:
        raise RuntimeError(
            f"策略实验行情快照行数不一致，预期 {inputs.total_rows}，实际 {state.cursor}"
        )
    if progress_callback is not None and state.symbol_rows:
        progress_callback(len(inputs.refs), len(inputs.refs))
    snapshot_bytes = _flush_snapshot_buffers(buffers)
    del buffers
    gc.collect()
    _write_snapshot_manifest(
        root,
        request=request,
        refs=inputs.refs,
        value_ids=value_ids,
        signal_ids=signal_ids,
        window=inputs.window,
        symbol_rows=state.symbol_rows,
        snapshot_started=snapshot_started,
        indicator_compute_seconds=indicator_compute_seconds,
        snapshot_bytes=snapshot_bytes,
        warmup_bars=warmup_bars,
        total_rows=inputs.total_rows,
        cache_metrics=memory_cache.metrics(),
    )
