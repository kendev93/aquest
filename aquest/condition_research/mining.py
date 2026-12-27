"""Interpretable contrastive rule mining over completed trade samples."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd

from aquest.screening.jobs import TaskCancelledError
from aquest.screening.models import ScreenCondition

from .mining_models import DuplicateCondition as DuplicateCondition
from .mining_models import MinedCondition as MinedCondition
from .mining_models import TopNContext as TopNContext
from .mining_models import build_top_n_context as build_top_n_context
from .mining_stats import (
    _DUPLICATE_AGREEMENT,
    _comparable_scale,
    _has_two_distinct,
    _permutation_max_lifts,
    _with_significance,
)
from .mining_stats import _bits as _bits
from .mining_stats import _grouped_outcome_rate as _grouped_outcome_rate
from .mining_stats import _jaccard as _jaccard
from .mining_stats import _phi_correlation as _phi_correlation
from .mining_stats import condition_signature as condition_signature
from .mining_stats import equivalent_condition_signatures as equivalent_condition_signatures

DEFAULT_QUANTILES = (0.2, 0.4, 0.6, 0.8)
# Two conditions whose hit vectors correlate at least this strongly are the same
# finding wearing different thresholds. See ``docs/archive/duplicate-merging-plan.md``:
# the same indicator at adjacent quantile thresholds lands near 0.6~0.7, while
# thresholds two quantiles apart drop to ~0.4 and stay separate - they are a
# different aggressiveness, not a repeat. Picking a cut point *within* one
# finding is what parameter sensitivity analysis is for, not what a candidate
# slot is for.
DEFAULT_DUPLICATE_CORRELATION = 0.6
# Defence in depth. The caller already restricts mined features to the
# cross-stock comparable set, so none of these should arrive today; they stay
# listed because "never mine an absolute price level into a shared threshold" is
# a correctness rule, not an incidental consequence of whoever builds the
# feature list. Nothing here is dead weight if that list ever widens.
_PRICE_SCALE_FEATURES = frozenset(
    {
        "technical.ma5",
        "technical.ma10",
        "technical.ma20",
        "technical.ma60",
        "technical.macd",
        "technical.macd_signal",
        "technical.macd_histogram",
        # Raw prices are absolute per stock; they are supported as user-written
        # condition operands but must never become a mined cross-stock threshold.
        "price.open",
        "price.high",
        "price.low",
        "price.close",
    }
)


@dataclass
class _MiningCollector:
    """挖掘过程中累积的候选、零分布池与基线缓存。"""

    candidates: list[tuple[MinedCondition, np.ndarray, bytes]] = field(default_factory=list)
    # The null distribution draws from every structurally usable mask, winners
    # and losers alike. See ``_candidate_for_mask`` for why the losers matter.
    null_pool: list[tuple[np.ndarray, bytes]] = field(default_factory=list)
    # Keyed by the valid-sample mask itself rather than by the feature pair:
    # when no feature has gaps, every pair shares one mask, and keying by pair
    # used to store hundreds of identical copies of it.
    baselines: dict[bytes, tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    # Packed form of each distinct evaluable-sample mask, built once per mask
    # rather than once per candidate pair.
    bit_cache: dict[bytes, int] = field(default_factory=dict)
    seen_rules: set[tuple[str, str, str | None, float | None]] = field(default_factory=set)

    def record(
        self,
        scored: tuple[MinedCondition | None, np.ndarray | None],
        valid: np.ndarray,
        group_codes: np.ndarray,
    ) -> None:
        """登记一次评分结果：结构可用的 mask 都进入零分布池。"""

        candidate, matched_global = scored
        if matched_global is None:
            return
        token = valid.tobytes()
        if token not in self.baselines:
            self.baselines[token] = (valid, group_codes[valid])
        self.null_pool.append((matched_global, token))
        if candidate is not None:
            self.candidates.append((candidate, matched_global, token))

    def try_rule(self, condition: ScreenCondition, excluded: frozenset[str]) -> bool:
        """登记条件并返回是否值得评分（未重复且不在排除名单中）。"""

        key = _condition_key(condition)
        if key in self.seen_rules or condition_signature(condition) in excluded:
            return False
        self.seen_rules.add(key)
        return True


@dataclass(frozen=True)
class _MiningContext:
    """挖掘时跨指标与指标对共享的数组、编码与参数。"""

    arrays: Mapping[str, np.ndarray]
    finite: Mapping[str, np.ndarray]
    comparable: Mapping[str, bool]
    previous_arrays: Mapping[str, np.ndarray]
    target_float: np.ndarray
    instrument_codes: np.ndarray
    group_codes: np.ndarray
    valid_symbols: np.ndarray
    min_support: int
    min_instruments: int
    top_n_context: TopNContext | None
    excluded: frozenset[str]
    collector: _MiningCollector


@dataclass(frozen=True)
class _PreparedMining:
    """挖掘前归一化好的特征编号、目标数组与上下文。"""

    feature_ids: tuple[str, ...]
    target_float: np.ndarray
    context: _MiningContext


def _validate_mining_arguments(
    min_support: int,
    min_instruments: int,
    limit: int,
    permutations: int,
    significance_quantile: float,
    duplicate_correlation: float,
    quantiles: Sequence[float],
) -> tuple[float, ...]:
    """校验挖掘参数并返回排序去重后的分位点。"""

    if min_support < 1:
        raise ValueError("最少支持样本数必须大于 0")
    if min_instruments < 1:
        raise ValueError("最少覆盖股票数必须大于 0")
    if limit < 1:
        raise ValueError("候选条件上限必须大于 0")
    if permutations < 0:
        raise ValueError("置换检验次数不能为负数")
    if not 0.0 < significance_quantile <= 1.0:
        raise ValueError("显著性分位数必须在 0 和 1 之间")
    # 1.0 means "only merge exact repeats", which is as close to off as the rule
    # gets - the 0.995 overlap fallback still applies below it.
    if not 0.5 <= duplicate_correlation <= 1.0:
        raise ValueError("同义条件合并门槛必须在 0.5 和 1 之间")
    resolved_quantiles = tuple(sorted(set(float(value) for value in quantiles)))
    if not resolved_quantiles or any(not 0.0 < value < 1.0 for value in resolved_quantiles):
        raise ValueError("候选分位数必须在 0 和 1 之间")
    return resolved_quantiles


def _previous_feature_arrays(
    previous_features: pd.DataFrame | None,
    feature_ids: tuple[str, ...],
    row_count: int,
) -> dict[str, np.ndarray]:
    """取前一日特征数组；缺列或长度不符时整段跳过。"""

    # 前一日特征：只在行列都对得上时才用来生成穿越候选，缺列或长度不符就整段跳过，
    # 而不是拿错位的行去编造「昨天的值」。
    if previous_features is None or len(previous_features) != row_count:
        return {}
    return {
        feature_id: pd.to_numeric(previous_features[feature_id], errors="coerce").to_numpy(
            dtype=float
        )
        for feature_id in feature_ids
        if feature_id in previous_features.columns
    }


def _prepare_mining_inputs(
    features: pd.DataFrame,
    outcomes: Sequence[bool] | pd.Series,
    instruments: Sequence[str] | pd.Series,
    sample_groups: Sequence[str] | pd.Series | None,
    *,
    previous_features: pd.DataFrame | None,
    top_n_context: TopNContext | None,
    excluded: frozenset[str],
    min_support: int,
    min_instruments: int,
) -> _PreparedMining | None:
    """把输入归一化为布尔目标、整数分组编码与特征数组。

    Sample keys are factorized to integer codes once so the per-candidate work
    stays vectorized. ``pd.factorize`` hands out codes in order of first
    appearance, which is the same order the earlier dict-based implementation
    iterated, keeping results reproducible.
    """

    target = np.asarray(outcomes, dtype=bool)
    symbols = np.asarray(instruments, dtype=object)
    groups = (
        np.asarray(sample_groups, dtype=object)
        if sample_groups is not None
        else np.arange(len(target), dtype=object)
    )
    if target.ndim != 1 or symbols.ndim != 1:
        raise ValueError("交易样本必须是一维数据")
    if groups.ndim != 1 or len(features) != len(target) or len(target) != len(symbols):
        raise ValueError("样本数量不一致")
    if len(target) != len(groups):
        raise ValueError("样本数量不一致")
    if len(target) == 0 or features.empty:
        return None
    valid_symbols = pd.notna(symbols) & pd.notna(groups)
    if top_n_context is not None and top_n_context.values.size != len(target):
        # The context is indexed by full-sample position. A length mismatch would
        # silently score unrelated rows, so drop the diagnostic instead.
        top_n_context = None
    feature_ids = tuple(str(column) for column in features.columns)
    arrays = {
        feature_id: pd.to_numeric(features[feature_id], errors="coerce").to_numpy(dtype=float)
        for feature_id in feature_ids
    }
    finite = {feature_id: np.isfinite(values) for feature_id, values in arrays.items()}
    previous_arrays = _previous_feature_arrays(previous_features, feature_ids, len(target))
    comparable = {
        feature_id: _has_two_distinct(arrays[feature_id], finite[feature_id])
        for feature_id in feature_ids
    }
    target_float = target.astype(np.float64)
    group_codes = pd.factorize(groups)[0]
    instrument_codes = pd.factorize(symbols)[0]
    context = _MiningContext(
        arrays=arrays,
        finite=finite,
        comparable=comparable,
        previous_arrays=previous_arrays,
        target_float=target_float,
        instrument_codes=instrument_codes,
        group_codes=group_codes,
        valid_symbols=valid_symbols,
        min_support=min_support,
        min_instruments=min_instruments,
        top_n_context=top_n_context,
        excluded=excluded,
        collector=_MiningCollector(),
    )
    return _PreparedMining(feature_ids=feature_ids, target_float=target_float, context=context)


def _mine_threshold_conditions(
    feature_ids: tuple[str, ...],
    context: _MiningContext,
    resolved_quantiles: tuple[float, ...],
    *,
    allow_price_scale_features: bool,
    abort_check: Callable[[], bool] | None,
) -> None:
    """对每个数值指标按分位阈值挖「大于等于 / 小于等于」单条件。"""

    for feature_id in feature_ids:
        if abort_check is not None and abort_check():
            raise TaskCancelledError("买卖条件研究任务已取消")
        if feature_id in _PRICE_SCALE_FEATURES and not allow_price_scale_features:
            continue
        values = context.arrays[feature_id]
        valid = context.finite[feature_id] & context.valid_symbols
        if int(valid.sum()) < context.min_support:
            continue
        valid_values = values[valid]
        if len(np.unique(valid_values)) < 2:
            continue
        positions = np.flatnonzero(valid)
        valid_target = context.target_float[valid]
        valid_instruments = context.instrument_codes[valid]
        valid_groups = context.group_codes[valid]
        baseline_rate = _grouped_outcome_rate(valid_target, valid_groups)
        if not 0.0 < baseline_rate < 1.0:
            continue
        thresholds = np.unique(np.quantile(valid_values, resolved_quantiles))
        for threshold in thresholds:
            for operator, condition_mask in (
                ("gte", valid_values >= threshold),
                ("lte", valid_values <= threshold),
            ):
                condition = ScreenCondition(
                    left_value=feature_id,
                    operator=operator,
                    right_constant=float(threshold),
                )
                if not context.collector.try_rule(condition, context.excluded):
                    continue
                candidate = _candidate_for_mask(
                    condition,
                    condition_mask,
                    valid_target,
                    valid_instruments,
                    valid_groups,
                    min_support=context.min_support,
                    min_instruments=context.min_instruments,
                    baseline_rate=baseline_rate,
                    top_n_context=context.top_n_context,
                    sample_positions=positions,
                )
                context.collector.record(candidate, valid, context.group_codes)


def _mine_pair_comparisons(
    left_id: str,
    right_id: str,
    valid: np.ndarray,
    valid_left: np.ndarray,
    valid_right: np.ndarray,
    context: _MiningContext,
) -> None:
    """对一对指标挖「大于 / 小于」比较条件。"""

    positions = np.flatnonzero(valid)
    valid_target = context.target_float[valid]
    valid_instruments = context.instrument_codes[valid]
    valid_groups = context.group_codes[valid]
    baseline_rate = _grouped_outcome_rate(valid_target, valid_groups)
    if not 0.0 < baseline_rate < 1.0:
        return
    for operator, condition_mask in (
        ("gt", valid_left > valid_right),
        ("lt", valid_left < valid_right),
    ):
        condition = ScreenCondition(left_value=left_id, operator=operator, right_value=right_id)
        if not context.collector.try_rule(condition, context.excluded):
            continue
        candidate = _candidate_for_mask(
            condition,
            condition_mask,
            valid_target,
            valid_instruments,
            valid_groups,
            min_support=context.min_support,
            min_instruments=context.min_instruments,
            baseline_rate=baseline_rate,
            top_n_context=context.top_n_context,
            sample_positions=positions,
        )
        context.collector.record(candidate, valid, context.group_codes)


def _mine_cross_conditions(
    left_id: str,
    right_id: str,
    valid: np.ndarray,
    valid_left: np.ndarray,
    valid_right: np.ndarray,
    context: _MiningContext,
) -> None:
    """对一对指标挖「上穿 / 下穿」时点条件。"""

    # 同一对指标再看「昨天在下面、今天翻上去」这类时点。穿越要用前一交易日
    # 的值，样本窗口因此比大小比较更小——第一根 K 线永远没有昨天可比。
    previous_left_all = context.previous_arrays[left_id]
    previous_right_all = context.previous_arrays[right_id]
    cross_valid = valid & np.isfinite(previous_left_all) & np.isfinite(previous_right_all)
    if int(cross_valid.sum()) < context.min_support:
        return
    previous_left = previous_left_all[cross_valid]
    previous_right = previous_right_all[cross_valid]
    crossed_left = valid_left[cross_valid]
    crossed_right = valid_right[cross_valid]
    cross_groups = context.group_codes[cross_valid]
    cross_target = context.target_float[cross_valid]
    cross_baseline = _grouped_outcome_rate(cross_target, cross_groups)
    if not 0.0 < cross_baseline < 1.0:
        return
    cross_positions = np.flatnonzero(cross_valid)
    for operator, condition_mask in (
        ("cross_up", (previous_left <= previous_right) & (crossed_left > crossed_right)),
        ("cross_down", (previous_left >= previous_right) & (crossed_left < crossed_right)),
    ):
        condition = ScreenCondition(left_value=left_id, operator=operator, right_value=right_id)
        if not context.collector.try_rule(condition, context.excluded):
            continue
        candidate = _candidate_for_mask(
            condition,
            condition_mask,
            cross_target,
            context.instrument_codes[cross_valid],
            cross_groups,
            min_support=context.min_support,
            min_instruments=context.min_instruments,
            baseline_rate=cross_baseline,
            top_n_context=context.top_n_context,
            sample_positions=cross_positions,
        )
        context.collector.record(candidate, cross_valid, context.group_codes)


def _mine_pair_conditions(
    feature_ids: tuple[str, ...],
    context: _MiningContext,
    abort_check: Callable[[], bool] | None,
) -> None:
    """枚举所有可比较的指标对，分别挖大小比较与穿越条件。"""

    for left_index, left_id in enumerate(feature_ids):
        if abort_check is not None and abort_check():
            raise TaskCancelledError("买卖条件研究任务已取消")
        if not context.comparable[left_id]:
            continue
        left_values = context.arrays[left_id]
        left_finite = context.finite[left_id]
        for right_id in feature_ids[left_index + 1 :]:
            if not context.comparable[right_id]:
                continue
            right_values = context.arrays[right_id]
            valid = left_finite & context.finite[right_id] & context.valid_symbols
            if int(valid.sum()) < context.min_support:
                continue
            valid_left = left_values[valid]
            valid_right = right_values[valid]
            if np.all(valid_left == valid_right):
                continue
            # One side nearly constant next to a wide-ranging side means the rule
            # is really "the wide side vs ~0"; those collapse into duplicates.
            if not _comparable_scale(valid_left, valid_right):
                continue
            _mine_pair_comparisons(left_id, right_id, valid, valid_left, valid_right, context)
            if left_id in context.previous_arrays and right_id in context.previous_arrays:
                _mine_cross_conditions(left_id, right_id, valid, valid_left, valid_right, context)


def _candidate_rank_key(
    item: tuple[MinedCondition, np.ndarray, bytes],
) -> tuple[float, float, int, int, str, str, float]:
    """候选排序键：提升度优先，其次命中率、支持数、覆盖股票数与条件文本。"""

    candidate = item[0]
    return (
        -candidate.lift,
        -candidate.outcome_rate,
        -candidate.support_count,
        -candidate.instrument_count,
        candidate.condition.left_value,
        str(candidate.condition.operator),
        float(candidate.condition.right_constant or 0.0),
    )


def _find_duplicate(
    matched: np.ndarray,
    kept_matches: Sequence[np.ndarray],
    kept_valid: Sequence[np.ndarray],
    kept_bits: Sequence[int],
    *,
    valid_mask: np.ndarray,
    valid_bits: int,
    prefilter: float,
    duplicate_correlation: float,
) -> tuple[int | None, float]:
    """在已保留候选中寻找与当前命中向量同义的那一条。"""

    for index, kept in enumerate(kept_matches):
        overlap = _jaccard(matched, kept, valid=valid_mask, other_valid=kept_valid[index])
        if overlap < prefilter:
            continue
        value = _phi_correlation(
            matched,
            kept,
            valid=valid_mask,
            other_valid=kept_valid[index],
            valid_bits=valid_bits,
            other_valid_bits=kept_bits[index],
        )
        if value is None:
            # Undefined, not zero. Fall back to the plain overlap rule
            # rather than pretending the pair is independent.
            if overlap < _DUPLICATE_AGREEMENT:
                continue
            value = 1.0
        if value >= duplicate_correlation or overlap >= _DUPLICATE_AGREEMENT:
            return index, value
    return None, 0.0


def _select_unique_conditions(
    ranked: Sequence[tuple[MinedCondition, np.ndarray, bytes]],
    baselines: Mapping[bytes, tuple[np.ndarray, np.ndarray]],
    bit_cache: dict[bytes, int],
    *,
    threshold: float | None,
    null_max_lifts: Sequence[float],
    duplicate_correlation: float,
    significance_quantile: float,
    limit: int,
) -> tuple[list[MinedCondition], list[list[DuplicateCondition]]]:
    """按同义合并规则挑选最终候选，并记录每个候选吸收的重复项。"""

    # A Jaccard below this cannot reach ``duplicate_correlation`` no matter how
    # the rest of the table falls out, so those pairs never pay for a count.
    #
    # The bound is ``sqrt(j)``, not ``2j / (1 + j)``: given a Jaccard of ``j``,
    # phi is maximised by pushing the "neither matched" cell to infinity and
    # letting one match set sit entirely inside the other, which lands on
    # ``sqrt(j)``. The symmetric ``2j / (1 + j)`` is only what you get when the
    # two sets are forced to be the same size - using it here is stricter than
    # the truth and silently skips nested pairs, which are the most common shape
    # a stricter threshold of the same indicator takes.
    prefilter = min(duplicate_correlation**2, _DUPLICATE_AGREEMENT)
    selected: list[MinedCondition] = []
    kept_matches: list[np.ndarray] = []
    kept_valid: list[np.ndarray] = []
    kept_bits: list[int] = []
    # Parallel to ``selected``: what each kept condition absorbed. Filled in
    # place because a candidate only learns its duplicates after the whole
    # ranked list has been walked.
    merged: list[list[DuplicateCondition]] = []
    for scored_candidate, matched, baseline_key in ranked:
        valid_mask, _valid_groups = baselines[baseline_key]
        valid_bits = bit_cache.setdefault(baseline_key, _bits(valid_mask))
        duplicate_of, correlation = _find_duplicate(
            matched,
            kept_matches,
            kept_valid,
            kept_bits,
            valid_mask=valid_mask,
            valid_bits=valid_bits,
            prefilter=prefilter,
            duplicate_correlation=duplicate_correlation,
        )
        if duplicate_of is not None:
            merged[duplicate_of].append(
                DuplicateCondition(
                    condition=scored_candidate.condition,
                    correlation=correlation,
                    lift=scored_candidate.lift,
                    support_count=scored_candidate.support_count,
                )
            )
            continue
        selected.append(
            _with_significance(
                scored_candidate,
                threshold,
                null_max_lifts,
                quantile=significance_quantile,
            )
        )
        kept_matches.append(matched)
        kept_valid.append(valid_mask)
        kept_bits.append(valid_bits)
        merged.append([])
        if len(selected) == limit:
            break
    return selected, merged


def _execute_mining(
    prepared: _PreparedMining,
    *,
    resolved_quantiles: tuple[float, ...],
    limit: int,
    permutations: int,
    significance_quantile: float,
    permutation_seed: int | None,
    duplicate_correlation: float,
    allow_price_scale_features: bool,
    abort_check: Callable[[], bool] | None,
) -> tuple[list[MinedCondition], list[list[DuplicateCondition]], int]:
    """执行单条件与组合条件挖掘、置换检验和同义合并。

    ``permutations > 0`` runs a label-shuffling test. Thousands of thresholds
    are scored here, so the best lift among them is inflated even on pure
    noise; the test re-scores the *same* candidate masks against shuffled
    labels and reports how high the best lift gets by chance. Results stay
    deterministic because the shuffle uses a fixed seed by default.

    Conditions whose hit vectors correlate at ``duplicate_correlation`` or above
    are the same finding, so only the best-ranked one is returned and the rest
    are attached to it as ``duplicates`` rather than vanishing. Slots freed this
    way are refilled from further down the ranking, so merging never shrinks the
    result - it changes which conditions occupy it.
    """

    context = prepared.context
    collector = context.collector
    _mine_threshold_conditions(
        prepared.feature_ids,
        context,
        resolved_quantiles,
        allow_price_scale_features=allow_price_scale_features,
        abort_check=abort_check,
    )
    _mine_pair_conditions(prepared.feature_ids, context, abort_check)
    ranked = sorted(collector.candidates, key=_candidate_rank_key)
    null_max_lifts = (
        _permutation_max_lifts(
            collector.null_pool,
            collector.baselines,
            prepared.target_float,
            permutations=permutations,
            seed=permutation_seed,
            abort_check=abort_check,
        )
        if permutations > 0 and collector.null_pool
        else ()
    )
    threshold = (
        float(np.quantile(np.asarray(null_max_lifts, dtype=float), significance_quantile))
        if null_max_lifts
        else None
    )
    selected, merged = _select_unique_conditions(
        ranked,
        collector.baselines,
        collector.bit_cache,
        threshold=threshold,
        null_max_lifts=null_max_lifts,
        duplicate_correlation=duplicate_correlation,
        significance_quantile=significance_quantile,
        limit=limit,
    )
    return selected, merged, len(collector.null_pool)


def mine_binary_conditions(
    features: pd.DataFrame,
    outcomes: Sequence[bool] | pd.Series,
    instruments: Sequence[str] | pd.Series,
    *,
    sample_groups: Sequence[str] | pd.Series | None = None,
    quantiles: Sequence[float] = DEFAULT_QUANTILES,
    min_support: int = 20,
    min_instruments: int = 5,
    limit: int = 50,
    excluded: frozenset[str] = frozenset(),
    top_n_context: TopNContext | None = None,
    permutations: int = 0,
    significance_quantile: float = 0.95,
    permutation_seed: int | None = None,
    duplicate_correlation: float = DEFAULT_DUPLICATE_CORRELATION,
    # 每个决策点**前一个交易日**的特征（行与 features 对齐，取不到就是 NaN）。
    # 给了它，值值对比才会额外生成「上穿/下穿」候选——穿越要靠前后两根比，
    # 而样本本身是横着摆的快照，相邻两行之间没有先后关系。不给就只挖大小比较。
    previous_features: pd.DataFrame | None = None,
    # 横截面研究不能用绝对价格尺度筛全市场阈值；单证券时间序列研究没有
    # 跨标的价格不可比问题，因此可以显式打开这些数值指标的训练段阈值搜索。
    allow_price_scale_features: bool = False,
    # 出参：本次**实际评分过**的条件数（= 送入置换零分布的 mask 池大小）。
    # 用出参而不是改返回值，是因为 18 处既有测试把返回值直接当候选元组用，
    # 改返回类型会连带改一大片与本次无关的东西。
    stats: MutableMapping[str, int] | None = None,
    abort_check: Callable[[], bool] | None = None,
) -> tuple[MinedCondition, ...]:
    """Find readable thresholds whose matching samples are enriched for an outcome.

    Outcomes should indicate profitable trades for buy-filter discovery and
    losing trades for sell-trigger discovery. Candidate thresholds are derived
    only from the samples passed by the caller, allowing chronological
    train/validation/holdout separation.

    ``excluded`` carries ``equivalent_condition_signatures`` of the base rule so
    the miner never proposes a condition the strategy already applies. See
    ``_execute_mining`` for permutation-test and duplicate-merge semantics.
    """

    resolved_quantiles = _validate_mining_arguments(
        min_support,
        min_instruments,
        limit,
        permutations,
        significance_quantile,
        duplicate_correlation,
        quantiles,
    )
    prepared = _prepare_mining_inputs(
        features,
        outcomes,
        instruments,
        sample_groups,
        previous_features=previous_features,
        top_n_context=top_n_context,
        excluded=excluded,
        min_support=min_support,
        min_instruments=min_instruments,
    )
    if prepared is None:
        if stats is not None:
            stats["tested_conditions"] = 0
        return ()
    selected, merged, tested = _execute_mining(
        prepared,
        resolved_quantiles=resolved_quantiles,
        limit=limit,
        permutations=permutations,
        significance_quantile=significance_quantile,
        permutation_seed=permutation_seed,
        duplicate_correlation=duplicate_correlation,
        allow_price_scale_features=allow_price_scale_features,
        abort_check=abort_check,
    )
    return _finalize_mined_conditions(selected, merged, stats, tested)


def _finalize_mined_conditions(
    selected: Sequence[MinedCondition],
    merged: Sequence[Sequence[DuplicateCondition]],
    stats: MutableMapping[str, int] | None,
    tested: int,
) -> tuple[MinedCondition, ...]:
    """写入实际评分条件数并合并重复项到返回候选。"""

    if stats is not None:
        # 计数口径：null_pool 是"结构可用"的 mask 全集（赢家和输家都算），
        # 不是最终返回的 limit 条候选。抬高噪声门槛要的是前者——输家也在
        # 参与"谁最幸运"的竞争，把它们排除会让零分布偏小、门槛偏松。
        stats["tested_conditions"] = tested
    return tuple(
        replace(candidate, duplicates=tuple(items)) for candidate, items in zip(selected, merged)
    )


def _top_n_diagnosis(
    matched_indices: np.ndarray,
    outcomes: np.ndarray,
    context: TopNContext | None,
    sample_positions: np.ndarray | None = None,
) -> tuple[float | None, int, int]:
    """Re-score matched samples the way a slot-limited portfolio would.

    Returns ``(outcome_rate, support_count, filtered_days)``. ``filtered_days``
    counts signal days where ranking actually had to drop something - when it is
    zero the top-N split changed nothing, and the caller must say so instead of
    showing a column that silently duplicates the pool-wide rate.

    ``matched_indices`` live in the candidate's compressed sample space (rows
    where the mined feature is finite). The context is indexed by full-sample
    position, so ``sample_positions`` (``flatnonzero(valid)``) must map them
    back; skipping that step silently reads the wrong rows.
    """

    if context is None or matched_indices.size == 0:
        return None, 0, 0
    positions = matched_indices if sample_positions is None else sample_positions[matched_indices]
    score = context.values[positions]
    usable = np.flatnonzero(np.isfinite(score))
    if usable.size == 0:
        return None, 0, 0
    day = context.day_codes[positions][usable]
    score = score[usable]
    day_outcomes = outcomes[matched_indices][usable]
    # Sort by day, then by rank quality: a running counter then yields each
    # sample's position within its own signal day.
    key = score if context.ascending else -score
    order = np.lexsort((key, day))
    sorted_day = day[order]
    is_new_day = np.concatenate(([True], sorted_day[1:] != sorted_day[:-1]))
    starts = np.flatnonzero(is_new_day)
    group_sizes = np.diff(np.append(starts, sorted_day.size))
    group_index = np.cumsum(is_new_day) - 1
    rank_in_group = np.arange(sorted_day.size) - starts[group_index]
    chosen = order[rank_in_group < context.top_n]
    if chosen.size == 0:
        return None, 0, 0
    return (
        float(np.mean(day_outcomes[chosen])),
        int(chosen.size),
        int(np.sum(group_sizes > context.top_n)),
    )


def _candidate_for_mask(
    condition: ScreenCondition,
    condition_mask: np.ndarray,
    outcomes: np.ndarray,
    instrument_codes: np.ndarray,
    group_codes: np.ndarray,
    *,
    min_support: int,
    min_instruments: int,
    baseline_rate: float,
    top_n_context: TopNContext | None = None,
    sample_positions: np.ndarray | None = None,
) -> tuple[MinedCondition | None, np.ndarray | None]:
    """Score one mask, returning the candidate and the global rows it matched.

    ``sample_positions`` maps the compressed indices back to full-sample
    positions; the returned rows are global so a permutation test can rescore
    the same match set against shuffled labels.

    ``matched_global`` stays populated for every structurally usable mask even
    when ``candidate`` is None because the mask lost on the real labels. That
    distinction is what keeps the permutation null honest: dropping
    losers from the pool would shrink it to the masks that already got lucky,
    and the maximum over a smaller pool is smaller — which quietly loosens the
    threshold into the very false positives the test exists to reject.
    """

    order = np.flatnonzero(condition_mask)
    if order.size == 0:
        # Never true: it cannot produce a single trade.
        return None, None
    if order.size == outcomes.size:
        # Always true: an AND with it cannot change any trade.
        return None, None
    # A group contributes at most one sample: its first matching row.
    # np.unique(..., return_index=True) reports that first occurrence, and
    # sorting restores the ascending order the previous dict loop produced.
    _, first_positions = np.unique(group_codes[order], return_index=True)
    matched_indices = np.sort(order[first_positions])
    # uint32, not intp: every match set is stored per candidate, and with tens
    # of thousands of samples the pointer-sized indices were the single largest
    # allocation in a full-market study. Sample counts never approach 2**32.
    matched_global = np.asarray(
        matched_indices if sample_positions is None else sample_positions[matched_indices],
        dtype=np.uint32,
    )
    support_count = int(matched_indices.size)
    if support_count < min_support:
        return None, None
    outcome_rate = float(np.mean(outcomes[matched_indices]))
    if outcome_rate <= baseline_rate:
        # Lost on the labels only — the mask is still a fair draw under the null.
        return None, matched_global
    instrument_count = int(np.unique(instrument_codes[matched_indices]).size)
    if instrument_count < min_instruments:
        return None, None
    group_count = int(np.unique(group_codes).size)
    top_n_rate, top_n_support, filtered_days = _top_n_diagnosis(
        matched_indices, outcomes, top_n_context, sample_positions
    )
    scored = MinedCondition(
        condition=condition,
        support_count=support_count,
        support_ratio=float(support_count / group_count),
        instrument_count=instrument_count,
        outcome_rate=outcome_rate,
        baseline_rate=baseline_rate,
        lift=float(outcome_rate / baseline_rate),
        top_n_outcome_rate=top_n_rate,
        top_n_support_count=top_n_support,
        top_n_filtered_days=filtered_days,
    )
    return scored, matched_global


def _condition_key(
    condition: ScreenCondition,
) -> tuple[str, str, str | None, float | None]:
    return (
        condition.left_value,
        str(condition.operator),
        condition.right_value,
        condition.right_constant,
    )
