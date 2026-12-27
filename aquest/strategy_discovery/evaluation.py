"""Validation and final holdout pipeline for discovered candidates."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, cast

from .models import DiscoveryRequest, DiscoveryRun, StrategyCandidate

LeaderboardMetric = Literal["sharpe", "annual_return"]


def _metric(metrics: Mapping[str, object], key: str) -> float:
    try:
        raw = metrics.get(key, float("-inf"))
        value = float(raw) if isinstance(raw, (int, float)) else float(str(raw))
    except (TypeError, ValueError):
        return float("-inf")
    return value if math.isfinite(value) else float("-inf")


def _passes(metrics: Mapping[str, object], request: DiscoveryRequest) -> bool:
    if metrics.get("error"):
        return False
    if not math.isfinite(_metric(metrics, "annual_return")):
        return False
    try:
        raw_trades = metrics.get("total_trades", 0)
        trades = (
            int(raw_trades) if isinstance(raw_trades, (int, float)) else int(str(raw_trades or 0))
        )
    except (TypeError, ValueError):
        trades = 0
    # 与 ``search._passes_constraints`` 同规则：一单都没成交的候选是一条纯现金曲线
    # （年化、夏普、回撤全为 0），``min_trades=0`` 时它会以"零风险零收益"通过全部阈值。
    # 指标缺失时 ``_metric`` 返回 -inf，按"无法判定"放行。
    executed = _metric(metrics, "executed_buy_orders") + _metric(metrics, "executed_sell_orders")
    if math.isfinite(executed) and executed <= 0:
        return False
    if trades < request.min_trades:
        return False
    if (
        request.max_drawdown is not None
        and abs(_metric(metrics, "max_drawdown")) > request.max_drawdown
    ):
        return False
    if request.max_turnover is not None and _metric(metrics, "turnover") > request.max_turnover:
        return False
    return True


def _unique(candidates: Sequence[StrategyCandidate]) -> list[StrategyCandidate]:
    result: list[StrategyCandidate] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate.candidate_hash in seen:
            continue
        seen.add(candidate.candidate_hash)
        result.append(candidate)
    return result


def _behavior_key(candidate: StrategyCandidate) -> str:
    metrics = candidate.metrics.get("validation", {})
    fingerprint = metrics.get("trade_fingerprint")
    if isinstance(fingerprint, str) and fingerprint.strip():
        return f"trade:{fingerprint.strip()}"
    return f"candidate:{candidate.candidate_hash}"


def _leaderboard_key(
    candidate: StrategyCandidate, primary: str, secondary: str
) -> tuple[float, float, int]:
    metrics = candidate.metrics.get("validation", {})
    return (
        _metric(metrics, primary),
        _metric(metrics, secondary),
        -candidate.complexity,
    )


def _consider_candidate(
    leaderboard: Sequence[StrategyCandidate],
    candidate: StrategyCandidate,
    metric: LeaderboardMetric,
    *,
    limit: int = 10,
) -> tuple[StrategyCandidate, ...]:
    """Keep one independently ranked, behavior-deduplicated top-k leaderboard."""

    if limit <= 0:
        return ()
    primary, secondary = (
        ("sharpe", "annual_return") if metric == "sharpe" else ("annual_return", "sharpe")
    )
    candidate_key = _leaderboard_key(candidate, primary, secondary)
    behavior_key = _behavior_key(candidate)
    duplicate_index = next(
        (
            index
            for index, existing in enumerate(leaderboard)
            if _behavior_key(existing) == behavior_key
        ),
        None,
    )
    if duplicate_index is not None:
        existing_key = _leaderboard_key(leaderboard[duplicate_index], primary, secondary)
        if candidate_key <= existing_key:
            return tuple(leaderboard)
        remaining = (
            *leaderboard[:duplicate_index],
            *leaderboard[duplicate_index + 1 :],
        )
        return tuple(
            sorted(
                (*remaining, candidate),
                key=lambda item: _leaderboard_key(item, primary, secondary),
                reverse=True,
            )[:limit]
        )
    if len(leaderboard) >= limit and candidate_key <= _leaderboard_key(
        leaderboard[-1], primary, secondary
    ):
        return tuple(leaderboard)
    return tuple(
        sorted(
            (*leaderboard, candidate),
            key=lambda item: _leaderboard_key(item, primary, secondary),
            reverse=True,
        )[:limit]
    )


CandidateEvaluator = Callable[[StrategyCandidate, str], Mapping[str, object]]
BatchCandidateEvaluator = Callable[
    [Sequence[StrategyCandidate], str], Sequence[Mapping[str, object]]
]


def _resolve_search_shortlists(
    search_result: Mapping[str, object] | object,
) -> tuple[list[StrategyCandidate], list[StrategyCandidate], dict[str, object]]:
    """从搜索结果的两种返回形态中提取两套短名单与元数据。"""

    if hasattr(search_result, "results_by_sharpe"):
        sharpe = _candidate_list(
            getattr(search_result, "shortlist_by_sharpe", ())
            or getattr(search_result, "results_by_sharpe")
        )
        returns = _candidate_list(
            getattr(search_result, "shortlist_by_return", ())
            or getattr(search_result, "results_by_return")
        )
        search_metadata = dict(
            cast(Mapping[str, object], getattr(search_result, "search_metadata", {}))
        )
        return sharpe, returns, search_metadata
    raw = search_result if isinstance(search_result, Mapping) else {}
    sharpe = _candidate_list(raw.get("shortlist_by_sharpe") or raw.get("results_by_sharpe", []))
    returns = _candidate_list(raw.get("shortlist_by_return") or raw.get("results_by_return", []))
    search_metadata = dict(cast(Mapping[str, object], raw.get("search_metadata", {})))
    return sharpe, returns, search_metadata


def _evaluate_batch(
    chunk: Sequence[StrategyCandidate],
    stage: str,
    evaluator: CandidateEvaluator,
    batch_evaluator: BatchCandidateEvaluator | None,
) -> list[Mapping[str, object]]:
    """评估一批候选并校验返回数量与输入一致。"""

    metrics_batch = (
        list(batch_evaluator(chunk, stage))
        if batch_evaluator is not None
        else [evaluator(candidate, stage) for candidate in chunk]
    )
    if len(metrics_batch) != len(chunk):
        raise RuntimeError("批量候选评估返回数量不一致")
    return metrics_batch


def _run_validation_stage(
    candidates: list[StrategyCandidate],
    request: DiscoveryRequest,
    evaluator: CandidateEvaluator,
    batch_evaluator: BatchCandidateEvaluator | None,
    *,
    batch_size: int,
    progress_callback: Callable[[int, int, str], None] | None,
    abort_check: Callable[[], bool] | None,
) -> tuple[list[StrategyCandidate], tuple[StrategyCandidate, ...], tuple[StrategyCandidate, ...]]:
    """在验证区间评估全部候选并维护两套独立榜单。"""

    validated: list[StrategyCandidate] = []
    sharpe_leaderboard: tuple[StrategyCandidate, ...] = ()
    return_leaderboard: tuple[StrategyCandidate, ...] = ()
    total = len(candidates)
    for offset in range(0, total, max(1, batch_size)):
        chunk = candidates[offset : offset + max(1, batch_size)]
        if abort_check is not None and abort_check():
            raise RuntimeError("策略实验已取消")
        metrics_batch = _evaluate_batch(chunk, "validation", evaluator, batch_evaluator)
        for index, (candidate, metrics) in enumerate(
            zip(chunk, metrics_batch, strict=True), start=offset + 1
        ):
            enriched = candidate.with_metrics("validation", dict(metrics))
            if _passes(metrics, request):
                validated.append(enriched)
                sharpe_leaderboard = _consider_candidate(
                    sharpe_leaderboard,
                    enriched,
                    "sharpe",
                )
                return_leaderboard = _consider_candidate(
                    return_leaderboard,
                    enriched,
                    "annual_return",
                )
            if progress_callback is not None:
                progress_callback(index, total, "validation")
    return validated, sharpe_leaderboard, return_leaderboard


def _select_holdout_candidates(
    valid_by_sharpe: Sequence[StrategyCandidate],
    valid_by_return: Sequence[StrategyCandidate],
    request: DiscoveryRequest,
) -> list[StrategyCandidate]:
    """按两套榜单的配额挑出进入留出段复核的候选。"""

    if request.holdout_candidates <= 0:
        return []
    return _unique(
        [
            *valid_by_sharpe[: max(1, (request.holdout_candidates + 1) // 2)],
            *valid_by_return[: max(1, request.holdout_candidates // 2)],
        ]
    )[: request.holdout_candidates]


def _run_holdout_stage(
    holdout_candidates: list[StrategyCandidate],
    request: DiscoveryRequest,
    evaluator: CandidateEvaluator,
    batch_evaluator: BatchCandidateEvaluator | None,
    *,
    batch_size: int,
    progress_callback: Callable[[int, int, str], None] | None,
    abort_check: Callable[[], bool] | None,
) -> dict[str, Mapping[str, object]]:
    """在留出区间评估最终候选，返回按候选哈希索引的指标。"""

    holdout_by_hash: dict[str, Mapping[str, object]] = {}
    for offset in range(0, len(holdout_candidates), max(1, batch_size)):
        chunk = holdout_candidates[offset : offset + max(1, batch_size)]
        if abort_check is not None and abort_check():
            raise RuntimeError("策略实验已取消")
        metrics_batch = _evaluate_batch(chunk, "holdout", evaluator, batch_evaluator)
        for index, (candidate, raw_metrics) in enumerate(
            zip(chunk, metrics_batch, strict=True), start=offset + 1
        ):
            metrics = dict(raw_metrics)
            metrics["constraints_passed"] = _passes(metrics, request)
            holdout_by_hash[candidate.candidate_hash] = metrics
            if progress_callback is not None:
                progress_callback(index, len(holdout_candidates), "holdout")
    return holdout_by_hash


def _finalize_board(
    items: Sequence[StrategyCandidate],
    holdout_by_hash: Mapping[str, Mapping[str, object]],
    request: DiscoveryRequest,
) -> tuple[StrategyCandidate, ...]:
    """给榜单前 10 名附上留出段指标（未执行时写入占位说明）。"""

    result: list[StrategyCandidate] = []
    for candidate in items[:10]:
        metrics = holdout_by_hash.get(
            candidate.candidate_hash,
            {
                "error": "留出由外层统一复核"
                if request.holdout_candidates == 0
                else "未执行最终留出"
            },
        )
        result.append(candidate.with_metrics("holdout", metrics))
    return tuple(result)


def _validation_metadata(
    *,
    request: DiscoveryRequest,
    candidates: Sequence[StrategyCandidate],
    validated: Sequence[StrategyCandidate],
    sharpe_shortlist: Sequence[StrategyCandidate],
    return_shortlist: Sequence[StrategyCandidate],
    valid_by_sharpe: Sequence[StrategyCandidate],
    valid_by_return: Sequence[StrategyCandidate],
    holdout_candidates: Sequence[StrategyCandidate],
    validation_seconds: float,
    holdout_seconds: float,
) -> dict[str, object]:
    """组装验证与留出阶段的元数据。"""

    total = len(candidates)
    return {
        "search_candidate_count": total,
        "validation_candidate_count": total,
        "validated_candidate_count": len(validated),
        "validation_candidate_limit_per_leaderboard": request.validation_candidates,
        "validation_sharpe_shortlist_count": len(sharpe_shortlist),
        "validation_return_shortlist_count": len(return_shortlist),
        "leaderboard_selection": {
            "method": "independent_top_10_deduplicated_by_trade_behavior",
            "sharpe_count": len(valid_by_sharpe),
            "return_count": len(valid_by_return),
        },
        "holdout_candidate_count": len(holdout_candidates),
        "leaderboard_period": "validation",
        "stage_durations_seconds": {
            "validation": validation_seconds,
            "holdout": holdout_seconds,
        },
        "stage_throughput_per_second": {
            "validation": total / validation_seconds if validation_seconds > 0 else 0.0,
            "holdout": (len(holdout_candidates) / holdout_seconds if holdout_seconds > 0 else 0.0),
        },
    }


def run_validation_pipeline(
    search_result: Mapping[str, object] | object,
    request: DiscoveryRequest,
    evaluator: Callable[[StrategyCandidate, str], Mapping[str, object]],
    *,
    progress_callback: Callable[[int, int, str], None] | None = None,
    abort_check: Callable[[], bool] | None = None,
    batch_evaluator: Callable[[Sequence[StrategyCandidate], str], Sequence[Mapping[str, object]]]
    | None = None,
    batch_size: int = 1,
) -> DiscoveryRun:
    """Evaluate search candidates on validation, then a small final holdout."""

    sharpe, returns, search_metadata = _resolve_search_shortlists(search_result)
    # Each leaderboard owns its validation budget.  Do not truncate the union
    # after placing the Sharpe shortlist first, otherwise the return leaderboard
    # is evaluated from a biased subset and often becomes a reordered Sharpe list.
    sharpe_shortlist = sharpe[: request.validation_candidates]
    return_shortlist = returns[: request.validation_candidates]
    candidates = _unique([*sharpe_shortlist, *return_shortlist])
    if not candidates:
        raise ValueError("没有可供验证的策略候选")
    validation_started = time.perf_counter()
    validated, valid_by_sharpe, valid_by_return = _run_validation_stage(
        candidates,
        request,
        evaluator,
        batch_evaluator,
        batch_size=batch_size,
        progress_callback=progress_callback,
        abort_check=abort_check,
    )
    validation_seconds = time.perf_counter() - validation_started
    if not validated:
        raise ValueError("验证区间没有满足约束的候选策略")
    holdout_candidates = _select_holdout_candidates(valid_by_sharpe, valid_by_return, request)
    holdout_started = time.perf_counter()
    holdout_by_hash = _run_holdout_stage(
        holdout_candidates,
        request,
        evaluator,
        batch_evaluator,
        batch_size=batch_size,
        progress_callback=progress_callback,
        abort_check=abort_check,
    )
    holdout_seconds = time.perf_counter() - holdout_started
    return DiscoveryRun(
        request=request,
        results_by_sharpe=_finalize_board(valid_by_sharpe, holdout_by_hash, request),
        results_by_return=_finalize_board(valid_by_return, holdout_by_hash, request),
        search_metadata=search_metadata,
        validation_metadata=_validation_metadata(
            request=request,
            candidates=candidates,
            validated=validated,
            sharpe_shortlist=sharpe_shortlist,
            return_shortlist=return_shortlist,
            valid_by_sharpe=valid_by_sharpe,
            valid_by_return=valid_by_return,
            holdout_candidates=holdout_candidates,
            validation_seconds=validation_seconds,
            holdout_seconds=holdout_seconds,
        ),
    )


def _candidate_list(value: object) -> list[StrategyCandidate]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, StrategyCandidate)]
