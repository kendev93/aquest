"""Cut a whole market into swings and describe what those swings look like.

The service exists so the question "what counts as a big move?" can be
answered with data instead of taste. It reads the universe in bounded batches,
cuts every stock with each requested threshold, and reduces the result to
duration and amplitude distributions - never materialising a full panel of
segments, which is what would otherwise make a 5,000-stock scan fall over.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.market_data.adapter import BatchMarketDataAdapter
from aquest.market_data.adjustment import CorporateAction
from aquest.market_data.models import StockRef
from aquest.strategy_discovery.catalog import IndicatorCatalog, default_indicator_catalog

from .combinations import (
    HOLDOUT_FINALIST_LIMIT_PER_LABEL as HOLDOUT_FINALIST_LIMIT_PER_LABEL,
)
from .combinations import (
    PAIR_COMPONENT_LIMIT as PAIR_COMPONENT_LIMIT,
)
from .combinations import (
    PAIR_OPERATION_NAMES as PAIR_OPERATION_NAMES,
)
from .combinations import (
    combine_rank_panels as combine_rank_panels,
)
from .combinations import (
    fast_rank_ic as fast_rank_ic,
)
from .combinations import (
    percentile_rank_panel as percentile_rank_panel,
)
from .combinations import (
    split_trading_days,
)
from .conditions import TRADEABLE_LABELS, build_condition_plan
from .models import MAX_PANEL_BYTES as MAX_PANEL_BYTES
from .models import SwingIndicatorConfig, SwingOverviewConfig
from .overview import SwingAccumulator
from .scoring import DEFAULT_SEED, IndicatorScore, annotate_significance, score_indicator
from .scoring import MIN_IC_DAYS as MIN_IC_DAYS
from .segments import atr_percent, split_swings
from .swing_panel import (
    PANEL_DIR_PREFIX as PANEL_DIR_PREFIX,
)
from .swing_panel import (
    PANEL_DTYPE as PANEL_DTYPE,
)
from .swing_panel import (
    PANEL_MEMORY_SAFETY as PANEL_MEMORY_SAFETY,
)
from .swing_panel import (
    STALE_PANEL_SECONDS as STALE_PANEL_SECONDS,
)
from .swing_panel import (
    _available_memory_bytes as _available_memory_bytes,
)
from .swing_panel import (
    _check_panel_budget,
    _clear_stale_panels,
)
from .swing_panel import (
    _write_stock as _write_stock,
)
from .swing_reporting import (
    _STABLE_DIRECTION_MIN_IC as _STABLE_DIRECTION_MIN_IC,
)
from .swing_reporting import (
    _build_comparison_board,
    _direction_stable,
    _directions_match,
    _empty_study_payload,
    _rank_single_comparison_candidates,
    _rank_validation_scores,
    _study_reason,
    _years_between,
)
from .swing_reporting import (
    _comparison_rank_key as _comparison_rank_key,
)
from .swing_reporting import (
    _fast_metric_rank_key as _fast_metric_rank_key,
)
from .swing_reporting import (
    _has_finite_metric as _has_finite_metric,
)
from .swing_reporting import (
    _metric_number as _metric_number,
)
from .swing_reporting import (
    _pair_expression as _pair_expression,
)
from .swing_reporting import (
    _reverse_fast_metric_direction as _reverse_fast_metric_direction,
)
from .swing_reporting import (
    _score_metrics as _score_metrics,
)
from .swing_reporting import (
    _signed_direction as _signed_direction,
)
from .swing_scoring import ScoreProgressCallback as ScoreProgressCallback
from .swing_scoring import _SwingScoringMixin
from .values import custom_value_ids, formula_groups

ProgressCallback = Callable[[int, int], None] | None
#: ``indicator_study`` reports ``(current, total, stage)``. The stage is what
#: the UI prints; the numbers span calendar read, panel fill, split scoring,
#: pair evaluation and the final untouched holdout pass.
StudyProgressCallback = Callable[[int, int, str], None] | None
#: A calendar-scan step reads one stock's bars; a panel-fill step re-reads them
#: with warm-up, computes every indicator and cuts the swings. Measured on a
#: 1,000-stock / five-year run: 12.7s against 2.1s for the same number of steps.
_PANEL_FILL_WEIGHT = 6.0
#: Approximate cost of one permutation-tested indicator/label score, in scan
#: steps per stock. Fast rank-only training and pair ranking receive a smaller
#: weight because they do not build the date-by-date permutation matrix.
_SCORE_PAIR_WEIGHT = 0.00125
_FAST_SCORE_WEIGHT = 0.00015


@dataclass
class _StudyProgress:
    """波段指标研究的进度换算状态。"""

    progress_callback: StudyProgressCallback
    ref_total: int
    scan_units: float
    fill_units: float
    score_units: float
    total_steps: int
    permutation_score_weight: float
    fast_score_weight: float
    pair_score_weight: float
    score_done: float = 0.0

    def report(self, current: int, total: int, stage: str) -> None:
        if self.progress_callback is not None:
            self.progress_callback(min(current, total), total, stage)

    def panel_progress(self, current: int, _total: int) -> None:
        if current <= self.ref_total:
            done = float(current)
            stage = "正在扫描交易日"
        else:
            done = self.scan_units + (current - self.ref_total) * _PANEL_FILL_WEIGHT
            stage = "正在计算指标与切分波段"
        self.report(int(round(done)), self.total_steps, stage)

    def score_progress(self, units: float, stage: str) -> None:
        self.score_done = min(self.score_done + units, self.score_units)
        earned = self.scan_units + self.fill_units + self.score_done
        self.report(int(round(earned)), self.total_steps, stage)


@dataclass
class _StudyResult:
    """波段指标研究面板打分阶段的中间产物。"""

    filled: int
    split_metadata: dict[str, object] = field(default_factory=dict)
    train_metrics: dict[tuple[str, str], dict[str, object]] = field(default_factory=dict)
    validation_scores: list[IndicatorScore] = field(default_factory=list)
    combination_scores: list[dict[str, object]] = field(default_factory=list)
    combination_counts: dict[str, object] = field(default_factory=dict)
    pair_holdout_scores: list[IndicatorScore] = field(default_factory=list)
    single_finalists_by_label: dict[str, list[IndicatorScore]] = field(default_factory=dict)
    single_holdout_scores: list[IndicatorScore] = field(default_factory=list)


class SwingResearchService(_SwingScoringMixin):
    """Segment a universe and summarise the legs it produced."""

    def __init__(self, adapter: BatchMarketDataAdapter) -> None:
        self._adapter = adapter

    def overview(
        self,
        config: SwingOverviewConfig,
        progress_callback: ProgressCallback = None,
    ) -> dict[str, object]:
        """Run one overview; returns a JSON-ready payload."""

        resolved = config.normalized()
        refs = self._list_refs(resolved)
        total = len(refs)
        accumulators = {
            multiple: SwingAccumulator(multiple, min_bars=resolved.min_bars)
            for multiple in resolved.reversal_multiples
        }
        # Enough history for the ATR smoothing to settle before the first leg
        # is allowed to start; three times the window is plenty for Wilder.
        # Only meaningful when a window was requested - without a start date
        # the read already begins at the first bar on record, and the store
        # rejects a warm-up it cannot anchor.
        warmup = resolved.atr_window * 3 + 10 if resolved.start_date else 0
        start_timestamp = pd.Timestamp(resolved.start_date) if resolved.start_date else None
        end_timestamp = pd.Timestamp(resolved.end_date) if resolved.end_date else None

        scanned = 0
        first_seen: pd.Timestamp | None = None
        last_seen: pd.Timestamp | None = None
        for offset in range(0, total, resolved.batch_size):
            batch = refs[offset : offset + resolved.batch_size]
            frame = self._adapter.read_many_stocks(
                batch,
                start_date=resolved.start_date,
                end_date=resolved.end_date,
                warmup_bars=warmup,
            )
            if not frame.empty:
                frame = frame.reset_index(drop=True)
                timestamps = pd.to_datetime(frame["date"])
                in_window = timestamps.notna()
                if start_timestamp is not None:
                    in_window &= timestamps >= start_timestamp
                if end_timestamp is not None:
                    in_window &= timestamps <= end_timestamp
                visible = timestamps[in_window]
                if not visible.empty:
                    batch_first, batch_last = visible.min(), visible.max()
                    first_seen = batch_first if first_seen is None else min(first_seen, batch_first)
                    last_seen = batch_last if last_seen is None else max(last_seen, batch_last)
                for _, group in frame.groupby(["market", "code"], sort=True):
                    if not in_window.loc[group.index].any():
                        continue
                    scanned += 1
                    self._accumulate(
                        group,
                        accumulators,
                        resolved,
                        start_timestamp,
                        end_timestamp,
                    )
            if progress_callback is not None:
                progress_callback(min(offset + len(batch), total), total)

        years = _years_between(first_seen, last_seen)
        return {
            "stock_count": total,
            "scanned_stocks": scanned,
            "min_bars": resolved.min_bars,
            "atr_window": resolved.atr_window,
            "date_range": {
                "start": first_seen.strftime("%Y-%m-%d") if first_seen is not None else None,
                "end": last_seen.strftime("%Y-%m-%d") if last_seen is not None else None,
                "years": years,
            },
            "scenarios": [
                accumulator.summary(years=years).to_dict() for accumulator in accumulators.values()
            ],
        }

    def indicator_study(
        self,
        config: SwingIndicatorConfig,
        progress_callback: StudyProgressCallback = None,
    ) -> dict[str, object]:
        """Score indicators and bounded pair features on chronological splits."""

        resolved = config.normalized()
        value_ids = self._resolve_value_ids(resolved)
        refs = self._list_refs(resolved)
        tradeable_labels = tuple(label for label in resolved.labels if label in TRADEABLE_LABELS)
        progress = self._study_progress(
            resolved,
            value_ids,
            refs,
            tradeable_labels,
            progress_callback,
        )
        empty = _empty_study_payload(resolved, value_ids, stock_count=len(refs))
        if not refs or not value_ids:
            empty["reason"] = "没有可研究的股票或指标"
            progress.report(progress.total_steps, progress.total_steps, "没有可研究的对象")
            return empty

        calendar, rows = self._scan_calendar(refs, resolved, progress.panel_progress)
        if calendar.size == 0 or not rows:
            empty["reason"] = "选定区间内没有任何日线数据"
            progress.report(progress.total_steps, progress.total_steps, "区间内没有数据")
            return empty

        _clear_stale_panels()
        with TemporaryDirectory(prefix=PANEL_DIR_PREFIX) as directory:
            panel, labels = self._open_study_panel(
                directory,
                resolved,
                value_ids,
                calendar,
                rows,
                tradeable_labels,
            )
            try:
                study = self._score_study_panel(
                    panel,
                    labels,
                    resolved,
                    value_ids,
                    refs,
                    calendar,
                    rows,
                    tradeable_labels,
                    progress,
                )
                if study.filled == 0:
                    empty["reason"] = "没有股票能同时在区间内提供指标与波段标签"
                    progress.report(progress.total_steps, progress.total_steps, "没有可用的样本")
                    return empty
            finally:
                del panel
        progress.report(progress.total_steps, progress.total_steps, "正在整理结论")
        return self._build_study_payload(resolved, value_ids, refs, calendar, study)

    def _study_progress(
        self,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        refs: list[StockRef],
        tradeable_labels: tuple[str, ...],
        progress_callback: StudyProgressCallback,
    ) -> _StudyProgress:
        ref_total = len(refs)
        scan_units = float(ref_total)
        fill_units = scan_units * _PANEL_FILL_WEIGHT
        validation_score_count = len(value_ids) * len(resolved.labels)
        training_scores = len(value_ids) * len(resolved.labels)
        unordered_component_pairs = PAIR_COMPONENT_LIMIT * (PAIR_COMPONENT_LIMIT - 1) // 2
        max_pairs_per_label = unordered_component_pairs * len(PAIR_OPERATION_NAMES)
        max_pair_scores = len(tradeable_labels) * max_pairs_per_label
        max_holdout_scores = len(tradeable_labels) * HOLDOUT_FINALIST_LIMIT_PER_LABEL * 2
        permutation_score_weight = max(
            1.0, _SCORE_PAIR_WEIGHT * (1 + resolved.permutations) * ref_total
        )
        fast_score_weight = max(0.1, _FAST_SCORE_WEIGHT * ref_total)
        pair_score_weight = fast_score_weight * 2
        score_units = max(
            validation_score_count * permutation_score_weight
            + max_holdout_scores * permutation_score_weight
            + training_scores * fast_score_weight
            + len(tradeable_labels) * PAIR_COMPONENT_LIMIT * fast_score_weight
            + max_pair_scores * pair_score_weight,
            1.0,
        )
        return _StudyProgress(
            progress_callback=progress_callback,
            ref_total=ref_total,
            scan_units=scan_units,
            fill_units=fill_units,
            score_units=score_units,
            total_steps=max(int(round(scan_units + fill_units + score_units)), 1),
            permutation_score_weight=permutation_score_weight,
            fast_score_weight=fast_score_weight,
            pair_score_weight=pair_score_weight,
        )

    def _open_study_panel(
        self,
        directory: str,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        calendar: np.ndarray,
        rows: dict[str, int],
        tradeable_labels: tuple[str, ...],
    ) -> tuple[np.memmap, np.ndarray]:
        path = os.path.join(directory, "panel.dat")
        shape = (len(value_ids), len(rows), calendar.size)
        cell = np.dtype(PANEL_DTYPE).itemsize
        # The panel is a memmap, but the labels sit in RAM beside it, so a
        # budget that only counted the file would understate what the run
        # actually asks the machine for.
        panel_cells = int(np.prod(shape))
        label_cells = len(resolved.labels) * len(rows) * calendar.size
        required = (panel_cells + label_cells) * cell
        pair_scratch_cells = (
            (PAIR_COMPONENT_LIMIT + 24) * len(rows) * calendar.size if tradeable_labels else 0
        )
        _check_panel_budget(required, memory_extra_bytes=pair_scratch_cells * cell)
        panel = np.memmap(path, dtype=PANEL_DTYPE, mode="w+", shape=shape)
        panel[:] = np.nan
        labels = np.full(
            (len(resolved.labels), len(rows), calendar.size),
            np.nan,
            dtype=PANEL_DTYPE,
        )
        return panel, labels

    def _study_splits(
        self,
        calendar: np.ndarray,
        resolved: SwingIndicatorConfig,
    ) -> tuple[slice, slice, slice, dict[str, object]]:
        """切分训练/验证/留出段并补齐口径说明。"""

        split_slices, split_metadata = split_trading_days(calendar, resolved.horizon)
        split_metadata["method"] = "按交易日顺序固定切分 60/20/20，并在边界清除前视窗口"
        split_metadata["holdout_policy"] = "只复核验证段选出的候选，不参与筛选或排序"
        split_metadata["attribution_note"] = (
            "波段高低点标签仅作事后归因；只有近期将启动上涨/下跌标签可交易"
        )
        return (
            split_slices["train"],
            split_slices["validation"],
            split_slices["holdout"],
            split_metadata,
        )

    def _score_validation_scores(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        validation_slice: slice,
        progress: _StudyProgress,
    ) -> list[IndicatorScore]:
        """对验证段逐日横截面打分并标注显著性。"""

        validation_scores = self._score_panel(
            panel,
            labels,
            resolved,
            value_ids,
            validation_slice,
            lambda _done, _stage: progress.score_progress(
                progress.permutation_score_weight, "正在逐日横截面打分"
            ),
        )
        return annotate_significance(validation_scores, alpha=resolved.alpha)

    def _score_study_panel(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        refs: list[StockRef],
        calendar: np.ndarray,
        rows: dict[str, int],
        tradeable_labels: tuple[str, ...],
        progress: _StudyProgress,
    ) -> _StudyResult:
        filled = self._fill_panel(
            refs,
            resolved,
            value_ids,
            calendar,
            rows,
            panel,
            labels,
            progress.panel_progress,
        )
        if filled == 0:
            return _StudyResult(filled=0)
        train_slice, validation_slice, holdout_slice, split_metadata = self._study_splits(
            calendar, resolved
        )
        train_metrics = self._rank_panel(
            panel,
            labels,
            resolved,
            value_ids,
            train_slice,
            lambda: progress.score_progress(progress.fast_score_weight, "正在计算训练段指标"),
        )
        validation_scores = self._score_validation_scores(
            panel,
            labels,
            resolved,
            value_ids,
            validation_slice,
            progress,
        )
        combination_scores, combination_counts, pair_holdout_scores = self._score_combinations(
            panel,
            labels,
            resolved,
            value_ids,
            train_metrics,
            train_slice,
            validation_slice,
            holdout_slice,
            tradeable_labels,
            progress.fast_score_weight,
            progress.pair_score_weight,
            progress.permutation_score_weight,
            progress.score_progress,
        )
        single_finalists_by_label, single_holdout_scores = self._score_single_holdout(
            panel,
            labels,
            resolved,
            value_ids,
            validation_scores,
            train_metrics,
            tradeable_labels,
            holdout_slice,
            progress,
        )
        return _StudyResult(
            filled=filled,
            split_metadata=split_metadata,
            train_metrics=train_metrics,
            validation_scores=validation_scores,
            combination_scores=combination_scores,
            combination_counts=combination_counts,
            pair_holdout_scores=pair_holdout_scores,
            single_finalists_by_label=single_finalists_by_label,
            single_holdout_scores=single_holdout_scores,
        )

    def _score_single_holdout(
        self,
        panel: np.memmap,
        labels: np.ndarray,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        validation_scores: list[IndicatorScore],
        train_metrics: dict[tuple[str, str], dict[str, object]],
        tradeable_labels: tuple[str, ...],
        holdout_slice: slice,
        progress: _StudyProgress,
    ) -> tuple[dict[str, list[IndicatorScore]], list[IndicatorScore]]:
        single_finalists_by_label: dict[str, list[IndicatorScore]] = {}
        single_holdout_scores: list[IndicatorScore] = []
        value_index = {value_id: index for index, value_id in enumerate(value_ids)}
        label_index: dict[str, int] = {label: index for index, label in enumerate(resolved.labels)}
        for label in tradeable_labels:
            finalists = _rank_single_comparison_candidates(
                (
                    score
                    for score in validation_scores
                    if score.label == label and score.ic_days > 0
                ),
                train_metrics,
            )[:HOLDOUT_FINALIST_LIMIT_PER_LABEL]
            single_finalists_by_label[label] = finalists
            for score in finalists:
                index = value_index[score.value_id]
                single_holdout_scores.append(
                    score_indicator(
                        np.asarray(panel[index][:, holdout_slice], dtype=float),
                        np.asarray(labels[label_index[label]][:, holdout_slice], dtype=float),
                        value_id=score.value_id,
                        display_name=score.display_name,
                        label=label,
                        min_cross_section=resolved.min_cross_section,
                        block_size=resolved.block_size,
                        permutations=resolved.permutations,
                        seed=DEFAULT_SEED,
                        alpha=resolved.alpha,
                    )
                )
                progress.score_progress(
                    progress.permutation_score_weight, "正在留出段复核单指标候选"
                )
        return single_finalists_by_label, single_holdout_scores

    def _build_study_payload(
        self,
        resolved: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        refs: list[StockRef],
        calendar: np.ndarray,
        study: _StudyResult,
    ) -> dict[str, object]:
        ordered = _rank_validation_scores(study.validation_scores)
        significant_count = sum(1 for item in ordered if item.significant)
        all_holdout_scores = study.single_holdout_scores + study.pair_holdout_scores
        annotated_holdout = annotate_significance(all_holdout_scores, alpha=resolved.alpha)
        holdout_by_key = {(item.value_id, item.label): item for item in annotated_holdout}
        comparison_candidates = _build_comparison_board(
            tuple(label for label in resolved.labels if label in TRADEABLE_LABELS),
            study.single_finalists_by_label,
            study.combination_scores,
            study.train_metrics,
            holdout_by_key,
        )
        score_payloads = self._study_score_payloads(ordered, study.train_metrics, holdout_by_key)
        for candidate in study.combination_scores:
            holdout = holdout_by_key.get((str(candidate["candidate_id"]), str(candidate["label"])))
            candidate["holdout"] = _score_metrics(holdout) if holdout is not None else None
            candidate["direction_stable"] = _direction_stable(
                candidate.get("train"), candidate.get("validation"), holdout
            )

        payload = _empty_study_payload(resolved, value_ids, stock_count=len(refs))
        payload.update(
            {
                "scanned_stocks": study.filled,
                "date_range": {
                    "start": str(calendar[0].astype("datetime64[D]")),
                    "end": str(calendar[-1].astype("datetime64[D]")),
                    "days": int(calendar.size),
                },
                "split_metadata": study.split_metadata,
                "scores": score_payloads,
                "comparison_candidates": comparison_candidates,
                "comparison_summary": {
                    "finalists_per_type_per_label": HOLDOUT_FINALIST_LIMIT_PER_LABEL,
                    "ranking_basis": ("训练到验证方向一致优先，其次按验证段 |IC| 与 ICIR 排序"),
                    "validation_q_policy": (
                        "组合全量验证池未做置换检验；单指标验证 q 仅展示，不用于混合排序"
                    ),
                    "holdout_q_policy": ("对入围单指标与组合统一做多重检验校正，仅用于复核"),
                    "holdout_usage": "不参与候选筛选或排序",
                },
                "combination_scores": study.combination_scores,
                "combination_summary": {
                    "component_limit_per_label": PAIR_COMPONENT_LIMIT,
                    "finalists_per_label": HOLDOUT_FINALIST_LIMIT_PER_LABEL,
                    "candidate_counts": study.combination_counts,
                    "operations": dict(PAIR_OPERATION_NAMES),
                    "ranking_basis": (
                        "训练段选组件，训练/验证方向一致优先，再按验证段 |IC| 与 ICIR 排序"
                    ),
                    "holdout_usage": "仅展示验证段前列候选的独立表现，不改变候选排序",
                    "value_scale": "每个交易日先转为横截面分位；分位差、分位比及分位上/下穿",
                    "inverse_ratio_deduplicated": True,
                    "direct_rule_support": False,
                },
                "significant_count": significant_count,
                "reason": _study_reason(ordered, significant_count),
                # Ready-to-paste rules: the study's findings expressed in the
                # shape the condition research consumes as its baseline.
                "condition_plan": build_condition_plan(ordered),
            }
        )
        return payload

    @staticmethod
    def _study_score_payloads(
        ordered: list[IndicatorScore],
        train_metrics: Mapping[tuple[str, str], dict[str, object]],
        holdout_by_key: Mapping[tuple[str, str], IndicatorScore],
    ) -> list[dict[str, object]]:
        score_payloads: list[dict[str, object]] = []
        for score in ordered:
            key = (score.value_id, score.label)
            train = train_metrics.get(key)
            holdout = holdout_by_key.get(key)
            item = score.to_dict()
            item.update(
                {
                    "train": train,
                    "validation": _score_metrics(score),
                    "holdout": _score_metrics(holdout) if holdout is not None else None,
                    "holdout_evaluated": holdout is not None,
                    "training_validation_direction_stable": _directions_match(train, score),
                    "direction_stable": _direction_stable(train, score, holdout),
                }
            )
            score_payloads.append(item)
        return score_payloads

    def _resolve_value_ids(self, config: SwingIndicatorConfig) -> tuple[str, ...]:
        """Rankable technical outputs plus the allow-listed custom ones.

        The older custom formulas are allow-listed by prior cross-section
        measurements. 主力吸筹 and 突破信号 are also allow-listed for the requested
        exploration; their pulse outputs can be sparse, which is reported by the
        resulting sample counts.
        """

        catalog: IndicatorCatalog = default_indicator_catalog()
        technical = FORMULA_REGISTRY.formula("technical")
        available = {
            value_id for value_id in catalog.rankable_ids if value_id.startswith("technical.")
        }
        if config.include_custom:
            available.update(custom_value_ids())
        if config.value_ids:
            requested = tuple(catalog.canonical_id(item) for item in config.value_ids)
            unknown = tuple(item for item in requested if item not in available)
            if unknown:
                raise ValueError(
                    f"以下指标不能用于波段研究: {', '.join(unknown)}；"
                    "只支持 technical 公式中可排序的无量纲指标，"
                    "以及自定义指标白名单中的输出"
                )
            return tuple(item for item in requested if item in available)
        ordered = tuple(
            f"technical.{name}"
            for name in technical.value_names
            if f"technical.{name}" in available
        )
        if config.include_custom:
            ordered += tuple(item for item in custom_value_ids() if item in available)
        return ordered

    def _scan_calendar(
        self,
        refs: list[StockRef],
        config: SwingIndicatorConfig,
        progress_callback: ProgressCallback,
    ) -> tuple[np.ndarray, dict[str, int]]:
        """Collect the trading days and the stocks that actually have bars.

        The panel needs one shared date axis and one row per stock, and the
        only honest way to get either is to look first. The read deliberately
        skips warm-up so the axis holds exactly the study window and the row
        map only names stocks that will contribute at least one cell.
        """

        seen_days: set[pd.Timestamp] = set()
        rows: dict[str, int] = {}
        total = len(refs)
        presence = getattr(self._adapter, "read_many_bar_presence", None)
        if callable(presence):
            # 只需要日历轴和「哪些票有行情」，不必把整段 OHLCV 搬进内存。
            dates, present = presence(refs, start_date=config.start_date, end_date=config.end_date)
            if progress_callback is not None:
                progress_callback(total, total * 2)
            if not dates:
                return np.array([], dtype="datetime64[ns]"), {}
            rows = {f"{market}{code}": index for index, (market, code) in enumerate(present)}
            return np.array(dates, dtype="datetime64[ns]"), rows
        for offset in range(0, total, config.batch_size):
            batch = refs[offset : offset + config.batch_size]
            frame = self._adapter.read_many_stocks(
                batch,
                start_date=config.start_date,
                end_date=config.end_date,
            )
            if not frame.empty:
                seen_days.update(pd.to_datetime(frame["date"]).unique())
                for key in pd.unique(frame["market"].astype(str) + frame["code"].astype(str)):
                    if key not in rows:
                        rows[key] = len(rows)
            if progress_callback is not None:
                progress_callback(min(offset + len(batch), total), total * 2)
        if not seen_days:
            return np.array([], dtype="datetime64[ns]"), {}
        return np.array(sorted(seen_days), dtype="datetime64[ns]"), rows

    def _fill_panel(
        self,
        refs: list[StockRef],
        config: SwingIndicatorConfig,
        value_ids: tuple[str, ...],
        dates: np.ndarray,
        rows: dict[str, int],
        panel: np.memmap,
        labels: np.ndarray,
        progress_callback: ProgressCallback,
    ) -> int:
        """Second pass: compute indicators, cut swings, write both to the panel."""

        groups = formula_groups(value_ids)
        # Every involved formula needs its own warm-up, and the longest one wins:
        # a formula computed on too little history returns NaNs, which would
        # silently shrink the cross-section instead of failing loudly.
        warmup = max(FORMULA_REGISTRY.formula(formula_id).recommended_bars for formula_id in groups)
        # Warm-up only makes sense against a window: without a start date the
        # read already begins at the first bar on record, and the store rejects
        # a warm-up it cannot anchor.
        warmup = warmup if config.start_date else 0
        start_timestamp = pd.Timestamp(config.start_date) if config.start_date else None
        end_timestamp = pd.Timestamp(config.end_date) if config.end_date else None
        calendar_index = pd.DatetimeIndex(dates)

        filled = 0
        total = len(refs)
        for offset in range(0, total, config.batch_size):
            batch = refs[offset : offset + config.batch_size]
            frame = self._adapter.read_many_stocks(
                batch,
                start_date=config.start_date,
                end_date=config.end_date,
                warmup_bars=warmup,
            )
            # 事件跟着这一批行情一次取，避免逐标的查询。
            actions_lookup: dict[str, tuple[CorporateAction, ...]] = {}
            loader = getattr(self._adapter, "load_corporate_actions", None)
            if callable(loader):
                actions_lookup = {
                    f"{market}{code}": actions
                    for (market, code), actions in loader(
                        [(str(item.market), str(item.code)) for item in batch]
                    ).items()
                }
            if not frame.empty:
                keys = frame["market"].astype(str) + frame["code"].astype(str)
                for key, group in frame.groupby(keys, sort=True):
                    row = rows.get(str(key))
                    if row is None:
                        continue
                    if _write_stock(
                        group,
                        config,
                        groups,
                        len(value_ids),
                        calendar_index,
                        start_timestamp,
                        end_timestamp,
                        panel,
                        labels,
                        row,
                        actions_lookup.get(str(key), ()),
                    ):
                        filled += 1
            if progress_callback is not None:
                progress_callback(total + min(offset + len(batch), total), total * 2)
        return filled

    def _list_refs(self, config: SwingOverviewConfig | SwingIndicatorConfig) -> list[StockRef]:
        refs = self._adapter.list_stock_refs(
            config.vipdoc_path,
            config.universe,
            instrument_types=config.instrument_types or None,
            boards=config.boards or None,
        )
        if config.limit_stocks is not None:
            refs = refs[: config.limit_stocks]
        return refs

    @staticmethod
    def _accumulate(
        group: pd.DataFrame,
        accumulators: dict[float, SwingAccumulator],
        config: SwingOverviewConfig,
        start_timestamp: pd.Timestamp | None,
        end_timestamp: pd.Timestamp | None,
    ) -> None:
        """Cut one stock once per threshold, keeping only in-window starts.

        A leg is in the study when it *started* inside the window, even if it
        ran past the end date: the start is what the study will later try to
        predict. Warm-up bars therefore only feed the ATR, never the counts.
        """

        if len(group) < 2:
            return
        timestamps = pd.to_datetime(group["date"])
        keep = pd.Series(True, index=group.index)
        if start_timestamp is not None:
            keep &= timestamps >= start_timestamp
        if end_timestamp is not None:
            keep &= timestamps <= end_timestamp
        keep_values = keep.to_numpy(dtype=bool)
        atr = atr_percent(group, window=config.atr_window)
        for multiple, accumulator in accumulators.items():
            segments = split_swings(
                group,
                reversal_multiple=multiple,
                atr_window=config.atr_window,
                include_pending=config.include_pending,
                atr=atr,
            )
            if keep_values.all():
                accumulator.add(segments)
            else:
                accumulator.add([item for item in segments if keep_values[item.start_index]])
