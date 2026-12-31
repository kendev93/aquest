"""Summary builders and duration statistics for strategy job history rows."""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence

from aquest.market_data.postgres_state import PostgresStateSession

from .job_store_codec import (
    POOL_STATS_MODES,
    POOL_STATS_SAMPLE_LIMIT,
    _candidate_metric,
    _duration_between,
    _iso_timestamp,
    _mapping_or_empty,
    _optional_float,
    _optional_int,
    _sequence_of_mappings,
)


def _pool_history_summary(
    job_id: str,
    request: Mapping[str, object],
    state: Mapping[str, object],
) -> dict[str, object]:
    """Flatten one pool task row into the fields the task history list shows."""

    payload = _mapping_or_empty(request.get("payload"))
    progress = _mapping_or_empty(state.get("metadata"))
    completed = _optional_int(progress.get("completed_symbols")) or 0
    skipped = _optional_int(progress.get("skipped_symbols")) or 0
    started_at = _optional_float(state.get("started_at"))
    # started_at 由 worker 认领时写入；更早入库的任务没有它，只能从创建时间起算，
    # 于是时长里含排队。duration_includes_queue 让页面能把这个口径说清楚。
    duration = _duration_between(
        started_at if started_at is not None else _optional_float(state.get("created_at")),
        _optional_float(state.get("finished_at")),
    )
    return {
        "job_id": job_id,
        "status": state.get("status"),
        "cancel_requested": state.get("cancel_requested") is True
        or state.get("phase") == "cancelling",
        "mode": payload.get("mode", "full"),
        "rebuild": payload.get("rebuild") is True,
        "automatic": payload.get("automatic") is True,
        "dual_objectives": payload.get("mode") == "signals"
        and request.get("operation") == "market_strategy_pool_tracking"
        and payload.get("dual_objectives") is not False,
        "objective": payload.get("objective"),
        "market": payload.get("market"),
        "code": payload.get("code"),
        "created_at": state.get("created_at"),
        "started_at": started_at,
        "finished_at": state.get("finished_at"),
        "duration_seconds": duration,
        "duration_includes_queue": started_at is None,
        "completed_symbols": completed,
        "skipped_symbols": skipped,
        "failed_symbols": _optional_int(progress.get("failed_symbols")) or 0,
        # completed_symbols 把复用标的也算进去了，真正研究了几个要自己减。
        "newly_researched_symbols": max(0, completed - skipped),
        "finished_symbols": _optional_int(progress.get("finished_symbols")),
        "strategy_changes": progress.get("strategy_changes"),
        "unpersisted_entries": _optional_int(progress.get("unpersisted_entries")),
        "total_symbols": _optional_int(progress.get("total_symbols")) or 0,
        "maximum_parallelism": _optional_int(progress.get("maximum_parallelism")),
        "phase_label": progress.get("phase_label"),
        "error": state.get("error"),
        "error_code": state.get("error_code"),
    }


def _pool_mode_stats(connection: PostgresStateSession) -> dict[str, object]:
    """Summarize recent terminal pool tasks per mode without loading every result blob."""

    modes: dict[str, object] = {}
    for mode in POOL_STATS_MODES:
        rows = connection.execute(
            """
            SELECT status, created_at, updated_at,
                   TRY_CAST(json_extract_string(state_json, '$.started_at') AS DOUBLE),
                   TRY_CAST(json_extract_string(state_json, '$.finished_at') AS DOUBLE),
                   TRY_CAST(
                       json_extract_string(state_json, '$.metadata.completed_symbols') AS BIGINT),
                   TRY_CAST(
                       json_extract_string(state_json, '$.metadata.skipped_symbols') AS BIGINT),
                   TRY_CAST(
                       json_extract_string(state_json, '$.metadata.maximum_parallelism') AS BIGINT)
            FROM strategy_jobs
            WHERE operation IN ('market_strategy_pool', 'market_strategy_pool_tracking')
              AND status IN ('completed', 'failed', 'cancelled')
              AND json_extract_string(request_json, '$.payload.mode') = ?
            ORDER BY created_at DESC, job_id DESC
            LIMIT ?
            """,
            [mode, POOL_STATS_SAMPLE_LIMIT],
        ).fetchall()
        durations: list[float] = []
        started_samples = 0
        per_symbol: list[float] = []
        per_symbol_weights: list[int] = []
        parallelism: list[float] = []
        for (
            status,
            created_at,
            updated_at,
            raw_started_at,
            raw_finished_at,
            raw_completed,
            raw_skipped,
            raw_parallelism,
        ) in rows:
            started = _optional_float(raw_started_at)
            # 终态行的 updated_at 就是写下终态的那一刻；早期从 JSON 文件导入的行没有 finished_at。
            finished = _optional_float(raw_finished_at)
            if finished is None:
                finished = _optional_float(updated_at)
            elapsed = _duration_between(
                started if started is not None else _optional_float(created_at), finished
            )
            terminal = str(status)
            if terminal == "completed" and elapsed is not None:
                durations.append(elapsed)
                if started is not None:
                    started_samples += 1
            # 被取消的轮次只跑了一半，总时长没有意义，但「每只新研究标的花了多久」
            # 仍然是这一轮吞吐量的实测值，所以放进吞吐量样本而不是时长样本。
            # 失败任务两者都不进：它可能在第一只标的就断了，样本没有代表性。
            if terminal not in {"completed", "cancelled"}:
                continue
            workers = _optional_int(raw_parallelism)
            if workers:
                parallelism.append(float(workers))
            researched = (_optional_int(raw_completed) or 0) - (_optional_int(raw_skipped) or 0)
            if elapsed is not None and researched > 0:
                per_symbol.append(elapsed / researched)
                # 按这一轮真正研究的只数加权：只研究 1 只的小任务会把「平均每只」
                # 拉成整轮墙钟，全市场重建的真实边际被它盖掉。
                per_symbol_weights.append(researched)
        modes[mode] = {
            "samples": len(durations),
            "avg_duration_seconds": _round_mean(durations),
            "median_duration_seconds": _round_median(durations),
            "started_at_samples": started_samples,
            "throughput_samples": len(per_symbol),
            "avg_seconds_per_symbol": _round_weighted_mean(per_symbol, per_symbol_weights),
            "median_seconds_per_symbol": _round_weighted_median(per_symbol, per_symbol_weights),
            "avg_parallelism": _round_mean(parallelism),
        }
    return {"sample_limit": POOL_STATS_SAMPLE_LIMIT, "modes": modes}


def _round_mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _round_median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return round(float(statistics.median(values)), 1)


def _round_weighted_mean(values: Sequence[float], weights: Sequence[int]) -> float | None:
    total = sum(weights)
    if not values or total <= 0:
        return None
    return round(sum(value * weight for value, weight in zip(values, weights)) / total, 1)


def _round_weighted_median(values: Sequence[float], weights: Sequence[int]) -> float | None:
    """按权重取中位：每个任务的比值按它研究的只数计入。"""

    total = sum(weights)
    if not values or total <= 0:
        return None
    cumulative = 0
    for value, weight in sorted(zip(values, weights)):
        cumulative += weight
        if cumulative * 2 >= total:
            return round(float(value), 1)
    return None


def _risk_optimization_history_summary(
    job_id: str,
    request_envelope: Mapping[str, object],
    state: Mapping[str, object],
    result: Mapping[str, object],
) -> dict[str, object]:
    payload = _mapping_or_empty(request_envelope.get("payload"))
    discovery_request = _mapping_or_empty(payload.get("request"))
    result_request = _mapping_or_empty(result.get("request"))
    base_config = _mapping_or_empty(
        result_request.get("base_config") or discovery_request.get("base_config")
    )
    search_metadata = _mapping_or_empty(result.get("search_metadata"))
    state_metadata = _mapping_or_empty(state.get("metadata"))
    sharpe_rows = _sequence_of_mappings(result.get("results_by_sharpe"))
    return_rows = _sequence_of_mappings(result.get("results_by_return"))
    duration = _optional_float(result.get("duration_seconds"))
    if duration is None:
        duration = _duration_between(state.get("created_at"), state.get("finished_at"))
    return {
        "job_id": job_id,
        "status": "completed",
        "started_at": _iso_timestamp(result.get("started_at") or state.get("created_at")),
        "finished_at": _iso_timestamp(result.get("finished_at") or state.get("finished_at")),
        "duration_seconds": duration,
        "start_date": base_config.get("start_date"),
        "end_date": base_config.get("end_date"),
        "requested_trials": _optional_int(
            search_metadata.get("requested_trials")
            or state_metadata.get("requested_trials")
            or discovery_request.get("max_trials")
        ),
        "evaluated_trials": _optional_int(
            search_metadata.get("evaluated_trials") or state_metadata.get("evaluated_trials")
        ),
        "candidate_count": max(len(sharpe_rows), len(return_rows)),
        "validation_best_sharpe": _candidate_metric(sharpe_rows, "sharpe"),
        "validation_best_annual_return": _candidate_metric(return_rows, "annual_return"),
    }
