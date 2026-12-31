"""Versioned, persistent cache for deterministic built-in formula results."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from threading import RLock

import pandas as pd

from aquest.formulas.custom import (
    ParsedFormula,
    evaluate_custom_formula,
    resolve_formula_parameters,
)
from aquest.formulas.registry import FORMULA_REGISTRY, FormulaDefinition, FormulaRegistry
from aquest.formulas.types import FormulaResult
from aquest.market_data.adjustment import frame_adjust_version
from aquest.market_data.models import InstrumentRef, StockRef
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_indicator_cache import _ADJUST_VERSION_MARKER

from .cache_codec import (
    _chunk_length as _chunk_length,
)
from .cache_codec import (
    _chunk_offset as _chunk_offset,
)
from .cache_codec import (
    _deserialize_arrays as _deserialize_arrays,
)
from .cache_codec import (
    _json_names as _json_names,
)
from .cache_codec import (
    _row_end as _row_end,
)
from .cache_codec import (
    _row_ends_at as _row_ends_at,
)
from .cache_codec import (
    _serialize_arrays as _serialize_arrays,
)
from .cache_codec import (
    _tail_slice as _tail_slice,
)
from .cache_codec import (
    merge_results as merge_results,
)
from .cache_keys import (
    _CUSTOM_ENGINE_VERSION as _CUSTOM_ENGINE_VERSION,
)
from .cache_keys import (
    _DEFAULT_PRICE_BASIS as _DEFAULT_PRICE_BASIS,
)
from .cache_keys import (
    _FINGERPRINT_COLUMNS as _FINGERPRINT_COLUMNS,
)
from .cache_keys import (
    _MAX_CACHE_BLOB_BYTES as _MAX_CACHE_BLOB_BYTES,
)
from .cache_keys import (
    _OPTIONAL_FINGERPRINT_COLUMNS as _OPTIONAL_FINGERPRINT_COLUMNS,
)
from .cache_keys import (
    _TIMEFRAME as _TIMEFRAME,
)
from .cache_keys import (
    _VALUE_DTYPE as _VALUE_DTYPE,
)
from .cache_keys import (
    INDICATOR_CACHE_WARMUP_BARS as INDICATOR_CACHE_WARMUP_BARS,
)
from .cache_keys import (
    Chunk as Chunk,
)
from .cache_keys import (
    _CacheKey as _CacheKey,
)
from .cache_keys import (
    _chunk_plan as _chunk_plan,
)
from .cache_keys import (
    _CustomCacheKey as _CustomCacheKey,
)
from .cache_keys import (
    _date_bounds as _date_bounds,
)
from .cache_keys import (
    _fingerprint_row_hashes as _fingerprint_row_hashes,
)
from .cache_keys import (
    _frame_row_hashes as _frame_row_hashes,
)
from .cache_keys import (
    _make_chunk as _make_chunk,
)
from .cache_keys import (
    _price_basis as _price_basis,
)
from .cache_keys import (
    _revision_bar_count as _revision_bar_count,
)
from .cache_keys import (
    chunk_data_fingerprint as chunk_data_fingerprint,
)
from .cache_keys import (
    chunk_source_hash as chunk_source_hash,
)
from .cache_keys import (
    frame_fingerprint as frame_fingerprint,
)
from .cache_keys import (
    frame_prefix_fingerprints as frame_prefix_fingerprints,
)
from .cache_persistence import _CachePersistenceMixin


def _group_preload_rows(
    rows: Sequence[Mapping[str, object]],
) -> dict[tuple[str, ...], list[dict[str, object]]]:
    """按缓存键分组批量读回的持久化行。"""

    grouped: dict[tuple[str, ...], list[dict[str, object]]] = {}
    for row in rows:
        grouped.setdefault(
            (
                str(row["market"]),
                str(row["code"]),
                str(row["timeframe"]),
                str(row["price_basis"]),
                str(row["formula_id"]),
                str(row["formula_version"]),
                str(row["data_fingerprint"]),
            ),
            [],
        ).append(dict(row))
    return grouped


class IndicatorCache(_CachePersistenceMixin):
    """Cache built-in formula arrays in memory and, when available, PostgreSQL."""

    def __init__(
        self,
        store: MarketDataStore | None = None,
        *,
        registry: FormulaRegistry | None = None,
        max_memory_entries: int = 128,
        persist_writes: bool = True,
    ) -> None:
        if isinstance(max_memory_entries, bool) or max_memory_entries < 1:
            raise ValueError("指标缓存内存条目上限必须大于 0")
        self._store = store
        self._persist_writes = persist_writes
        self._registry = registry or FORMULA_REGISTRY
        self._memory: OrderedDict[
            _CacheKey | _CustomCacheKey, tuple[FormulaResult, date | None]
        ] = OrderedDict()
        self._max_memory_entries = max_memory_entries
        self._revisions: dict[tuple[str, str], str] = {}
        self._lock = RLock()
        self._hits = 0
        self._misses = 0
        self._persistent_hits = 0
        self._computed = 0
        self._compute_time_ms = 0.0
        self._persistent_read_time_ms = 0.0
        self._persistent_write_time_ms = 0.0
        self._latency_samples: deque[float] = deque(maxlen=512)

    def clear_memory(self) -> None:
        """Drop in-process results after the underlying market data changes."""

        with self._lock:
            self._memory.clear()
            self._revisions.clear()

    def warm_revisions(self, refs: Iterable[tuple[str, str]]) -> None:
        """Pre-fetch per-instrument data revisions in one store round-trip."""

        if self._store is None:
            return
        pending = [
            (str(market).strip().upper(), str(code).strip())
            for market, code in refs
            if (str(market).strip().upper(), str(code).strip()) not in self._revisions
        ]
        if not pending:
            return
        try:
            fetched = self._store.data_revisions(pending)
        except (AttributeError, RuntimeError, OSError):
            return
        with self._lock:
            self._revisions.update(fetched)

    def refresh_revisions(self, refs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """Force-refresh revisions and return this call's snapshot."""
        if self._store is None:
            return {}
        normalized = [(str(market).strip().upper(), str(code).strip()) for market, code in refs]
        try:
            fetched = self._store.data_revisions(normalized)
        except (AttributeError, RuntimeError, OSError):
            return {}
        with self._lock:
            self._revisions.update(fetched)
        return fetched

    def bar_year_revisions(self) -> dict[tuple[str, str], list[tuple[int, int]]]:
        if self._store is None:
            return {}
        try:
            return self._store.bar_year_revisions()
        except (AttributeError, RuntimeError, OSError):
            return {}

    def revision_for(
        self, market: str, code: str, frame: pd.DataFrame, *, snapshot: str | None = None
    ) -> str:
        if snapshot is None:
            return self._revision(market, code, frame)
        adjustment = frame_adjust_version(frame)
        return f"{snapshot}{_ADJUST_VERSION_MARKER}{adjustment}" if adjustment else snapshot

    def bar_counts_before(
        self, instruments: Iterable[InstrumentRef | StockRef], *, before_date: date
    ) -> dict[tuple[str, str], int]:
        """每个标的在 ``before_date`` 之前已有的根数——分块偏移的起点。

        缓存块的 ``bar_offset`` 以**全历史**为坐标系（见 :meth:`_decode_chunks`），预计算
        从窗口第一年按 0 起算的话，链尾永远到不了全历史根数，请求路径就一次都命中不了。
        """

        if self._store is None:
            return {}
        requested = list(instruments)
        if not requested:
            return {}
        return self._store.count_bars_before(requested, before_date=before_date)

    def cached_chunk_index(
        self,
        refs: Iterable[tuple[str, str]],
        formula_ids: Iterable[str],
        *,
        timeframe: str = _TIMEFRAME,
        price_basis: str = _DEFAULT_PRICE_BASIS,
    ) -> dict[tuple[str, str, str], list[dict[str, object]]]:
        """Read lightweight annual-cache metadata for the requested formulas."""

        if self._store is None:
            return {}
        definitions = {formula_id: self._registry.formula(formula_id) for formula_id in formula_ids}
        keys = [
            {
                "market": str(market).strip().upper(),
                "code": str(code).strip(),
                "timeframe": timeframe,
                "price_basis": price_basis,
                "formula_id": formula_id,
                "formula_version": definition.cache_version,
            }
            for market, code in refs
            for formula_id, definition in definitions.items()
        ]
        if not keys:
            return {}
        try:
            rows = self._store.indicator_cache_chunk_index(keys)
        except (AttributeError, RuntimeError, OSError):
            return {}
        grouped: dict[tuple[str, str, str], list[dict[str, object]]] = {}
        for row in rows:
            key = (
                str(row["market"]).strip().upper(),
                str(row["code"]).strip(),
                str(row["formula_id"]),
            )
            grouped.setdefault(key, []).append(row)
        return grouped

    def retag_cached_chunks(self, entries: Iterable[Mapping[str, object]]) -> None:
        if not self._persist_writes or self._store is None:
            return
        try:
            self._store.retag_indicator_cache_chunks(entries)
        except (AttributeError, RuntimeError, OSError):
            return

    def _revision(self, market: str, code: str, frame: pd.DataFrame) -> str:
        """Resolve the revision identifying one instrument's bar series.

        含 ``adjust_version`` 的 frame 拿到的修订号会带上事件版本后缀。行情本身的
        标的级版本号对"事件补录 / 修正"完全无感 —— 一行 bar 都没变，但复权后的指标
        序列会变。不区分的话，复权口径和 raw 口径的指标会共用同一个缓存 key 互相
        覆盖，而且两边算出来的都是合法指标值，错缓存不会以任何形式暴露。
        """

        adjust_version = frame_adjust_version(frame)
        # 缓存里只存"标的级"版本号，事件版本后缀在返回时才拼上。这样批量预热
        # （warm_revisions / refresh_revisions 拿到的是同一份标的级版本号）能直接
        # 命中，不会被每种 adjust_version 切成互不相干的条目。
        key = (market.strip().upper(), code.strip())
        with self._lock:
            cached = self._revisions.get(key)
        revision: str | None
        if cached is not None:
            revision = cached
        else:
            revision = None
            if self._store is not None and key[0] and key[1]:
                try:
                    revision = self._store.data_revision(key[0], key[1])
                except (AttributeError, RuntimeError, OSError):
                    revision = None
            if not revision:
                # 拿不到版本号时退化为帧指纹：缓存退回"同一窗口才命中"，结果仍然正确。
                return frame_fingerprint(frame)
            with self._lock:
                self._revisions[key] = revision
        if adjust_version:
            revision = f"{revision}{_ADJUST_VERSION_MARKER}{adjust_version}"
        return revision

    def get_or_compute_custom(
        self,
        frame: pd.DataFrame,
        parsed: ParsedFormula,
        parameter_values: Mapping[str, float] | None,
        *,
        market: str = "",
        code: str = "",
        timeframe: str = _TIMEFRAME,
    ) -> dict[str, FormulaResult]:
        started = time.perf_counter()
        try:
            return self._get_or_compute_custom(
                frame,
                parsed,
                parameter_values,
                market=market,
                code=code,
                timeframe=timeframe,
            )
        finally:
            self._record_latency(started)

    def _get_or_compute_custom(
        self,
        frame: pd.DataFrame,
        parsed: ParsedFormula,
        parameter_values: Mapping[str, float] | None,
        *,
        market: str = "",
        code: str = "",
        timeframe: str = _TIMEFRAME,
    ) -> dict[str, FormulaResult]:
        """Load or calculate a custom formula for one resolved parameter set."""

        parameters = resolve_formula_parameters(parsed, parameter_values)
        revision = self._revision(market, code, frame)
        normalized_market = market.strip().upper()
        normalized_code = code.strip()
        price_basis = _price_basis(frame)
        start, end = _date_bounds(frame)
        target_length = len(frame)
        parameter_json = json.dumps(
            parameters,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        key = _CustomCacheKey(
            market=normalized_market,
            code=normalized_code,
            timeframe=timeframe,
            price_basis=price_basis,
            formula_hash=_formula_hash(parsed),
            parameter_hash=hashlib.sha256(parameter_json.encode("utf-8")).hexdigest(),
            engine_version=_CUSTOM_ENGINE_VERSION,
            data_revision=revision,
        )
        cached = self._memory_get(key, end)
        sliced = _tail_slice(cached, target_length) if cached is not None else None
        if sliced is not None:
            return {"custom": sliced}

        row = self._persistent_custom_get(key)
        decoded = (
            self._decode_custom_persistent(row, parsed, parameters)
            if row is not None and _row_ends_at(row, end)
            else None
        )
        result = _tail_slice(decoded, target_length) if decoded is not None else None
        if result is not None and decoded is not None:
            self._memory_put(key, decoded, end)
            with self._lock:
                self._hits += 1
                self._persistent_hits += 1
            return {"custom": result}

        with self._lock:
            self._misses += 1
        started = time.perf_counter()
        result = evaluate_custom_formula(parsed, frame.copy(deep=True), parameters)
        self._record_phase("_compute_time_ms", started)
        with self._lock:
            self._computed += 1
        bar_count = _revision_bar_count(revision)
        if bar_count is None or bar_count == target_length:
            self._memory_put(key, result, end)
            self._persistent_put_custom(key, parsed, parameter_json, result, start, end)
        return {"custom": result}

    def stale_symbols(
        self,
        formula_ids: Iterable[str],
    ) -> set[tuple[str, str]] | None:
        """Instruments whose cache is missing or outdated, or None if unknown.

        返回 None 表示「无从判断」（没有持久化层、公式未注册或查询失败），
        调用方此时应当按全量处理，不能把空集合当成「都已缓存」。

        判据要把公式的「当前口径版本」一起带上：只比数据版本号的话，改了指标
        口径（bump `cache_version`）但行情未变的标的会被当成已缓存，增量预计算
        整批跳过。
        """

        if self._store is None:
            return None
        requested = tuple(dict.fromkeys(formula_ids))
        if not requested:
            return set()
        try:
            versions = {
                formula_id: self._registry.formula(formula_id).cache_version
                for formula_id in requested
            }
        except KeyError:
            return None
        try:
            return self._store.stale_indicator_symbols(versions)
        except (AttributeError, RuntimeError, OSError):
            return None

    def preload(
        self,
        frames: Mapping[tuple[str, str], pd.DataFrame],
        formula_ids: Iterable[str],
        *,
        timeframe: str = _TIMEFRAME,
    ) -> int:
        """Load many existing built-in cache rows with one persistent read."""

        requested = tuple(dict.fromkeys(formula_ids))
        if not requested or not frames:
            return 0
        self.warm_revisions(frames.keys())
        definitions = {formula_id: self._registry.formula(formula_id) for formula_id in requested}
        pending = self._preload_pending(frames, requested, definitions, timeframe)
        if self._store is None or not pending:
            return 0
        try:
            started = time.perf_counter()
            try:
                rows = self._store.read_indicator_caches_batch(
                    [
                        {
                            "market": key.market,
                            "code": key.code,
                            "timeframe": key.timeframe,
                            "price_basis": key.price_basis,
                            "formula_id": key.formula_id,
                            "formula_version": key.formula_version,
                            "data_fingerprint": key.data_revision,
                        }
                        for key, _, _ in pending
                    ]
                )
            finally:
                self._record_phase("_persistent_read_time_ms", started)
        except RuntimeError:
            return 0
        grouped = _group_preload_rows(rows)
        return self._apply_preloaded_rows(pending, grouped)

    def _preload_pending(
        self,
        frames: Mapping[tuple[str, str], pd.DataFrame],
        requested: tuple[str, ...],
        definitions: Mapping[str, FormulaDefinition],
        timeframe: str,
    ) -> list[tuple[_CacheKey, FormulaDefinition, int | None]]:
        """构造内存未命中、需要持久化读取的缓存键列表。"""

        pending: list[tuple[_CacheKey, FormulaDefinition, int | None]] = []
        for (market, code), frame in frames.items():
            revision = self._revision(str(market), str(code), frame)
            price_basis = _price_basis(frame)
            for formula_id in requested:
                key = _CacheKey(
                    market=str(market).strip().upper(),
                    code=str(code).strip(),
                    timeframe=timeframe,
                    price_basis=price_basis,
                    formula_id=formula_id,
                    formula_version=definitions[formula_id].cache_version,
                    data_revision=revision,
                )
                if self._memory_get(key) is None:
                    pending.append((key, definitions[formula_id], _revision_bar_count(revision)))
        return pending

    def _apply_preloaded_rows(
        self,
        pending: Sequence[tuple[_CacheKey, FormulaDefinition, int | None]],
        grouped: Mapping[tuple[str, ...], list[dict[str, object]]],
    ) -> int:
        """解码并写入内存缓存，返回成功加载的公式数量。"""

        loaded = 0
        for key, definition, expected_length in pending:
            chunk_rows = grouped.get(
                (
                    key.market,
                    key.code,
                    key.timeframe,
                    key.price_basis,
                    key.formula_id,
                    key.formula_version,
                    key.data_revision,
                )
            )
            last = chunk_rows[-1] if chunk_rows else None
            result = self._decode_chunks(
                chunk_rows or [],
                definition,
                _row_end(last) if last else None,
                total_length=expected_length,
            )
            if result is None:
                continue
            self._memory_put(key, result, _row_end(last) if last else None)
            with self._lock:
                self._hits += 1
                self._persistent_hits += 1
            loaded += 1
        return loaded

    def get_or_compute(
        self,
        frame: pd.DataFrame,
        formula_ids: Iterable[str],
        *,
        market: str = "",
        code: str = "",
        timeframe: str = _TIMEFRAME,
        persistent_read: bool = True,
        persist: bool = True,
    ) -> dict[str, FormulaResult]:
        started = time.perf_counter()
        try:
            return self._get_or_compute(
                frame,
                formula_ids,
                market=market,
                code=code,
                timeframe=timeframe,
                persistent_read=persistent_read,
                persist=persist,
            )
        finally:
            self._record_latency(started)

    def _load_persistent_missing(
        self,
        missing: Mapping[str, _CacheKey],
        persistent_rows: Mapping[str, list[dict[str, object]]],
        definitions: Mapping[str, FormulaDefinition],
        *,
        end: date | None,
        target_length: int,
        revision: str,
        results: dict[str, FormulaResult],
    ) -> list[str]:
        """从持久化分块恢复缺失公式，返回仍需计算的公式列表。"""

        to_compute: list[str] = []
        for formula_id, key in missing.items():
            rows = persistent_rows.get(formula_id) or []
            # 缓存存的是一段连续序列，只有当请求区间正好是它的后缀时才可切片复用。
            decoded = self._decode_chunks(
                rows,
                definitions[formula_id],
                end,
                total_length=_revision_bar_count(revision),
            )
            sliced = _tail_slice(decoded, target_length) if decoded is not None else None
            if sliced is not None and decoded is not None:
                self._memory_put(key, decoded, end)
                with self._lock:
                    self._hits += 1
                    self._persistent_hits += 1
                results[formula_id] = sliced
                continue
            to_compute.append(formula_id)
            with self._lock:
                self._misses += 1
        return to_compute

    def _compute_missing_formulas(
        self,
        to_compute: Sequence[str],
        keys: Mapping[str, _CacheKey],
        definitions: Mapping[str, FormulaDefinition],
        frame: pd.DataFrame,
        results: dict[str, FormulaResult],
        *,
        start: date | None,
        end: date | None,
        full_history: bool,
        chunks: tuple[Chunk, ...],
    ) -> list[tuple[_CacheKey, FormulaResult, date | None, date | None, tuple[Chunk, ...]]]:
        """计算缺失公式并记录需要持久化的条目。"""

        computed_entries: list[
            tuple[_CacheKey, FormulaResult, date | None, date | None, tuple[Chunk, ...]]
        ] = []
        for formula_id in to_compute:
            key = keys[formula_id]
            definition = definitions[formula_id]
            started = time.perf_counter()
            result = definition.calculate(frame.copy(deep=True))
            self._record_phase("_compute_time_ms", started)
            with self._lock:
                self._computed += 1
            # 只缓存完整序列：窗口结果按同一个键存进去会污染后续更长的请求。
            if full_history:
                self._memory_put(key, result, end)
                computed_entries.append((key, result, start, end, chunks))
            results[formula_id] = result
        return computed_entries

    def _get_or_compute(
        self,
        frame: pd.DataFrame,
        formula_ids: Iterable[str],
        *,
        market: str = "",
        code: str = "",
        timeframe: str = _TIMEFRAME,
        persistent_read: bool = True,
        persist: bool = True,
    ) -> dict[str, FormulaResult]:
        """Load or calculate each requested built-in formula for one series."""

        requested = tuple(dict.fromkeys(formula_ids))
        if not requested:
            return {}
        normalized_market = market.strip().upper()
        normalized_code = code.strip()
        revision = self._revision(market, code, frame)
        price_basis = _price_basis(frame)
        start, end = _date_bounds(frame)
        target_length = len(frame)
        definitions = {formula_id: self._registry.formula(formula_id) for formula_id in requested}
        keys = {
            formula_id: _CacheKey(
                market=normalized_market,
                code=normalized_code,
                timeframe=timeframe,
                price_basis=price_basis,
                formula_id=formula_id,
                formula_version=definitions[formula_id].cache_version,
                data_revision=revision,
            )
            for formula_id in requested
        }
        results: dict[str, FormulaResult] = {}
        missing: dict[str, _CacheKey] = {}
        for formula_id in requested:
            cached = self._memory_get(keys[formula_id], end)
            sliced = _tail_slice(cached, target_length) if cached is not None else None
            if sliced is not None:
                results[formula_id] = sliced
                continue
            missing[formula_id] = keys[formula_id]

        # 只取覆盖请求窗口的那几块：读最近 250 根不必把 5 年的 blob 都读出来。
        persistent_rows = (
            self._persistent_get_many(missing, min_end_date=start) if persistent_read else {}
        )
        to_compute = self._load_persistent_missing(
            missing,
            persistent_rows,
            definitions,
            end=end,
            target_length=target_length,
            revision=revision,
            results=results,
        )
        # 版本号拿不到时键已绑定窗口（帧指纹），缓存同样安全；拿得到时只有
        # 完整序列可缓存，否则窗口结果会污染后续更长的请求。
        full_history = _revision_bar_count(revision) is None or (
            _revision_bar_count(revision) == target_length
        )
        chunks = _chunk_plan(frame)
        computed_entries = self._compute_missing_formulas(
            to_compute,
            keys,
            definitions,
            frame,
            results,
            start=start,
            end=end,
            full_history=full_history,
            chunks=chunks,
        )
        # persist_results() is the explicit chunk-write API used by precompute;
        # ordinary requests may only persist a complete instrument history.
        if persist and full_history:
            self._persistent_put_many(computed_entries)
        return results

    def persist_results(
        self,
        frames: Mapping[tuple[str, str], pd.DataFrame],
        results_by_key: Mapping[tuple[str, str], Mapping[str, FormulaResult]],
        *,
        timeframe: str = _TIMEFRAME,
        chunks_by_key: Mapping[tuple[str, str], tuple[Chunk, ...]] | None = None,
        data_fingerprint_overrides: Mapping[tuple[str, str], str] | None = None,
        preserve_other_chunks: bool = False,
    ) -> None:
        """Persist many already-computed results in one database write.

        `chunks_by_key` 让调用方直接给出分块位置：预计算是逐年算完就落库的，
        它知道每一年在全历史中的偏移，无需再凑出一条完整序列去推断块边界。
        """

        if self._store is None or not results_by_key:
            return
        pending: list[
            tuple[_CacheKey, FormulaResult, date | None, date | None, tuple[Chunk, ...]]
        ] = []
        for (market, code), results in results_by_key.items():
            frame = frames.get((market, code))
            if frame is None or not results:
                continue
            revision = (data_fingerprint_overrides or {}).get((market, code))
            if revision is None:
                revision = self._revision(str(market), str(code), frame)
            price_basis = _price_basis(frame)
            start, end = _date_bounds(frame)
            chunks = (chunks_by_key or {}).get((market, code)) or _chunk_plan(frame)
            for formula_id, result in results.items():
                definition = self._registry.formula(formula_id)
                if not result.sufficient_data:
                    continue
                pending.append(
                    (
                        _CacheKey(
                            market=str(market).strip().upper(),
                            code=str(code).strip(),
                            timeframe=timeframe,
                            price_basis=price_basis,
                            formula_id=formula_id,
                            formula_version=definition.cache_version,
                            data_revision=revision,
                        ),
                        result,
                        start,
                        end,
                        chunks,
                    )
                )
        self._persistent_put_many(pending, preserve_other_chunks=preserve_other_chunks)

    def metrics(self) -> dict[str, int | float]:
        """Return lightweight counters for benchmark and operational checks."""

        with self._lock:
            lookups = self._hits + self._misses
            samples = sorted(self._latency_samples)
            p50 = _percentile(samples, 0.50)
            p95 = _percentile(samples, 0.95)
            return {
                "lookups": lookups,
                "hits": self._hits,
                "misses": self._misses,
                "persistent_hits": self._persistent_hits,
                "computed": self._computed,
                "hit_rate": self._hits / lookups if lookups else 0.0,
                "p50_ms": p50,
                "p95_ms": p95,
                "compute_time_ms": self._compute_time_ms,
                "persistent_read_time_ms": self._persistent_read_time_ms,
                "persistent_write_time_ms": self._persistent_write_time_ms,
            }

    def status(self) -> dict[str, object]:
        """Return memory counters plus persistent cache size metadata."""

        with self._lock:
            memory_entries = len(self._memory)
        persistent = self._store.indicator_cache_status() if self._store is not None else {}
        return {**self.metrics(), "memory_entries": memory_entries, "persistent": persistent}

    def _memory_get(
        self,
        key: _CacheKey | _CustomCacheKey,
        end: date | None = None,
    ) -> FormulaResult | None:
        # 缓存里存的是以 `end` 收尾的序列。只按 key（标的+公式+版本号）命中会
        # 拿最新一段去切一个历史窗口的尾部——长度够但内容全错，所以必须对齐
        # 结束日期，和持久层的判定保持一致。
        with self._lock:
            entry = self._memory.get(key)
            if entry is None:
                return None
            result, stored_end = entry
            if end is not None and stored_end is not None and stored_end != end:
                return None
            self._memory.move_to_end(key)
            self._hits += 1
            return result

    def _memory_put(
        self,
        key: _CacheKey | _CustomCacheKey,
        result: FormulaResult,
        end: date | None = None,
    ) -> None:
        with self._lock:
            self._memory[key] = (result, end)
            self._memory.move_to_end(key)
            while len(self._memory) > self._max_memory_entries:
                self._memory.popitem(last=False)


def _formula_hash(parsed: ParsedFormula) -> str:
    source = parsed.source.strip().replace("\r\n", "\n")
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _percentile(samples: list[float], quantile: float) -> float:
    if not samples:
        return 0.0
    index = min(len(samples) - 1, int((len(samples) - 1) * quantile))
    return float(samples[index])
