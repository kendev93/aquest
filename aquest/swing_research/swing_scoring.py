"""Panel scoring, pair combination search and holdout evaluation for swing research."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

import numpy as np

from aquest.strategy_discovery.catalog import IndicatorCatalog, default_indicator_catalog

from .combinations import (
    HOLDOUT_FINALIST_LIMIT_PER_LABEL,
    PAIR_COMPONENT_LIMIT,
    PAIR_OPERATION_NAMES,
    combine_rank_panels,
    fast_rank_ic,
    percentile_rank_panel,
)
from .models import SwingIndicatorConfig
from .scoring import (
    DEFAULT_SEED,
    MIN_IC_DAYS,
    IndicatorScore,
    score_indicator,
)
from .swing_reporting import (
    _directions_match,
    _fast_metric_rank_key,
    _has_finite_metric,
    _metric_number,
    _pair_expression,
    _reverse_fast_metric_direction,
)
from .values import display_name_for

ScoreProgressCallback = Callable[[float, str], None] | None


def _select_pair_components(
    value_ids: Sequence[str],
    train_metrics: Mapping[tuple[str, str], Mapping[str, object]],
    label: str,
) -> list[str]:
    """按训练段 IC 均值与 ICIR 选出入围组合的组件，最多 PAIR_COMPONENT_LIMIT 个。"""

    components = [
        (value_id, metric)
        for value_id in value_ids
        if (metric := train_metrics.get((value_id, label))) is not None
        and _metric_number(metric, "ic_days") >= MIN_IC_DAYS
        and _has_finite_metric(metric, "ic_mean")
    ]
    components.sort(
        key=lambda item: (
            -_metric_number(item[1], "ic_mean"),
            -abs(_metric_number(item[1], "icir")),
        )
    )
    return [value_id for value_id, _ in components[:PAIR_COMPONENT_LIMIT]]


def _rank_selected_components(
    panel: np.memmap,
    value_index: Mapping[str, int],
    selected_ids: Sequence[str],
    *,
    on_score: ScoreProgressCallback,
    fast_score_weight: float,
) -> dict[str, np.ndarray]:
    """只对入围组件做横截面排名归一化，避免物化所有可能的组合。"""

    # Rank-normalise just the bounded training-selected pool. Keeping
    # these float32 panels avoids materialising every possible pair.
    ranks: dict[str, np.ndarray] = {}
    for value_id in selected_ids:
        ranks[value_id] = percentile_rank_panel(
            np.asarray(panel[value_index[value_id]], dtype=float)
        )
        if on_score is not None:
            on_score(fast_score_weight, "正在归一化训练组件")
    return ranks


def _pair_candidate(
    left_id: str,
    right_id: str,
    operation: str,
    *,
    ranks: Mapping[str, np.ndarray],
    label_values: np.ndarray,
    config: SwingIndicatorConfig,
    train_dates: slice,
    validation_dates: slice,
    label: str,
    catalog: IndicatorCatalog,
) -> dict[str, object] | None:
    """计算一对组合的训练/验证段指标，验证样本不足时返回 None。"""

    feature = combine_rank_panels(ranks[left_id], ranks[right_id], operation)
    train_metric = fast_rank_ic(
        feature[:, train_dates],
        label_values[:, train_dates],
        min_cross_section=config.min_cross_section,
    )
    validation_metric = fast_rank_ic(
        feature[:, validation_dates],
        label_values[:, validation_dates],
        min_cross_section=config.min_cross_section,
    )
    if operation == "rank_ratio" and _metric_number(validation_metric, "signed_ic_mean") < 0:
        left_id, right_id = right_id, left_id
        train_metric = _reverse_fast_metric_direction(train_metric)
        validation_metric = _reverse_fast_metric_direction(validation_metric)
    if _metric_number(validation_metric, "ic_days") < MIN_IC_DAYS:
        return None
    candidate_id = f"pair:{operation}:{left_id}:{right_id}"
    left_name = display_name_for(left_id, catalog)
    right_name = display_name_for(right_id, catalog)
    expression = _pair_expression(left_name, right_name, operation)
    return {
        "candidate_id": candidate_id,
        "left_value_id": left_id,
        "left_display_name": left_name,
        "right_value_id": right_id,
        "right_display_name": right_name,
        "operation": operation,
        "operation_display_name": PAIR_OPERATION_NAMES[operation],
        "expression": expression,
        "label": label,
        "train": train_metric,
        "validation": validation_metric,
        "training_validation_direction_stable": _directions_match(train_metric, validation_metric),
        "holdout": None,
        "direction_stable": None,
    }


def _build_pair_candidates(
    selected_ids: Sequence[str],
    *,
    ranks: Mapping[str, np.ndarray],
    label_values: np.ndarray,
    config: SwingIndicatorConfig,
    train_dates: slice,
    validation_dates: slice,
    label: str,
    catalog: IndicatorCatalog,
    on_score: ScoreProgressCallback,
    pair_score_weight: float,
) -> tuple[list[dict[str, object]], int, int]:
    """枚举受限组合池里的所有指标对与操作，返回（候选列表, 生成数, 合格数）。"""

    label_candidates: list[dict[str, object]] = []
    generated_count = 0
    eligible_count = 0
    for left_position, left_id in enumerate(selected_ids):
        for right_id in selected_ids[left_position + 1 :]:
            for operation in ("rank_gap", "rank_ratio", "cross_up", "cross_down"):
                candidate = _pair_candidate(
                    left_id,
                    right_id,
                    operation,
                    ranks=ranks,
                    label_values=label_values,
                    config=config,
                    train_dates=train_dates,
                    validation_dates=validation_dates,
                    label=label,
                    catalog=catalog,
                )
                generated_count += 1
                if candidate is not None:
                    eligible_count += 1
                    label_candidates.append(candidate)
                if on_score is not None:
                    on_score(pair_score_weight, "正在验证段筛选双指标组合")
    return label_candidates, generated_count, eligible_count


def _pair_candidate_rank_key(item: Mapping[str, object]) -> tuple[bool, float, float]:
    """入围组合排序键：方向稳定优先，其次按验证段快速指标排名。"""

    ic_key, icir_key = _fast_metric_rank_key(item.get("validation"))
    return (not bool(item.get("training_validation_direction_stable")), ic_key, icir_key)


def _evaluate_pair_finalists(
    finalists: list[dict[str, object]],
    *,
    ranks: Mapping[str, np.ndarray],
    label_values: np.ndarray,
    config: SwingIndicatorConfig,
    holdout_dates: slice,
    label: str,
    on_score: ScoreProgressCallback,
    permutation_score_weight: float,
) -> list[IndicatorScore]:
    """在留出段复核入围组合，返回各自的 IndicatorScore。"""

    scores: list[IndicatorScore] = []
    for rank, candidate in enumerate(finalists, start=1):
        candidate["validation_rank"] = rank
        left_id = str(candidate["left_value_id"])
        right_id = str(candidate["right_value_id"])
        operation = str(candidate["operation"])
        feature = combine_rank_panels(ranks[left_id], ranks[right_id], operation)
        score = score_indicator(
            np.asarray(feature[:, holdout_dates], dtype=float),
            np.asarray(label_values[:, holdout_dates], dtype=float),
            value_id=str(candidate["candidate_id"]),
            display_name=str(candidate["expression"]),
            label=label,
            min_cross_section=config.min_cross_section,
            block_size=config.block_size,
            permutations=config.permutations,
            seed=DEFAULT_SEED,
            alpha=config.alpha,
        )
        scores.append(score)
        if on_score is not None:
            on_score(permutation_score_weight, "正在留出段复核双指标候选")
    return scores


class _SwingScoringMixin:
    """Indicator and pair scoring passes over the shared swing panel."""

    def _rank_panel(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        config: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        dates: slice,
        on_score: Callable[[], None],
    ) -> dict[tuple[str, str], dict[str, object]]:
        """Measure all singles quickly for component selection and split display."""

        results: dict[tuple[str, str], dict[str, object]] = {}
        for value_index, value_id in enumerate(value_ids):
            values = np.asarray(panel[value_index][:, dates], dtype=float)
            for label_index, label in enumerate(config.labels):
                results[(value_id, label)] = fast_rank_ic(
                    values,
                    np.asarray(labels[label_index][:, dates], dtype=float),
                    min_cross_section=config.min_cross_section,
                )
                on_score()
        return results

    def _score_combinations(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        config: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        train_metrics: dict[tuple[str, str], dict[str, object]],
        train_dates: slice,
        validation_dates: slice,
        holdout_dates: slice,
        tradeable_labels: tuple[str, ...],
        fast_score_weight: float,
        pair_score_weight: float,
        permutation_score_weight: float,
        on_score: ScoreProgressCallback,
    ) -> tuple[list[dict[str, object]], dict[str, object], list[IndicatorScore]]:
        """Search a bounded pair pool; validation ranks, holdout only evaluates."""

        catalog = default_indicator_catalog()
        value_index = {value_id: index for index, value_id in enumerate(value_ids)}
        label_index: dict[str, int] = {label: index for index, label in enumerate(config.labels)}
        candidates: list[dict[str, object]] = []
        holdout_scores: list[IndicatorScore] = []
        counts: dict[str, object] = {}

        for label in tradeable_labels:
            selected_ids = _select_pair_components(value_ids, train_metrics, label)
            label_counts: dict[str, object] = {
                "selected_components": selected_ids,
                "generated": 0,
                "validation_eligible": 0,
                "holdout_evaluated": 0,
            }
            counts[label] = label_counts
            if len(selected_ids) < 2:
                continue

            ranks = _rank_selected_components(
                panel,
                value_index,
                selected_ids,
                on_score=on_score,
                fast_score_weight=fast_score_weight,
            )
            label_values = np.asarray(labels[label_index[label]], dtype=float)
            label_candidates, generated_count, eligible_count = _build_pair_candidates(
                selected_ids,
                ranks=ranks,
                label_values=label_values,
                config=config,
                train_dates=train_dates,
                validation_dates=validation_dates,
                label=label,
                catalog=catalog,
                on_score=on_score,
                pair_score_weight=pair_score_weight,
            )
            label_candidates.sort(key=_pair_candidate_rank_key)
            label_counts["generated"] = generated_count
            label_counts["validation_eligible"] = eligible_count
            finalists = label_candidates[:HOLDOUT_FINALIST_LIMIT_PER_LABEL]
            holdout_scores.extend(
                _evaluate_pair_finalists(
                    finalists,
                    ranks=ranks,
                    label_values=label_values,
                    config=config,
                    holdout_dates=holdout_dates,
                    label=label,
                    on_score=on_score,
                    permutation_score_weight=permutation_score_weight,
                )
            )
            if finalists:
                label_counts["holdout_evaluated"] = len(finalists)
            candidates.extend(finalists)

        return candidates, counts, holdout_scores

    def _score_panel(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        config: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        dates: slice,
        progress_callback: ScoreProgressCallback = None,
    ) -> list[IndicatorScore]:
        catalog = default_indicator_catalog()
        scores: list[IndicatorScore] = []
        done = 0
        for value_index, value_id in enumerate(value_ids):
            matrix = np.asarray(panel[value_index][:, dates], dtype=float)
            for label_index, label in enumerate(config.labels):
                scores.append(
                    score_indicator(
                        matrix,
                        np.asarray(labels[label_index][:, dates], dtype=float),
                        value_id=value_id,
                        display_name=display_name_for(value_id, catalog),
                        label=label,
                        min_cross_section=config.min_cross_section,
                        block_size=config.block_size,
                        permutations=config.permutations,
                        seed=DEFAULT_SEED,
                        alpha=config.alpha,
                    )
                )
                done += 1
                if progress_callback is not None:
                    progress_callback(float(done), "正在验证段逐日打分")
        return scores
