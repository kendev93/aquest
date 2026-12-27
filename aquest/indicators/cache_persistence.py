"""Persistent read/write codecs for the indicator cache."""

from __future__ import annotations

import json
import time
from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from datetime import date
from threading import RLock
from typing import cast

import numpy as np

from aquest.formulas.custom import ParsedFormula, required_bars_for_parameters
from aquest.formulas.registry import FormulaDefinition, FormulaRegistry
from aquest.formulas.types import FormulaResult
from aquest.market_data.store import MarketDataStore

from .cache_codec import (
    _chunk_length,
    _chunk_offset,
    _deserialize_arrays,
    _json_names,
    _row_ends_at,
    _serialize_arrays,
    merge_results,
)
from .cache_keys import _VALUE_DTYPE, Chunk, _CacheKey, _CustomCacheKey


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


class _CachePersistenceMixin(_IndicatorCacheBase):
    """PostgreSQL-backed persistence for built-in and custom indicator results."""

    def _persistent_get_many(
        self,
        keys: dict[str, _CacheKey],
        *,
        min_end_date: date | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        if self._store is None or not keys:
            return {}
        first = next(iter(keys.values()))
        try:
            started = time.perf_counter()
            try:
                return self._store.read_indicator_caches(
                    market=first.market,
                    code=first.code,
                    timeframe=first.timeframe,
                    price_basis=first.price_basis,
                    data_fingerprint=first.data_revision,
                    formula_versions={
                        formula_id: key.formula_version for formula_id, key in keys.items()
                    },
                    min_end_date=min_end_date,
                )
            finally:
                self._record_phase("_persistent_read_time_ms", started)
        except RuntimeError:
            return {}

    def _persistent_custom_get(self, key: _CustomCacheKey) -> dict[str, object] | None:
        if self._store is None or not key.market or not key.code:
            return None
        try:
            started = time.perf_counter()
            try:
                return self._store.read_custom_indicator_cache(
                    market=key.market,
                    code=key.code,
                    timeframe=key.timeframe,
                    price_basis=key.price_basis,
                    formula_hash=key.formula_hash,
                    parameter_hash=key.parameter_hash,
                    engine_version=key.engine_version,
                    data_fingerprint=key.data_revision,
                )
            finally:
                self._record_phase("_persistent_read_time_ms", started)
        except RuntimeError:
            return None

    def _decode_chunks(
        self,
        rows: Sequence[Mapping[str, object]],
        definition: FormulaDefinition,
        end: date | None,
        total_length: int | None = None,
    ) -> FormulaResult | None:
        """Reassemble the cached chunks that cover the requested window.

        任一块缺失、长度对不上或末块日期不是请求的结束日，都按未命中处理——
        宁可重算也不要拿一条拼接错误的历史序列去回测。
        """

        if not rows:
            return None
        ordered = sorted(rows, key=_chunk_offset)
        pieces: list[FormulaResult] = []
        cursor: int | None = None
        for row in ordered:
            offset = _chunk_offset(row)
            length = _chunk_length(row)
            if offset < 0 or length <= 0:
                return None
            if cursor is None:
                cursor = offset
            elif offset != cursor:
                return None
            piece = self._decode_persistent(row, definition)
            if piece is None:
                return None
            pieces.append(piece)
            cursor = offset + length
        if cursor is None:
            return None
        if total_length is not None and cursor != total_length:
            return None
        if not _row_ends_at(ordered[-1], end):
            return None
        return merge_results(pieces)

    def _decode_persistent(
        self,
        row: Mapping[str, object] | None,
        definition: FormulaDefinition,
    ) -> FormulaResult | None:
        if row is None:
            return None
        try:
            data_length = int(cast(int, row["data_length"]))
        except (TypeError, ValueError):
            return None
        if data_length <= 0:
            return None
        try:
            signal_names = tuple(signal.id.split(".", 1)[1] for signal in definition.signals)
            # 落库是 float32，读回来统一升成 float64，下游不必感知存储精度。
            values = _deserialize_arrays(
                row["values_blob"],
                definition.value_names,
                dtype=float,
                data_length=data_length,
            )
            signals = _deserialize_arrays(
                row["signals_blob"],
                signal_names,
                dtype=bool,
                data_length=data_length,
            )
            return FormulaResult.build(
                formula_id=definition.id,
                display_name=definition.display_name,
                minimum_bars=definition.minimum_bars,
                recommended_bars=definition.recommended_bars,
                data_length=data_length,
                values=values,
                signals=signals,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            # A corrupt or incomplete derived row is a cache miss. The source
            # market data remains authoritative and will be recalculated.
            return None

    def _persistent_put_many(
        self,
        entries: Sequence[
            tuple[_CacheKey, FormulaResult, date | None, date | None, tuple[Chunk, ...]]
        ],
        *,
        preserve_other_chunks: bool = False,
    ) -> None:
        if not self._persist_writes or self._store is None or not entries:
            return
        pending: list[dict[str, object]] = []
        for key, result, start, end, chunks in entries:
            if not key.market or not key.code or not result.sufficient_data:
                continue
            definition = self._registry.formula(key.formula_id)
            values = {name: np.asarray(value) for name, value in result.values.items()}
            signals = {name: np.asarray(signal) for name, signal in result.signals.items()}
            signal_names = tuple(signal.id.split(".", 1)[1] for signal in definition.signals)
            # 拿不到日期分块信息（例如调用方只给了结果）时退回整条单块写入。
            plan = chunks or (Chunk(0, result.data_length, start, end),)
            for chunk in plan:
                if chunk.length <= 0 or chunk.offset + chunk.length > result.data_length:
                    continue
                stop = chunk.offset + chunk.length
                pending.append(
                    {
                        "market": key.market,
                        "code": key.code,
                        "timeframe": key.timeframe,
                        "price_basis": key.price_basis,
                        "formula_id": key.formula_id,
                        "formula_version": key.formula_version,
                        "data_fingerprint": key.data_revision,
                        "bar_offset": chunk.store_offset,
                        "data_start": chunk.start,
                        "data_end": chunk.end,
                        "data_length": chunk.length,
                        "values_blob": _serialize_arrays(
                            {name: value[chunk.offset : stop] for name, value in values.items()},
                            definition.value_names,
                            dtype=_VALUE_DTYPE,
                            data_length=chunk.length,
                        ),
                        "signals_blob": _serialize_arrays(
                            {name: signal[chunk.offset : stop] for name, signal in signals.items()},
                            signal_names,
                            dtype=bool,
                            data_length=chunk.length,
                        ),
                    }
                )
        if not pending:
            return
        try:
            first = pending[0]
            if not first["market"] or not first["code"]:
                return
            started = time.perf_counter()
            try:
                self._store.write_indicator_caches(
                    pending, preserve_other_chunks=preserve_other_chunks
                )
            finally:
                self._record_phase("_persistent_write_time_ms", started)
        except RuntimeError:
            # 只读存储、以及数据库瞬态错误都属于「派生缓存不可用」：
            # 结果仍然算得出来，缓存只是加速，不能反过来让同步或回测失败。
            return

    def _decode_custom_persistent(
        self,
        row: dict[str, object] | None,
        parsed: ParsedFormula,
        parameters: dict[str, float],
    ) -> FormulaResult | None:
        if row is None:
            return None
        try:
            data_length = int(cast(int, row["data_length"]))
        except (TypeError, ValueError):
            return None
        if data_length <= 0:
            return None
        try:
            value_names = _json_names(row["value_names_json"])
            signal_names = _json_names(row["signal_names_json"])
            expected_signals = tuple(signal.id for signal in parsed.signals)
            if value_names != parsed.value_names or signal_names != expected_signals:
                return None
            values = _deserialize_arrays(
                row["values_blob"],
                value_names,
                dtype=float,
                data_length=data_length,
            )
            signals = _deserialize_arrays(
                row["signals_blob"],
                signal_names,
                dtype=bool,
                data_length=data_length,
            )
            minimum_bars = int(cast(int, row["minimum_bars"]))
            recommended_bars = int(cast(int, row["recommended_bars"]))
            if minimum_bars != required_bars_for_parameters(parsed, parameters):
                return None
            return FormulaResult.build(
                formula_id="custom",
                display_name="自定义公式",
                minimum_bars=minimum_bars,
                recommended_bars=recommended_bars,
                data_length=data_length,
                values=values,
                signals=signals,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    def _persistent_put_custom(
        self,
        key: _CustomCacheKey,
        parsed: ParsedFormula,
        parameter_json: str,
        result: FormulaResult,
        start: date | None,
        end: date | None,
    ) -> None:
        if (
            not self._persist_writes
            or self._store is None
            or not key.market
            or not key.code
            or not result.sufficient_data
        ):
            return
        values = {name: np.asarray(value) for name, value in result.values.items()}
        signals = {name: np.asarray(signal) for name, signal in result.signals.items()}
        try:
            started = time.perf_counter()
            try:
                self._store.write_custom_indicator_cache(
                    market=key.market,
                    code=key.code,
                    timeframe=key.timeframe,
                    price_basis=key.price_basis,
                    formula_hash=key.formula_hash,
                    parameter_hash=key.parameter_hash,
                    engine_version=key.engine_version,
                    parameter_json=parameter_json,
                    value_names_json=json.dumps(
                        list(parsed.value_names), ensure_ascii=False, separators=(",", ":")
                    ),
                    signal_names_json=json.dumps(
                        [signal.id for signal in parsed.signals],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    data_fingerprint=key.data_revision,
                    data_start=start,
                    data_end=end,
                    data_length=result.data_length,
                    minimum_bars=result.minimum_bars,
                    recommended_bars=result.recommended_bars,
                    values_blob=_serialize_arrays(
                        values,
                        parsed.value_names,
                        dtype=_VALUE_DTYPE,
                        data_length=result.data_length,
                    ),
                    signals_blob=_serialize_arrays(
                        signals,
                        tuple(signal.id for signal in parsed.signals),
                        dtype=bool,
                        data_length=result.data_length,
                    ),
                )
            finally:
                self._record_phase("_persistent_write_time_ms", started)
        except RuntimeError:
            return
