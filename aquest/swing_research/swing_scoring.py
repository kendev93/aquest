"""Panel scoring, pair combination search and holdout evaluation for swing research."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

from aquest.strategy_discovery.catalog import default_indicator_catalog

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
            selected = components[:PAIR_COMPONENT_LIMIT]
            selected_ids = [value_id for value_id, _ in selected]
            label_counts: dict[str, object] = {
                "selected_components": selected_ids,
                "generated": 0,
                "validation_eligible": 0,
                "holdout_evaluated": 0,
            }
            counts[label] = label_counts
            if len(selected_ids) < 2:
                continue

            # Rank-normalise just the bounded training-selected pool. Keeping
            # these float32 panels avoids materialising every possible pair.
            ranks: dict[str, np.ndarray] = {}
            for value_id in selected_ids:
                ranks[value_id] = percentile_rank_panel(
                    np.asarray(panel[value_index[value_id]], dtype=float)
                )
                if on_score is not None:
                    on_score(fast_score_weight, "正在归一化训练组件")
            label_values = np.asarray(labels[label_index[label]], dtype=float)
            label_candidates: list[dict[str, object]] = []
            generated_count = 0
            eligible_count = 0

            def add_candidate(left_id: str, right_id: str, operation: str) -> None:
                nonlocal generated_count, eligible_count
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
                if (
                    operation == "rank_ratio"
                    and _metric_number(validation_metric, "signed_ic_mean") < 0
                ):
                    left_id, right_id = right_id, left_id
                    train_metric = _reverse_fast_metric_direction(train_metric)
                    validation_metric = _reverse_fast_metric_direction(validation_metric)
                candidate_id = f"pair:{operation}:{left_id}:{right_id}"
                left_name = display_name_for(left_id, catalog)
                right_name = display_name_for(right_id, catalog)
                expression = _pair_expression(left_name, right_name, operation)
                if _metric_number(validation_metric, "ic_days") >= MIN_IC_DAYS:
                    eligible_count += 1
                    label_candidates.append(
                        {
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
                            "training_validation_direction_stable": _directions_match(
                                train_metric, validation_metric
                            ),
                            "holdout": None,
                            "direction_stable": None,
                        }
                    )
                generated_count += 1
                if on_score is not None:
                    on_score(pair_score_weight, "正在验证段筛选双指标组合")

            for left_position, left_id in enumerate(selected_ids):
                for right_id in selected_ids[left_position + 1 :]:
                    for operation in ("rank_gap", "rank_ratio", "cross_up", "cross_down"):
                        add_candidate(left_id, right_id, operation)

            label_candidates.sort(
                key=lambda item: (
                    not bool(item["training_validation_direction_stable"]),
                    *_fast_metric_rank_key(item["validation"]),
                )
            )
            label_counts["generated"] = generated_count
            label_counts["validation_eligible"] = eligible_count
            finalists = label_candidates[:HOLDOUT_FINALIST_LIMIT_PER_LABEL]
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
                holdout_scores.append(score)
                label_counts["holdout_evaluated"] = len(finalists)
                if on_score is not None:
                    on_score(permutation_score_weight, "正在留出段复核双指标候选")
                candidates.append(candidate)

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
