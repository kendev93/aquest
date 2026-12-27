"""Pure statistics and duplicate-detection helpers for condition mining."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace

import numpy as np

from aquest.screening.jobs import TaskCancelledError
from aquest.screening.models import ScreenCondition

from .mining_models import MinedCondition

# Fixed shuffle seed: a permutation test must not make a study less
# reproducible than the search it audits, and a fixed seed keeps the same
# inputs producing the same threshold run after run.
_PERMUTATION_SEED = 20240918
# Comparing two series whose spreads differ by orders of magnitude degenerates
# into "the varying series vs roughly zero". That is how five different feature
# pairs collapsed into the same `indicator_three.var1 < 0` condition, so pairs
# beyond this ratio are rejected. Scale-compatible pairs (ma5 vs ma20,
# rsi14 vs ma20) stay well inside the limit.
_MAX_SCALE_RATIO = 100.0
# Two conditions whose matching samples agree this closely are the same finding
# for the study; only the best-ranked one is reported. This is the fallback rule:
# it fires even when the correlation cannot be computed.
_DUPLICATE_AGREEMENT = 0.995


def condition_signature(condition: ScreenCondition) -> str:
    """Stable textual key for one condition, including its constant operand."""

    right = (
        condition.right_value
        if condition.right_value is not None
        else f"={condition.right_constant}"
    )
    return f"{condition.left_value}|{condition.operator}|{right}"


def equivalent_condition_signatures(condition: ScreenCondition) -> frozenset[str]:
    """Every signature that means the same thing as one condition.

    ``a > b`` equals ``b < a`` and ``a 上穿 b`` equals ``b 下穿 a``. Mining must
    not re-propose a rule the base strategy already applies, because ANDing a
    condition with itself cannot change a single trade.
    """

    signature = condition_signature(condition)
    right = condition.right_value
    if right is None:
        return frozenset({signature})
    mirrored = {
        "gt": "lt",
        "lt": "gt",
        "gte": "lte",
        "lte": "gte",
        "cross_up": "cross_down",
        "cross_down": "cross_up",
    }.get(str(condition.operator))
    if mirrored is None:
        return frozenset({signature})
    return frozenset(
        {
            signature,
            condition_signature(
                ScreenCondition(
                    left_value=right, operator=mirrored, right_value=condition.left_value
                )
            ),
        }
    )


def _spread(values: np.ndarray) -> float:
    """Interquartile range; 0 means the comparison treats the series as constant."""

    low, high = np.percentile(values, [25, 75])
    spread = float(high) - float(low)
    return spread if np.isfinite(spread) and spread > 0.0 else 0.0


def _comparable_scale(left: np.ndarray, right: np.ndarray) -> bool:
    """Reject pairwise comparisons dominated by one operand's magnitude."""

    left_spread = _spread(left)
    right_spread = _spread(right)
    if left_spread == 0.0 or right_spread == 0.0:
        return False
    return max(left_spread, right_spread) / min(left_spread, right_spread) <= _MAX_SCALE_RATIO


def _jaccard(
    left: np.ndarray,
    right: np.ndarray,
    *,
    valid: np.ndarray,
    other_valid: np.ndarray,
) -> float:
    """Overlap of two match sets, measured as ``intersection / union``.

    Both arguments are sorted arrays of sample positions. This is the cheap
    pre-filter in front of ``_phi_correlation``: a Jaccard of ``j`` caps the phi
    coefficient at ``sqrt(j)``, so a pair below ``t ** 2`` can never reach a
    threshold of ``t`` and is skipped before any of the expensive counting
    happens.

    **The ratio must be taken on the samples both conditions can evaluate**, not
    on the whole sample space. Two conditions rarely share a valid space - a
    250-day moving average simply has no value in its first 250 rows - and rows
    one of them cannot evaluate are not in the phi table at all. Counting them in
    the union dilutes ``j`` below its true value and the bound stops holding: a
    pair that is perfectly nested on the shared rows can look barely overlapping
    overall and get skipped, which is exactly a duplicate that should have been
    merged.
    """

    both = int(np.intersect1d(left, right).size)
    if both == 0:
        return 0.0
    only_left = int(other_valid[left].sum()) - both
    only_right = int(valid[right].sum()) - both
    union = both + only_left + only_right
    if union <= 0:
        return 0.0
    return both / union


def _bits(mask: np.ndarray) -> int:
    """Pack a sample-space mask into one integer for O(n/64) intersections.

    Counting the intersection of two evaluable-sample sets is the only step in
    the duplicate check that touches the whole sample space, and it runs once
    per candidate pair. Packing turns that into a single machine-word-wise AND
    plus a popcount instead of a full-length boolean pass.
    """

    return int.from_bytes(np.packbits(mask).tobytes(), "big")


def _phi_correlation(
    matched: np.ndarray,
    other_matched: np.ndarray,
    *,
    valid: np.ndarray,
    other_valid: np.ndarray,
    valid_bits: int,
    other_valid_bits: int,
) -> float | None:
    """Correlation of two conditions' hit vectors (the phi coefficient).

    Two conditions are scored on different sample spaces - every indicator has
    its own gaps - so the comparison is restricted to the samples both can
    evaluate. Everything else would silently credit one condition with hits it
    never had a chance to make.

    Returns None when the coefficient is undefined (an empty overlap, or a
    degenerate table where the two masks together cover every evaluable sample).
    The caller decides what to do; nothing here guesses a value.
    """

    total = (valid_bits & other_valid_bits).bit_count()
    if total == 0:
        return None
    both = int(np.intersect1d(matched, other_matched).size)
    # A match set is always inside its own valid space, so what remains is how
    # much of it survives into the *other* condition's space.
    only_left = int(other_valid[matched].sum()) - both
    only_right = int(valid[other_matched].sum()) - both
    neither = total - both - only_left - only_right
    if min(only_left, only_right, neither) < 0:
        return None
    numerator = both * neither - only_left * only_right
    denominator = math.sqrt(
        float(both + only_left)
        * float(only_right + neither)
        * float(both + only_right)
        * float(only_left + neither)
    )
    if denominator <= 0.0:
        return None
    return float(numerator / denominator)


def _grouped_outcome_rate(outcomes: np.ndarray, group_codes: np.ndarray) -> float:
    """Equal-weight mean of per-group outcome rates.

    Encoded with ``bincount`` so no Python loop runs per candidate. Group codes
    come from ``pd.factorize``, i.e. first-appearance order, so the summation
    order matches the previous dict-based implementation.
    """

    if group_codes.size == 0:
        return float("nan")
    size = int(group_codes.max()) + 1
    counts = np.bincount(group_codes, minlength=size)
    wins = np.bincount(group_codes, weights=outcomes, minlength=size)
    present = counts > 0
    return float(np.mean(wins[present] / counts[present]))


def _has_two_distinct(values: np.ndarray, finite_mask: np.ndarray) -> bool:
    finite_values = values[finite_mask]
    return finite_values.size >= 2 and np.unique(finite_values).size >= 2


def _permutation_max_lifts(
    pool: Sequence[tuple[np.ndarray, bytes]],
    baselines: Mapping[bytes, tuple[np.ndarray, np.ndarray]],
    target: np.ndarray,
    *,
    permutations: int,
    seed: int | None,
    abort_check: Callable[[], bool] | None = None,
) -> list[float]:
    """Best lift each shuffled label set produces across the mask pool.

    Only the labels move: the masks, the trade-group reduction and the
    support/instrument floors are all label-independent, so they are reused.
    That makes a shuffle roughly an order of magnitude cheaper than re-running
    the whole search.

    The pool must be every structurally usable mask, **not** the shortlist that
    beat the baseline on the real labels. Selecting the pool on the labels
    shrinks it, and the maximum over a smaller pool is smaller, so the
    resulting threshold lets through exactly the lucky-but-empty conditions the
    test is meant to reject.

    Each run reports the *maximum* lift, matching the selection pressure the
    real search applies - this is the max-T null distribution, not the null
    distribution of a single fixed rule.

    **Why this shuffles cells, not trading days.** 波段研究和因子检验按交易日块
    搬动标签，这里不这么做，是有原因的，不是漏改：

    1. 这里的样本已经被 trade group（股票 + 信号日）归约成一笔交易一个单位，
       同一天的样本数每天都不相等。按日期块搬动要求「源日期的样本集合」和
       「目标日期的样本集合」一一对应，长度不等时只能循环填充或有放回抽样，
       那引入的近似误差和要修的偏差是同一个量级。
    2. 实测过代价。用真实 A 股日线（主板 200 只、2021-2025、持有 5 日，见
       ``scripts/perm_caliber_regression.py``）：日度胜率的相邻日自相关高达
       0.78，名义样本 24 万实际只有 1212 个独立交易日 —— 结构上确实该按块搬。
       但两种口径的 95% 噪声门槛只差 **1.5%**（逐单元格 1.044 / 按日期块
       1.059），而且是**按日期块更严**。条件池从 70 放大到 266 个，差异稳定在
       1.5%，不随多重检验规模放大。

    合成数据上曾经得到过相反的结论（逐单元格更保守 2.5%），原因是合成数据的
    日间相关是拍出来的。**判断置换粒度时不要用合成数据下结论。**

    结论：影响 1.5% 且方向偏保守，为了它换成无法干净实现的近似置换不划算。
    这里保持逐单元格，代价是门槛比理论上严一点点的口径略松 1.5%。
    """

    rng = np.random.default_rng(_PERMUTATION_SEED if seed is None else seed)
    results: list[float] = []
    for _ in range(permutations):
        if abort_check is not None and abort_check():
            raise TaskCancelledError("买卖条件研究任务已取消")
        shuffled = rng.permutation(target)
        baseline_rates = {
            key: _grouped_outcome_rate(shuffled[valid], groups)
            for key, (valid, groups) in baselines.items()
        }
        best = 0.0
        for matched, baseline_key in pool:
            if abort_check is not None and abort_check():
                raise TaskCancelledError("买卖条件研究任务已取消")
            baseline = baseline_rates[baseline_key]
            if not baseline > 0.0:
                continue
            rate = np.count_nonzero(shuffled[matched]) / matched.size
            if rate <= baseline:
                continue
            lift = rate / baseline
            if lift > best:
                best = lift
        # No candidate survived the shuffle: nothing beat chance, so the
        # run contributes the neutral lift instead of a misleading 0.
        results.append(best if best > 0.0 else 1.0)
    return results


def _with_significance(
    candidate: MinedCondition,
    threshold: float | None,
    null_max_lifts: Sequence[float],
    *,
    quantile: float,
) -> MinedCondition:
    if threshold is None or not null_max_lifts:
        return candidate
    reached = sum(1 for value in null_max_lifts if value >= candidate.lift)
    pvalue = (1 + reached) / (1 + len(null_max_lifts))
    return replace(
        candidate,
        lift_threshold=threshold,
        permutation_pvalue=pvalue,
        # One verdict, one number. Deriving "significant" from ``lift > threshold``
        # while showing a p-value computed as ``(1 + reached) / (1 + n)`` made the
        # badge and the tooltip disagree: with 20 permutations the 0.95 quantile
        # sits near the second-largest null lift, so finishing runner-up to noise
        # counted as significant (2/21) even though p was 0.095.
        significant=pvalue <= (1.0 - quantile),
    )
