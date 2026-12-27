"""Result slicing, merging and array (de)serialization for the indicator cache."""

from __future__ import annotations

import io
import json
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import cast

import numpy as np

from aquest.formulas.types import FormulaResult

from .cache_keys import _MAX_CACHE_BLOB_BYTES


def _tail_slice(result: FormulaResult, length: int) -> FormulaResult | None:
    """Return the trailing `length` bars of a cached full-history result."""

    if length <= 0 or result.data_length < length:
        return None
    if result.data_length == length:
        return result
    values = {name: np.asarray(value)[length * -1 :] for name, value in result.values.items()}
    signals = {name: np.asarray(value)[length * -1 :] for name, value in result.signals.items()}
    return FormulaResult.build(
        formula_id=result.formula_id,
        display_name=result.display_name,
        minimum_bars=result.minimum_bars,
        recommended_bars=result.recommended_bars,
        data_length=length,
        values=values,
        signals=signals,
    )


def _row_ends_at(row: Mapping[str, object], end: date | None) -> bool:
    """Whether a cached full-history row ends on the requested last date."""

    if end is None:
        return False
    row_end = row.get("data_end")
    if isinstance(row_end, date) and not isinstance(row_end, datetime):
        return row_end == end
    if isinstance(row_end, str) and row_end:
        try:
            return date.fromisoformat(row_end) == end
        except ValueError:
            return False
    return False


def _row_end(row: Mapping[str, object]) -> date | None:
    """Return the last date covered by a cached row, if it records one."""

    row_end = row.get("data_end")
    if isinstance(row_end, date) and not isinstance(row_end, datetime):
        return row_end
    if isinstance(row_end, str) and row_end:
        try:
            return date.fromisoformat(row_end)
        except ValueError:
            return None
    return None


def _serialize_arrays(
    arrays: dict[str, np.ndarray],
    names: tuple[str, ...],
    *,
    dtype: type,
    data_length: int | None = None,
) -> bytes:
    if names:
        matrix: np.ndarray = np.stack(
            [np.asarray(arrays[name], dtype=dtype) for name in names], axis=0
        )
    else:
        matrix = np.empty((0, data_length or 0), dtype=dtype)
    buffer = io.BytesIO()
    np.save(buffer, matrix, allow_pickle=False)
    return buffer.getvalue()


def _deserialize_arrays(
    blob: object,
    names: tuple[str, ...],
    *,
    dtype: type,
    data_length: int,
) -> dict[str, np.ndarray]:
    if isinstance(blob, memoryview):
        raw = blob.tobytes()
    elif isinstance(blob, bytearray):
        raw = bytes(blob)
    elif isinstance(blob, bytes):
        raw = blob
    else:
        raise ValueError("指标缓存内容无效")
    if len(raw) > _MAX_CACHE_BLOB_BYTES:
        raise ValueError("指标缓存内容过大")
    try:
        matrix: np.ndarray = np.asarray(np.load(io.BytesIO(raw), allow_pickle=False), dtype=dtype)
    except (OSError, ValueError, EOFError) as exc:
        raise ValueError("指标缓存内容无效") from exc
    if matrix.ndim != 2 or matrix.shape != (len(names), data_length):
        raise ValueError("指标缓存内容无效")
    return {name: np.asarray(matrix[index]) for index, name in enumerate(names)}


def _chunk_offset(row: Mapping[str, object]) -> int:
    """Start index of one cached chunk inside the full-history series."""

    try:
        return int(cast(int, row.get("bar_offset")))
    except (TypeError, ValueError):
        return -1


def _chunk_length(row: Mapping[str, object]) -> int:
    """Number of bars covered by one cached chunk."""

    try:
        return int(cast(int, row.get("data_length")))
    except (TypeError, ValueError):
        return -1


def merge_results(pieces: Sequence[FormulaResult]) -> FormulaResult:
    """Concatenate consecutive chunks back into one continuous result."""

    if not pieces:
        raise ValueError("没有可合并的指标结果")
    if len(pieces) == 1:
        return pieces[0]
    first = pieces[0]
    values = {
        name: np.concatenate([np.asarray(piece.values[name]) for piece in pieces])
        for name in first.values
    }
    signals = {
        name: np.concatenate([np.asarray(piece.signals[name]) for piece in pieces])
        for name in first.signals
    }
    return FormulaResult.build(
        formula_id=first.formula_id,
        display_name=first.display_name,
        minimum_bars=first.minimum_bars,
        recommended_bars=first.recommended_bars,
        data_length=sum(int(piece.data_length) for piece in pieces),
        values=values,
        signals=signals,
    )


def _json_names(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError("指标缓存名称元数据无效")
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(isinstance(name, str) for name in parsed):
        raise ValueError("指标缓存名称元数据无效")
    return tuple(parsed)
