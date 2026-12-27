"""Score ranking, comparison boards and study payload helpers for swing research."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

import numpy as np
import pandas as pd

from .labels import LABEL_DISPLAY_NAMES
from .models import SwingIndicatorConfig
from .scoring import IndicatorScore

_STABLE_DIRECTION_MIN_IC = 0.01


def _study_reason(scores: list[IndicatorScore], significant: int) -> str | None:
    """Say what the board means, including when it means less than it looks."""

    if not significant:
        if not scores:
            return "没有可用于评估的指标样本"
        return "没有任何指标在多重检验校正后仍然显著，建议放宽区间或改用更大的波段阈值再试"
    if significant * 2 <= len(scores):
        return None
    # Twenty technical outputs are not twenty independent hypotheses: they are
    # variations on momentum, mean reversion and volatility, so a board full of
    # hits usually means one signal wearing twenty hats. Saying so is cheaper
    # than letting the user find out later, in a backtest that looks great.
    return (
        f"{len(scores)} 项检验里有 {significant} 项显著，但这些指标彼此高度相关，"
        "很可能只是同一类信号（超跌反弹或动量延续）的不同写法；"
        "请以信息系数最高、信息比率最稳的一两个为准，不要叠加使用"
    )


def _metric_number(metric: Mapping[str, object], key: str, *, default: float = 0.0) -> float:
    value = metric.get(key)
    if isinstance(value, (int, float)) and np.isfinite(value):
        return float(value)
    return default


def _has_finite_metric(metric: Mapping[str, object], key: str) -> bool:
    value = metric.get(key)
    return isinstance(value, (int, float)) and bool(np.isfinite(value))


def _rank_validation_scores(scores: Iterable[IndicatorScore]) -> list[IndicatorScore]:
    """Order singles using only the validation split."""

    return sorted(
        scores,
        key=lambda item: (
            not item.significant,
            -item.ic_mean if np.isfinite(item.ic_mean) else float("inf"),
            -abs(item.icir) if item.icir is not None else 0.0,
        ),
    )


def _rank_single_comparison_candidates(
    scores: Iterable[IndicatorScore],
    train_metrics: Mapping[tuple[str, str], dict[str, object]],
) -> list[IndicatorScore]:
    """Choose holdout finalists with the same rule used by the mixed board."""

    return sorted(
        scores,
        key=lambda score: _comparison_rank_key(
            train_metrics.get((score.value_id, score.label)), score
        ),
    )


def _comparison_rank_key(train: object, validation: object) -> tuple[bool, float, float]:
    validation_key = _fast_metric_rank_key(validation)
    return (not _directions_match(train, validation), *validation_key)


def _build_comparison_board(
    tradeable_labels: tuple[str, ...],
    single_finalists_by_label: Mapping[str, list[IndicatorScore]],
    combination_scores: list[dict[str, object]],
    train_metrics: Mapping[tuple[str, str], dict[str, object]],
    holdout_by_key: Mapping[tuple[str, str], IndicatorScore],
) -> list[dict[str, object]]:
    """Build same-label single/pair rankings using validation only."""

    board: list[dict[str, object]] = []
    for label in tradeable_labels:
        candidates: list[dict[str, object]] = []
        for score in single_finalists_by_label.get(label, []):
            train = train_metrics.get((score.value_id, label))
            holdout = holdout_by_key.get((score.value_id, label))
            candidates.append(
                {
                    "candidate_id": f"single:{score.value_id}",
                    "candidate_type": "single",
                    "display_name": score.display_name,
                    "expression": score.display_name,
                    "value_ids": [score.value_id],
                    "label": label,
                    "train": train,
                    "validation": _score_metrics(score),
                    "validation_q": score.qvalue,
                    "holdout": _score_metrics(holdout),
                    "holdout_q": holdout.qvalue if holdout is not None else None,
                    "training_validation_direction_stable": _directions_match(train, score),
                    "direction_stable": _direction_stable(train, score, holdout),
                }
            )

        for combination in combination_scores:
            if combination.get("label") != label:
                continue
            candidate_id = str(combination["candidate_id"])
            holdout = holdout_by_key.get((candidate_id, label))
            candidates.append(
                {
                    "candidate_id": candidate_id,
                    "candidate_type": "pair",
                    "display_name": str(combination["expression"]),
                    "expression": str(combination["expression"]),
                    "value_ids": [
                        str(combination["left_value_id"]),
                        str(combination["right_value_id"]),
                    ],
                    "label": label,
                    "train": combination["train"],
                    "validation": combination["validation"],
                    "validation_q": None,
                    "holdout": _score_metrics(holdout),
                    "holdout_q": holdout.qvalue if holdout is not None else None,
                    "training_validation_direction_stable": bool(
                        combination["training_validation_direction_stable"]
                    ),
                    "direction_stable": _direction_stable(
                        combination["train"], combination["validation"], holdout
                    ),
                }
            )

        candidates.sort(
            key=lambda item: (
                not bool(item["training_validation_direction_stable"]),
                *_fast_metric_rank_key(item["validation"]),
            )
        )
        for rank, candidate in enumerate(candidates, start=1):
            candidate["comparison_rank"] = rank
            board.append(candidate)
    return board


def _reverse_fast_metric_direction(metric: Mapping[str, object]) -> dict[str, object]:
    """Flip the sign of a rank metric for the reciprocal ratio orientation."""

    reversed_metric = dict(metric)
    signed = metric.get("signed_ic_mean")
    if isinstance(signed, (int, float)) and np.isfinite(signed):
        reversed_metric["signed_ic_mean"] = -float(signed)
    order = metric.get("order")
    if order == "high":
        reversed_metric["order"] = "low"
    elif order == "low":
        reversed_metric["order"] = "high"
    return reversed_metric


def _fast_metric_rank_key(metric: object) -> tuple[float, float]:
    if isinstance(metric, IndicatorScore):
        ic = metric.ic_mean if np.isfinite(metric.ic_mean) else float("nan")
        icir = metric.icir if metric.icir is not None else 0.0
        return (-ic if np.isfinite(ic) else float("inf"), -abs(icir))
    if not isinstance(metric, Mapping):
        return (float("inf"), float("inf"))
    return (
        -_metric_number(metric, "ic_mean", default=float("inf")),
        -abs(_metric_number(metric, "icir")),
    )


def _signed_direction(metric: object) -> int | None:
    if isinstance(metric, IndicatorScore):
        if not np.isfinite(metric.ic_mean) or metric.ic_mean < _STABLE_DIRECTION_MIN_IC:
            return None
        return 1 if metric.order == "high" else -1
    if not isinstance(metric, Mapping):
        return None
    signed_ic = _metric_number(metric, "signed_ic_mean", default=float("nan"))
    if not np.isfinite(signed_ic) or abs(signed_ic) < _STABLE_DIRECTION_MIN_IC:
        return None
    return 1 if signed_ic > 0 else -1


def _directions_match(first: object, second: object) -> bool:
    first_direction = _signed_direction(first)
    second_direction = _signed_direction(second)
    return first_direction is not None and first_direction == second_direction


def _score_metrics(score: IndicatorScore | None) -> dict[str, object] | None:
    if score is None:
        return None
    sign = 1.0 if score.order == "high" else -1.0
    return {
        "ic_mean": score.ic_mean if np.isfinite(score.ic_mean) else None,
        "signed_ic_mean": sign * score.ic_mean if np.isfinite(score.ic_mean) else None,
        "icir": score.icir,
        "ic_days": score.ic_days,
        "order": score.order,
        "pvalue": score.pvalue,
        "qvalue": score.qvalue,
        "significant": score.significant,
        "ic_threshold": score.ic_threshold,
        "top_lift": score.top_lift,
        "threshold_hint": score.threshold_hint,
        "note": score.note,
    }


def _direction_stable(
    train: object,
    validation: object,
    holdout: IndicatorScore | None,
) -> bool | None:
    train_direction = _signed_direction(train)
    validation_direction = _signed_direction(validation)
    holdout_direction = _signed_direction(holdout)
    if None in (train_direction, validation_direction, holdout_direction):
        return None
    directions = [train_direction, validation_direction, holdout_direction]
    return len(set(directions)) == 1


def _pair_expression(left: str, right: str, operation: str) -> str:
    if operation == "rank_gap":
        return f"{left} 分位 − {right} 分位"
    if operation == "rank_ratio":
        return f"({left} 分位 + 0.02) ÷ ({right} 分位 + 0.02)"
    crossing = "上穿" if operation == "cross_up" else "下穿"
    return f"{left} 分位 {crossing} {right} 分位"


def _empty_study_payload(
    config: SwingIndicatorConfig,
    value_ids: tuple[str, ...],
    *,
    stock_count: int,
) -> dict[str, object]:
    return {
        "stock_count": stock_count,
        "scanned_stocks": 0,
        "reversal_multiple": config.reversal_multiple,
        "min_bars": config.min_bars,
        "atr_window": config.atr_window,
        "horizon": config.horizon,
        "permutations": config.permutations,
        "block_size": config.block_size,
        "alpha": config.alpha,
        "value_count": len(value_ids),
        "labels": [
            {"id": label, "display_name": LABEL_DISPLAY_NAMES[label]} for label in config.labels
        ],
        "date_range": {"start": None, "end": None, "days": 0},
        "split_metadata": None,
        "scores": [],
        "comparison_candidates": [],
        "comparison_summary": None,
        "combination_scores": [],
        "combination_summary": None,
        "significant_count": 0,
        "reason": None,
    }


def _years_between(first: pd.Timestamp | None, last: pd.Timestamp | None) -> float | None:
    if first is None or last is None or pd.isna(first) or pd.isna(last):
        return None
    days = (last - first).days
    return days / 365.25 if days > 0 else None
