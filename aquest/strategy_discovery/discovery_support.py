"""Progress reporting, result previews and small helpers for strategy discovery."""

from __future__ import annotations

import importlib.metadata
import math
import os
import time
from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from aquest.individual_research.search_policy import FULL_LIMIT, MEDIUM_LIMIT
from aquest.portfolio_backtest.models import PortfolioBacktestReport

from .models import DiscoveryRequest, StrategyCandidate


def _string_tuple(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, (list, tuple)):
        return None
    result = tuple(str(item).strip() for item in value if str(item).strip())
    return result or None


def _expose_training_metrics(result: dict[str, object]) -> None:
    """Publish each risk candidate's highest-fidelity search metrics as train."""

    for board_key in ("results_by_sharpe", "results_by_return"):
        raw_candidates = result.get(board_key)
        if not isinstance(raw_candidates, list):
            continue
        for candidate in raw_candidates:
            if not isinstance(candidate, dict):
                continue
            raw_metrics = candidate.get("metrics")
            if not isinstance(raw_metrics, dict):
                continue
            training = next(
                (
                    raw_metrics[key]
                    for key in ("full", "medium", "search")
                    if isinstance(raw_metrics.get(key), Mapping)
                ),
                None,
            )
            if isinstance(training, Mapping):
                raw_metrics["train"] = dict(training)


def _progress_plan(request: DiscoveryRequest) -> tuple[tuple[str, ...], dict[str, int], int]:
    units = {
        "search": max(1, request.max_trials),
        # Validation is evaluated independently for the Sharpe and return
        # shortlists.  The union can therefore be up to twice the per-board
        # budget when the two leaderboards contain different candidates.
        "validation": max(1, request.validation_candidates * 2),
        "holdout": max(1, request.holdout_candidates),
    }
    stages = ["search", "validation", "holdout"]
    if request.multifidelity_enabled:
        units["refining_medium"] = max(1, math.ceil(request.max_trials * 0.35))
        units["refining_full"] = max(1, math.ceil(request.max_trials * 0.15))
        if request.research_search_policy == "adaptive-v1":
            units["refining_medium"] = min(units["refining_medium"], MEDIUM_LIMIT)
            units["refining_full"] = min(units["refining_full"], FULL_LIMIT)
        stages = ["search", "refining_medium", "refining_full", "validation", "holdout"]
    return tuple(stages), units, sum(units.values())


def _progress_metadata(
    current: int,
    total: int,
    stage: str,
    plan: tuple[tuple[str, ...], dict[str, int], int],
    started: float,
) -> dict[str, object]:
    stages, units, estimated_total = plan
    stage_key = {
        "searching": "search",
        "refining_medium": "refining_medium",
        "refining_full": "refining_full",
    }.get(stage, stage)
    if stage_key == "completed":
        overall = 1.0
        offset = estimated_total
        stage_units = 0
    else:
        if stage_key not in units:
            stage_key = "search"
        stage_index = stages.index(stage_key)
        offset = sum(units[name] for name in stages[:stage_index])
        stage_units = units[stage_key]
        phase_ratio = current / total if total > 0 else 0.0
        phase_ratio = min(1.0, max(0.0, phase_ratio))
        overall = (offset + phase_ratio * stage_units) / estimated_total
    elapsed = max(0.0, time.monotonic() - started)
    completed_units = overall * estimated_total
    throughput = completed_units / elapsed if elapsed > 0 and completed_units > 0 else 0.0
    remaining = max(0.0, estimated_total - completed_units) / throughput if throughput > 0 else None
    phase_labels = {
        "search": "寻优候选",
        "refining_medium": "中等精度筛选",
        "refining_full": "完整精度筛选",
        "validation": "验证区间",
        "holdout": "最终留出",
    }
    return {
        "overall_progress": min(1.0, max(0.0, overall)),
        "phase_current": current,
        "phase_total": total,
        "phase_label": phase_labels.get(stage_key, stage),
        "estimated_total_evaluations": estimated_total,
        "completed_work_units": completed_units,
        "elapsed_seconds": elapsed,
        "throughput_per_second": throughput,
        "estimated_seconds_remaining": remaining,
    }


def _partial_candidates(
    candidates: Sequence[StrategyCandidate],
) -> list[dict[str, object]]:
    """Serialize timeout previews with their achieved fidelity and no qualification."""

    result: list[dict[str, object]] = []
    for candidate in candidates:
        metrics = candidate.metrics
        achieved = next(
            (stage for stage in ("full", "medium", "coarse", "search") if stage in metrics),
            "search",
        )
        result.append(
            {
                **candidate.to_dict(),
                "achieved_fidelity": achieved,
                "qualified": False,
            }
        )
    return result


def _fidelity_end(start_text: str, end_text: str, fidelity: str) -> str:
    try:
        start = date.fromisoformat(start_text)
        end = date.fromisoformat(end_text)
    except ValueError:
        return end_text
    fraction = {"coarse": 0.25, "medium": 0.5}.get(fidelity, 1.0)
    total_days = max(1, (end - start).days + 1)
    return (start + timedelta(days=max(1, int(total_days * fraction)) - 1)).isoformat()


def _turnover(report: PortfolioBacktestReport, initial_cash: float) -> float:
    if initial_cash <= 0:
        return 0.0
    total_notional = sum(
        _number(trade.get("size")) * _number(trade.get("price")) for trade in report.trades
    )
    return total_notional / initial_cash


def _executed_orders(metrics: Mapping[str, object]) -> float | None:
    """本笔候选成交了多少单（买 + 卖）。任一侧取不到有效数就按「无法判定」返回 None，
    免得把缺字段显示成「0 笔成交」。"""

    total = 0.0
    for key in ("executed_buy_orders", "executed_sell_orders"):
        value = metrics.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number):
            return None
        total += number
    return total


def _number(value: object) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _stage_duration(metadata: object, stage: str) -> float:
    if not isinstance(metadata, Mapping):
        return 0.0
    durations = metadata.get("stage_durations_seconds")
    if not isinstance(durations, Mapping):
        return 0.0
    return max(0.0, _number(durations.get(stage)))


def _find_parent_candidate(
    experiment: Mapping[str, object], candidate_hash: str
) -> Mapping[str, object]:
    for key in ("results_by_sharpe", "results_by_return"):
        candidates = experiment.get(key)
        if not isinstance(candidates, (list, tuple)):
            continue
        for candidate in candidates:
            if (
                isinstance(candidate, Mapping)
                and str(candidate.get("candidate_hash")) == candidate_hash
            ):
                return candidate
    raise ValueError("父实验中不存在指定候选")


def _validate_expected_fingerprint(metrics: Mapping[str, object], expected: str | None) -> None:
    if not expected:
        return
    actual = metrics.get("data_fingerprint")
    if isinstance(actual, str) and actual and actual != expected:
        raise ValueError("本地行情已变化，无法基于旧候选执行二次优化，请重新运行策略实验")


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _fallback_enabled() -> bool:
    value = os.getenv("AQUEST_DISCOVERY_ALLOW_FALLBACK", "0")
    return value.strip().lower() in {"1", "true", "yes", "on"}
