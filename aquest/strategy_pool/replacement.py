"""Candidate comparison and reference ranking for pool re-research."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Mapping
from datetime import date

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.individual_research.metrics import MIN_HOLDOUT_TRADES, MIN_VALIDATION_TRADES
from aquest.market_data.dates import parse_iso_date

from .quality import benchmark_full_return, fresh_quality_inputs, research_end_from_entry

MIN_BOTTOM_RANK_ENTRIES = 20
COMPOSITE_METRICS = ("annual_return", "sharpe", "win_rate", "payoff_ratio")
_MIN_REPLACEMENT_REFERENCE_SIZE = 20
_CANDIDATE_VALIDATION_DOWNGRADE_MARGIN = {"annual_return": 0.05, "sharpe": 0.20}
_CANDIDATE_HOLDOUT_DOWNGRADE_MARGIN = 0.10


def _same_candidate(
    annual: Mapping[str, object] | None,
    sharpe: Mapping[str, object] | None,
) -> bool:
    return bool(
        annual
        and sharpe
        and annual.get("candidate_hash")
        and annual.get("candidate_hash") == sharpe.get("candidate_hash")
    )


def _candidate_validation_metric(
    candidate: Mapping[str, object],
    objective: str,
) -> float | None:
    """取候选在验证段的目标分数（年化目标看 annual_return，夏普目标看 sharpe）。"""

    metrics = _mapping(candidate.get("metrics"))
    validation = _mapping(metrics.get("validation")) or _mapping(candidate.get("validation"))
    return _finite_metric(validation.get(objective))


def _candidate_holdout_return(candidate: Mapping[str, object]) -> float | None:
    """取候选在留出段的总收益，作为“明显变差”的第二道判断。"""

    metrics = _mapping(candidate.get("metrics"))
    holdout = _mapping(metrics.get("holdout")) or _mapping(candidate.get("holdout"))
    return _finite_metric(holdout.get("total_return"))


def _candidate_replay_windows(
    candidate: Mapping[str, object],
) -> dict[str, tuple[date, date]]:
    """候选里可用于重放复核的窗口：验证段与全段（训练起点 → 留出终点）。

    全段窗口由三段拼接得到，而不是直接读 ``full_period`` 指标：新旧候选要在
    同一区间上重放才有可比性，冻结下来的全区间指标属于各自研究时的终点。
    """

    split = _mapping(candidate.get("split_metadata"))
    observed = _mapping(split.get("observed_windows"))

    def bounds(name: str) -> tuple[date, date] | None:
        window = _mapping(observed.get(name)) or _mapping(split.get(name))
        start = parse_iso_date(window.get("start_date") or window.get("start"))
        end = parse_iso_date(window.get("end_date") or window.get("end"))
        if start is None or end is None or start > end:
            return None
        return start, end

    windows: dict[str, tuple[date, date]] = {}
    validation = bounds("validation")
    if validation is not None:
        windows["validation"] = validation
    train = bounds("train")
    holdout = bounds("holdout")
    if train is not None and holdout is not None:
        windows["full"] = (train[0], holdout[1])
    return windows


def _candidate_is_clearly_worse(
    candidate: Mapping[str, object],
    previous: Mapping[str, object],
    objective: str,
) -> bool:
    """新候选是否明显劣于旧候选；任一侧缺指标时不下结论，按不劣处理。"""

    new_validation = _candidate_validation_metric(candidate, objective)
    old_validation = _candidate_validation_metric(previous, objective)
    if (
        new_validation is not None
        and old_validation is not None
        and new_validation < old_validation - _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN[objective]
    ):
        return True
    new_holdout = _candidate_holdout_return(candidate)
    old_holdout = _candidate_holdout_return(previous)
    return (
        new_holdout is not None
        and old_holdout is not None
        and new_holdout < old_holdout - _CANDIDATE_HOLDOUT_DOWNGRADE_MARGIN
    )


def _sample_trade_count(metrics: Mapping[str, object]) -> int | None:
    value = metrics.get("closed_trades", metrics.get("total_trades"))
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return None
    return None


def _candidate_sample_inadequate(candidate: Mapping[str, object]) -> bool:
    """候选样本是否不足（与列表里的「样本不足」徽章同一口径）。

    验证段或留出段任一不够就算不足。优先用研究落库时算好的 quality 徽章；
    老候选没有徽章时回退到两段的成交笔数，两样都缺就不下结论、按样本够处理。
    """

    quality = _mapping(candidate.get("quality"))
    badges = quality.get("badges")
    if isinstance(badges, list):
        if "样本不足" in badges:
            return True
        if "样本较充分" in badges:
            return False
    metrics = _mapping(candidate.get("metrics"))
    validation = _mapping(metrics.get("validation")) or _mapping(candidate.get("validation"))
    holdout = _mapping(metrics.get("holdout")) or _mapping(candidate.get("holdout"))
    validation_trades = _sample_trade_count(validation)
    holdout_trades = _sample_trade_count(holdout)
    if validation_trades is None or holdout_trades is None:
        return False
    return validation_trades < MIN_VALIDATION_TRADES or holdout_trades < MIN_HOLDOUT_TRADES


def _resolve_automatic_candidate(
    automatic: Mapping[str, object],
    objective: str,
) -> Mapping[str, object] | None:
    """取自动候选；``sharpe`` 的 ``candidate_ref`` 指回 ``annual_return`` 时解开引用。"""

    candidate = automatic.get(objective)
    if not isinstance(candidate, Mapping):
        return None
    reference = candidate.get("candidate_ref")
    if isinstance(reference, str):
        candidate = automatic.get(reference)
    return candidate if isinstance(candidate, Mapping) else None


def _replacement_reference(
    entries: Mapping[tuple[str, str], Mapping[str, object]],
) -> dict[tuple[str, tuple[date, date]], tuple[tuple[float, ...], ...]]:
    """Freeze one reference distribution per objective and exact validation window."""
    samples: dict[tuple[str, tuple[date, date]], list[tuple[float, ...]]] = {}
    for entry in entries.values():
        automatic = _mapping(entry.get("automatic_candidates"))
        for objective in ("annual_return", "sharpe"):
            candidate = _resolve_automatic_candidate(automatic, objective) or {}
            if candidate.get("candidate_ref") or candidate.get("replayable") is False:
                continue
            window = _candidate_replay_windows(candidate).get("validation")
            metrics = _mapping(_mapping(candidate.get("metrics")).get("validation")) or _mapping(
                candidate.get("validation")
            )
            values = [_finite_metric(metrics.get(metric)) for metric in COMPOSITE_METRICS]
            if window is not None and all(value is not None for value in values):
                samples.setdefault((objective, window), []).append(
                    tuple(value for value in values if value is not None)
                )
    return {
        key: tuple(tuple(sorted(column)) for column in zip(*rows, strict=True))
        for key, rows in samples.items()
        if len(rows) >= _MIN_REPLACEMENT_REFERENCE_SIZE
    }


def _replacement_composite_score(
    metrics: Mapping[str, object], reference: tuple[tuple[float, ...], ...]
) -> float | None:
    percentiles = []
    for metric, column in zip(COMPOSITE_METRICS, reference, strict=True):
        value = _finite_metric(metrics.get(metric))
        if value is None:
            return None
        percentiles.append(bisect_left(column, value) / len(column))
    return sum(percentiles) / len(percentiles)


def _bottom_ranked_symbols(
    entries: Mapping[tuple[str, str], Mapping[str, object]],
    summaries: Mapping[tuple[str, str, str], Mapping[str, object]] | None,
    percent: int,
) -> set[tuple[str, str]]:
    """每个目标内按四项名次平均排序，取后 ``percent``% 的并集。

    指标优先用跟踪摘要里每天刷新的「截至最新收盘」全区间口径（与弱策略判定和页面
    列同源）；没有摘要、或摘要没覆盖到研究日时回退研究时冻结的候选指标。这样
    「横向垫底」看到的是当前表现，而不是研究那一刻的快照。
    名次口径与信号面板的综合排序一致：每项取「严格小于它的条目数 ÷ (n-1)」，
    同值并列；四项缺一不参与排名。只看自动候选（手工覆盖是用户的决定，重研
    不会替换它），两个目标各排各的，命中任一即算靠后。
    """

    bottom: set[tuple[str, str]] = set()
    for objective in ("annual_return", "sharpe"):
        samples: dict[tuple[str, str], tuple[float, ...]] = {}
        for key, entry in entries.items():
            candidate = _mapping(_mapping(entry.get("automatic_candidates")).get(objective))
            if candidate.get("replayable") is False or candidate.get("candidate_ref"):
                continue
            quality_metrics, _benchmark = fresh_quality_inputs(
                (summaries or {}).get((key[0], key[1], objective), {}),
                candidate,
                fallback_benchmark=benchmark_full_return(_mapping(entry.get("benchmark"))),
                research_end=research_end_from_entry(entry),
            )
            full = _mapping(_mapping(quality_metrics).get("full_period"))
            metrics: list[float] = []
            for metric in COMPOSITE_METRICS:
                value = _finite_metric(full.get(metric))
                if value is None:
                    break
                metrics.append(value)
            else:
                samples[key] = tuple(metrics)
        if len(samples) < MIN_BOTTOM_RANK_ENTRIES:
            continue
        size = len(samples)
        scores = {key: 0.0 for key in samples}
        for index in range(len(COMPOSITE_METRICS)):
            ordered = sorted(sample[index] for sample in samples.values())
            for key, sample in samples.items():
                scores[key] += bisect_left(ordered, sample[index]) / (size - 1)
        ranked = sorted(scores.items(), key=lambda item: (item[1], item[0]))
        cutoff = max(1, math.ceil(size * percent / 100))
        bottom.update(key for key, _ in ranked[:cutoff])
    return bottom


def _preserve_existing_candidate(
    candidate: Mapping[str, object] | None,
    previous: Mapping[str, object] | None,
    objective: str,
    is_worse: Callable[[Mapping[str, object], Mapping[str, object], str], bool],
) -> Mapping[str, object] | None:
    """重研结果不降级：新结果为空或明显变差时保留旧候选。"""

    if previous is None or previous.get("replayable") is False:
        return candidate
    if candidate is None or candidate.get("replayable") is False:
        return previous
    if previous.get("candidate_id") == candidate.get("candidate_id"):
        return candidate
    if _candidate_sample_inadequate(candidate) and not _candidate_sample_inadequate(previous):
        # 样本不足的策略信号不进买卖面板，换过去等于把仍在工作、样本充分的老策略
        # 静默停发；新策略本身仍会按定期重研继续跑，等样本够了再替换。
        return previous
    return previous if is_worse(candidate, previous, objective) else candidate


def _research_change(
    record: Mapping[str, object],
    previous: Mapping[str, object] | None,
    comparisons: Mapping[str, Mapping[str, float]],
) -> dict[str, object]:
    """只记录最终待写入的候选，复用和补指标不进入这条路径。"""

    automatic = _mapping(_mapping(previous).get("automatic_candidates"))
    next_automatic = {
        "annual_return": record.get("annual_candidate"),
        "sharpe": record.get("sharpe_candidate"),
    }
    before = {
        objective: _resolve_automatic_candidate(automatic, objective)
        for objective in next_automatic
    }
    after = {
        objective: _resolve_automatic_candidate(next_automatic, objective)
        for objective in next_automatic
    }
    changes = {}
    retained = False
    for objective, new in after.items():
        old = before[objective]
        if old is None or new is None:
            continue
        if old.get("candidate_id") == new.get("candidate_id"):
            retained = True
        elif objective in comparisons:
            changes[objective] = dict(comparisons[objective])
    return {
        "market": record["market"],
        "code": record["code"],
        "name": record.get("name"),
        "new": not any(before.values()) and any(after.values()),
        "retained": retained,
        "comparisons": changes,
    }


def _keep_better_automatic_candidates(
    record: Mapping[str, object],
    previous_entry: Mapping[str, object] | None,
    *,
    is_worse: Callable[
        [Mapping[str, object], Mapping[str, object], str], bool
    ] = _candidate_is_clearly_worse,
) -> dict[str, object]:
    """把重研结果与旧候选逐目标比较，避免刷新后丢掉仍可用的策略。

    只在同一研究口径下重研（弱策略/上线后衰减触发）时使用；配置变化后的重研
    属于用户主动改口径，不保留旧候选。旧候选被保留时，新记录里的基准和指纹
    仍用本次研究的值，后续跟踪会继续检验被保留的策略。
    """

    merged = dict(record)
    if not isinstance(previous_entry, Mapping):
        return merged
    automatic = _mapping(previous_entry.get("automatic_candidates"))
    previous_annual = _resolve_automatic_candidate(automatic, "annual_return")
    previous_sharpe = _resolve_automatic_candidate(automatic, "sharpe")
    current_annual_value = record.get("annual_candidate")
    current_annual = current_annual_value if isinstance(current_annual_value, Mapping) else None
    current_sharpe_value = record.get("sharpe_candidate")
    current_sharpe = current_sharpe_value if isinstance(current_sharpe_value, Mapping) else None
    if current_sharpe is not None and isinstance(current_sharpe.get("candidate_ref"), str):
        current_sharpe = current_annual
    annual = _preserve_existing_candidate(
        current_annual, previous_annual, "annual_return", is_worse
    )
    sharpe = _preserve_existing_candidate(current_sharpe, previous_sharpe, "sharpe", is_worse)
    merged["annual_candidate"] = dict(annual) if annual is not None else None
    merged["sharpe_candidate"] = dict(sharpe) if sharpe is not None else None
    return merged
