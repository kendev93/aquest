"""JSON codec, constants and coercion helpers for the strategy job store."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import cast

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
_VALID_STATUSES = frozenset({"queued", "running", *_TERMINAL_STATUSES})
#: 「认领后从未续租」的任务最多退回队列几次。超过就按原来的方式判死：连续几次都拿不到
#: 心跳说明 worker 与后端之间的通道一直坏着，继续重排只会让队列里堆一堆没人能跑的任务。
MAX_CLAIM_REQUEUES = 3
#: 任务时长统计每个模式最多采样多少条终态任务。跟踪轮询每十分钟写一条信号扫描
#: 记录，全市场研究跑几小时也只有几条，不限窗口就会把样本全花在信号扫描上。
POOL_STATS_SAMPLE_LIMIT = 60
#: 信号扫描结果保留多少个交易日。跟踪通道每十分钟就写一次全量结果，实测一次约 2 MB：
#: 2026-10-19 库里 3,063 条已完成的跟踪结果共 2.58 GB，占整库（4.1 GB）的 62%，而回看只需要
#: 每个交易日那一份，留 10 个交易日也就 20 MB。任务行本身不动，耗时与历史统计照旧。
POOL_SIGNAL_HISTORY_DAYS = 10
POOL_STATS_MODES = ("full", "single", "signals", "portfolio")
_WORKER_PROGRESS_FIELDS = frozenset(
    {
        "phase",
        "progress",
        "total_candidates",
        "total_scanned",
        "total_signals",
        "errors",
        "skipped",
        "metadata",
        "heartbeat_at",
        "status",
    }
)


def _dump_json(value: Mapping[str, object]) -> str:
    try:
        return json.dumps(
            dict(value),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("策略任务内容无法序列化") from exc


def _load_object(raw: object) -> dict[str, object]:
    try:
        value = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("策略任务 JSON 无效") from exc
    if not isinstance(value, Mapping):
        raise ValueError("策略任务 JSON 格式无效")
    return {str(key): cast(object, item) for key, item in value.items()}


def _mapping_or_empty(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _sequence_of_mappings(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _candidate_metric(candidates: list[Mapping[str, object]], metric: str) -> float | None:
    if not candidates:
        return None
    metrics = _mapping_or_empty(candidates[0].get("metrics"))
    validation = _mapping_or_empty(metrics.get("validation"))
    return _optional_float(validation.get(metric))


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed and abs(parsed) != float("inf") else None


def _optional_int(value: object) -> int | None:
    parsed = _optional_float(value)
    return int(parsed) if parsed is not None else None


def _duration_between(start: object, end: object) -> float | None:
    start_value = _optional_float(start)
    end_value = _optional_float(end)
    if start_value is None or end_value is None or end_value < start_value:
        return None
    return end_value - start_value


def _iso_timestamp(value: object) -> str | None:
    if isinstance(value, str):
        return value
    timestamp = _optional_float(value)
    if timestamp is None:
        return None
    return (
        datetime.fromtimestamp(timestamp, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _number(value: object, fallback: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    return float(value)


def _validate_worker_id(value: str) -> str:
    selected = str(value).strip()
    if not selected or len(selected) > 128:
        raise ValueError("策略 worker ID 无效")
    return selected
