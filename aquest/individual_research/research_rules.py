"""Pure condition, rule-pair, and candidate helpers for individual research."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date
from itertools import combinations
from typing import cast

import numpy as np
import pandas as pd

from aquest.backtest.trades import count_closed_trades
from aquest.coercion import as_finite_float as _number
from aquest.coercion import as_mapping as _mapping
from aquest.condition_research.mining import MinedCondition
from aquest.condition_research.models import rule_to_dict
from aquest.portfolio_backtest.models import (
    SINGLE_SECURITY_RANKING_VALUE,
    PortfolioBacktestConfig,
    PortfolioBacktestReport,
)
from aquest.screening.engine import values_equal
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup

from .models import IndividualResearchConfig
from .search_policy import SEARCH_POLICY_ID, search_policy_settings

RULE_SHORTLIST_PER_BOARD = 5
MAX_COMBINATION_COMPONENTS = 24
MAX_CANDIDATES_PER_COMPONENT = 3


def _condition_candidate(side: str, index: int, candidate: MinedCondition) -> dict[str, object]:
    condition = candidate.condition
    rule = RuleGroup(conditions=(condition,), combine_mode="all")
    display = _condition_text(condition)
    return {
        "candidate_id": f"{side}-condition-{index}-{_short_hash(display)}",
        "side": side,
        "kind": "condition",
        "display": display,
        "support_count": candidate.support_count,
        "outcome_rate": candidate.outcome_rate,
        "baseline_rate": candidate.baseline_rate,
        "lift": candidate.lift,
        "rule": rule,
    }


def _condition_mask(
    condition: ScreenCondition,
    features: pd.DataFrame,
    previous_features: pd.DataFrame,
) -> np.ndarray:
    """Evaluate one mined condition on the same training rows it was scored on."""

    size = len(features)
    if condition.left_value not in features.columns:
        return np.zeros(size, dtype=bool)
    left = pd.to_numeric(features[condition.left_value], errors="coerce").to_numpy(dtype=float)
    valid = np.isfinite(left)
    if condition.right_value is not None:
        if condition.right_value not in features.columns:
            return np.zeros(size, dtype=bool)
        right = pd.to_numeric(features[condition.right_value], errors="coerce").to_numpy(
            dtype=float
        )
        valid &= np.isfinite(right)
    elif condition.right_constant is not None:
        right = np.full(size, condition.right_constant, dtype=float)
    else:
        return np.zeros(size, dtype=bool)

    if condition.operator in {"cross_up", "cross_down"}:
        if condition.left_value not in previous_features.columns:
            return np.zeros(size, dtype=bool)
        previous_left = pd.to_numeric(
            previous_features[condition.left_value], errors="coerce"
        ).to_numpy(dtype=float)
        if condition.right_value is not None:
            if condition.right_value not in previous_features.columns:
                return np.zeros(size, dtype=bool)
            previous_right = pd.to_numeric(
                previous_features[condition.right_value], errors="coerce"
            ).to_numpy(dtype=float)
        else:
            previous_right = right
        valid &= np.isfinite(previous_left) & np.isfinite(previous_right)
        crossed = (
            (previous_left <= previous_right) & (left > right)
            if condition.operator == "cross_up"
            else (previous_left >= previous_right) & (left < right)
        )
        return np.asarray(crossed & valid, dtype=bool)

    operators = {
        "gt": np.greater,
        "gte": np.greater_equal,
        "lt": np.less,
        "lte": np.less_equal,
    }
    comparison = operators.get(str(condition.operator))
    if comparison is None:
        if str(condition.operator) not in {"eq", "neq"}:
            return np.zeros(size, dtype=bool)
        # 相等判定走筛选侧那一份实现：严格 np.equal 对浮点递推出来的指标基本不成立，
        # 同一个 eq/neq 条件于是"筛选页命中、回放不命中"（neq 反之）。
        equality = values_equal(left, right)
        matched = equality if condition.operator == "eq" else ~equality
        return np.asarray(matched & valid, dtype=bool)
    return np.asarray(comparison(left, right) & valid, dtype=bool)


def _single_component_id(candidate: Mapping[str, object]) -> str | None:
    rule = candidate.get("rule")
    if not isinstance(rule, RuleGroup) or rule.required_conditions:
        return None
    if len(rule.signals) + len(rule.conditions) != 1:
        return None
    if rule.signals:
        return f"signal:{rule.signals[0]}"
    condition = rule.conditions[0]
    if condition.right_value is not None or condition.right_constant is None:
        return None
    return f"value:{condition.left_value}"


def _ranked_combo_components(
    candidates: Sequence[dict[str, object]],
    masks: Sequence[np.ndarray],
    *,
    candidate_limit: int,
) -> list[tuple[dict[str, object], np.ndarray, str]]:
    """按提升度排序并截取参与两两组合的组件列表。"""

    component_limit = min(MAX_COMBINATION_COMPONENTS, max(2, candidate_limit * 2))
    ranked_components = sorted(
        zip(candidates, masks, strict=True),
        key=lambda pair: (
            -(_number(pair[0].get("lift")) or 0.0),
            -_integer(pair[0].get("support_count")),
            str(pair[0].get("display") or ""),
        ),
    )
    components: list[tuple[dict[str, object], np.ndarray, str]] = []
    per_component_count: dict[str, int] = {}
    for candidate, mask in ranked_components:
        component_id = _single_component_id(candidate)
        if component_id is None:
            continue
        if per_component_count.get(component_id, 0) >= MAX_CANDIDATES_PER_COMPONENT:
            continue
        components.append((candidate, np.asarray(mask, dtype=bool), component_id))
        per_component_count[component_id] = per_component_count.get(component_id, 0) + 1
        if len(components) >= component_limit:
            break
    return components


def _combo_matched_rows(
    left_mask: np.ndarray,
    right_mask: np.ndarray,
    combine_mode: str,
    group_codes: np.ndarray,
) -> np.ndarray:
    """返回组合命中行（每个分组只保留首个匹配样本）。"""

    matched_mask = left_mask & right_mask if combine_mode == "all" else left_mask | right_mask
    if not matched_mask.any():
        return np.array([], dtype=np.int64)
    matching_rows = np.flatnonzero(matched_mask)
    _, first_positions = np.unique(group_codes[matching_rows], return_index=True)
    return np.sort(matching_rows[first_positions])


def _combine_condition_candidates(
    side: str,
    candidates: Sequence[dict[str, object]],
    masks: Sequence[np.ndarray],
    outcomes: np.ndarray,
    groups: np.ndarray,
    *,
    candidate_limit: int,
) -> list[dict[str, object]]:
    """Mine bounded two-component AND/OR rules from training-only candidates."""

    if len(candidates) != len(masks) or not candidates:
        return []
    group_codes = pd.factorize(groups, sort=False)[0]
    group_sizes = np.bincount(group_codes)
    nonempty_groups = group_sizes > 0
    if not nonempty_groups.any():
        return []
    group_outcomes = np.bincount(group_codes, weights=outcomes.astype(float))
    baseline_rate = float(np.mean(group_outcomes[nonempty_groups] / group_sizes[nonempty_groups]))
    if not 0.0 < baseline_rate < 1.0:
        return []

    components = _ranked_combo_components(candidates, masks, candidate_limit=candidate_limit)
    combined: list[dict[str, object]] = []
    seen_signatures: set[str] = set()
    for (left, left_mask, left_component), (right, right_mask, right_component) in combinations(
        components, 2
    ):
        if left_component == right_component:
            continue
        left_rule = left.get("rule")
        right_rule = right.get("rule")
        if not isinstance(left_rule, RuleGroup) or not isinstance(right_rule, RuleGroup):
            continue
        for combine_mode in ("all", "any"):
            matched_rows = _combo_matched_rows(left_mask, right_mask, combine_mode, group_codes)
            support_count = int(matched_rows.size)
            if support_count < 5 or support_count >= int(nonempty_groups.sum()):
                continue
            outcome_rate = float(np.mean(outcomes[matched_rows]))
            if outcome_rate <= baseline_rate:
                continue
            rule = RuleGroup(
                signals=tuple(dict.fromkeys((*left_rule.signals, *right_rule.signals))),
                conditions=(*left_rule.conditions, *right_rule.conditions),
                combine_mode=combine_mode,
            )
            signature = _rule_signature(rule)
            if signature in seen_signatures:
                continue
            seen_signatures.add(signature)
            separator = " 且 " if combine_mode == "all" else " 或 "
            display = f"{left.get('display', '')}{separator}{right.get('display', '')}"
            combined.append(
                {
                    "candidate_id": f"{side}-combo-{_short_hash(signature)}",
                    "side": side,
                    "kind": "condition_combo",
                    "display": display,
                    "support_count": support_count,
                    "outcome_rate": outcome_rate,
                    "baseline_rate": baseline_rate,
                    "lift": outcome_rate / baseline_rate,
                    "rule": rule,
                }
            )
    return combined


def _select_condition_candidates(
    candidates: Sequence[dict[str, object]],
    limit: int,
    *,
    trigger_masks: Mapping[str, np.ndarray] | None = None,
) -> list[dict[str, object]]:
    """Keep both atomic and two-component rules in the train-ranked pool."""

    ranked = sorted(
        candidates,
        key=lambda item: (
            -(_number(item.get("lift")) or 0.0),
            -_integer(item.get("support_count")),
            str(item.get("display") or ""),
        ),
    )
    unique: list[dict[str, object]] = []
    seen: set[str] = set()
    for candidate in ranked:
        rule = candidate.get("rule")
        if not isinstance(rule, RuleGroup):
            continue
        signature = _rule_signature(rule)
        if signature in seen:
            continue
        mask = trigger_masks.get(signature) if trigger_masks is not None else None
        if mask is not None and any(
            _similar_triggers(mask, trigger_masks[_rule_signature(cast(RuleGroup, prior["rule"]))])
            for prior in unique
            if trigger_masks is not None
            and _rule_signature(cast(RuleGroup, prior["rule"])) in trigger_masks
        ):
            continue
        seen.add(signature)
        unique.append(candidate)

    atomic_slots = (limit + 1) // 2
    combo_slots = limit // 2
    selected = [
        *[item for item in unique if item.get("kind") != "condition_combo"][:atomic_slots],
        *[item for item in unique if item.get("kind") == "condition_combo"][:combo_slots],
    ]
    selected_signatures = {_rule_signature(cast(RuleGroup, item["rule"])) for item in selected}
    for item in unique:
        if len(selected) >= limit:
            break
        signature = _rule_signature(cast(RuleGroup, item["rule"]))
        if signature in selected_signatures:
            continue
        selected.append(item)
        selected_signatures.add(signature)
        if len(selected) >= limit:
            break
    return sorted(
        selected,
        key=lambda item: (
            -(_number(item.get("lift")) or 0.0),
            -_integer(item.get("support_count")),
            str(item.get("display") or ""),
        ),
    )


def _public_conditions(
    candidates: Mapping[str, Sequence[dict[str, object]]],
) -> dict[str, list[dict[str, object]]]:
    return {
        side: [_public_rule_candidate(candidate) for candidate in items]
        for side, items in candidates.items()
    }


def _condition_text(condition: ScreenCondition) -> str:
    symbols = {
        "gt": ">",
        "gte": "≥",
        "lt": "<",
        "lte": "≤",
        "cross_up": "上穿",
        "cross_down": "下穿",
        "eq": "=",
        "neq": "≠",
    }
    right = condition.right_value if condition.right_value is not None else condition.right_constant
    return f"{condition.left_value} {symbols.get(condition.operator, condition.operator)} {right}"


def _public_rule_candidate(candidate: Mapping[str, object]) -> dict[str, object]:
    rule = candidate.get("rule")
    return {key: value for key, value in candidate.items() if key != "rule"} | {
        "rule": rule_to_dict(rule) if isinstance(rule, RuleGroup) else None
    }


def _individual_risk_candidate(
    candidate: Mapping[str, object],
    rule_pair: Mapping[str, object],
) -> dict[str, object]:
    raw_metrics = candidate.get("metrics")
    metrics = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {}
    metrics["holdout"] = None
    config = candidate.get("config")
    candidate_hash = str(candidate.get("candidate_hash") or "")
    if not candidate_hash and isinstance(config, Mapping):
        candidate_hash = _short_hash(
            json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )
    validation = metrics.get("validation")
    training = metrics.get("train")
    data_fingerprint = candidate.get("data_fingerprint")
    if not isinstance(data_fingerprint, str):
        data_fingerprint = (
            validation.get("data_fingerprint") if isinstance(validation, Mapping) else None
        )
    if not isinstance(data_fingerprint, str):
        data_fingerprint = (
            training.get("data_fingerprint") if isinstance(training, Mapping) else None
        )
    return {
        "candidate_hash": candidate_hash,
        "candidate_id": f"{rule_pair.get('candidate_id')}:{candidate_hash[:12]}",
        "condition_candidate_id": rule_pair.get("candidate_id"),
        "human_readable_rules": candidate.get("human_readable_rules"),
        "condition_rules": {
            "buy": rule_pair.get("buy_rule"),
            "sell": rule_pair.get("sell_rule"),
        },
        "config": dict(config) if isinstance(config, Mapping) else {},
        "train": metrics.get("train"),
        "validation": metrics.get("validation"),
        "metrics": metrics,
        "data_fingerprint": data_fingerprint,
    }


def _rule_signature(rule: RuleGroup) -> str:
    return json.dumps(rule_to_dict(rule), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_rule(value: object) -> RuleGroup | None:
    if not isinstance(value, Mapping):
        return None
    signals = tuple(str(item) for item in value.get("signals", ()) if isinstance(item, str))
    conditions: list[ScreenCondition] = []
    for item in (
        value.get("conditions", ()) if isinstance(value.get("conditions"), (list, tuple)) else ()
    ):
        if not isinstance(item, Mapping):
            continue
        operator = str(item.get("operator") or "")
        left_value = str(item.get("left_value") or "")
        if not left_value or operator not in {
            "gt",
            "gte",
            "lt",
            "lte",
            "eq",
            "neq",
            "cross_up",
            "cross_down",
        }:
            continue
        right_value = item.get("right_value")
        right_constant = item.get("right_constant")
        conditions.append(
            ScreenCondition(
                left_value=left_value,
                operator=operator,
                right_value=str(right_value) if right_value is not None else None,
                right_constant=float(right_constant)
                if isinstance(right_constant, (int, float))
                else None,
            )
        )
    if not signals and not conditions:
        return None
    return RuleGroup(
        signals=signals,
        conditions=tuple(conditions),
        combine_mode="any" if value.get("combine_mode") == "any" else "all",
    )


def _rule_pairs(
    buy_candidates: Sequence[dict[str, object]],
    sell_candidates: Sequence[dict[str, object]],
) -> list[tuple[str, dict[str, object], dict[str, object]]]:
    pairs: list[tuple[str, dict[str, object], dict[str, object]]] = []
    seen: set[str] = set()
    for buy in buy_candidates:
        buy_rule = buy.get("rule")
        if not isinstance(buy_rule, RuleGroup):
            continue
        for sell in sell_candidates:
            sell_rule = sell.get("rule")
            if not isinstance(sell_rule, RuleGroup):
                continue
            signature = f"{_rule_signature(buy_rule)}|{_rule_signature(sell_rule)}"
            if signature in seen:
                continue
            seen.add(signature)
            pairs.append((f"rules-{_short_hash(signature)}", buy, sell))
    return pairs


def _portfolio_config(
    config: IndividualResearchConfig,
    buy_rule: RuleGroup,
    sell_rule: RuleGroup,
    start_date: date,
    end_date: date,
) -> PortfolioBacktestConfig:
    return PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=(f"{config.market}:{config.code}",),
        selected_signals=(),
        combine_mode="all",
        minimum_matches=None,
        ranking_value=SINGLE_SECURITY_RANKING_VALUE,
        max_positions=1,
        instrument_types=("stock",),
        boards=(),
        single_security_mode=True,
        buy_rule=buy_rule,
        sell_rule=sell_rule,
        start_date=start_date,
        end_date=end_date,
        initial_cash=config.initial_cash,
        commission=config.commission,
        min_commission=config.min_commission,
        stamp_tax=config.stamp_tax,
        slippage=config.slippage,
        execution=config.execution,
        position_mode=config.position_mode,
        fixed_size=config.fixed_size,
        atr_period=14,
    )


def _report_metrics(report: PortfolioBacktestReport) -> dict[str, object]:
    performance = dict(report.performance)
    closed_trades = count_closed_trades(report.trades)
    return {
        "total_return": _number(performance.get("total_return")),
        "annual_return": _number(performance.get("annual_return")),
        "sharpe": _number(performance.get("sharpe")),
        "max_drawdown": _number(performance.get("max_drawdown")),
        "win_rate": _number(performance.get("win_rate")),
        "payoff_ratio": _number(performance.get("payoff_ratio")),
        "profit_factor": _number(performance.get("profit_factor")),
        "total_trades": _integer(performance.get("total_trades"), closed_trades),
        "closed_trades": closed_trades,
        # 买入侧成交笔数：判定「这组规则根本买不进去」只能用它。``total_trades`` 是平仓
        # 计数，"买了拿到期末没卖"同样是 0，而那恰恰是退出风控最能改变结果的一类。
        # 取不到值时给 None（不是 0），让上层按「无法判定」放行，绝不因为缺字段就跳过寻优。
        "executed_buy_orders": _number(performance.get("executed_buy_orders")),
        "executed_sell_orders": _number(performance.get("executed_sell_orders")),
        # 平均持仓天数（按买卖配对、股数加权），供全市场标的状态表格展示
        "avg_holding_days": _number(performance.get("avg_holding_days")),
        "data_fingerprint": report.data_fingerprint,
    }


def _rank_candidates(
    candidates: Sequence[dict[str, object]],
    primary: str,
) -> list[dict[str, object]]:
    secondary = "annual_return" if primary == "sharpe" else "sharpe"

    def validation_metrics(item: Mapping[str, object]) -> Mapping[str, object]:
        direct = _mapping(item.get("validation"))
        if direct:
            return direct
        return _mapping(_mapping(item.get("metrics")).get("validation"))

    def sort_key(item: dict[str, object]) -> tuple[bool, float, bool, float, str]:
        metrics = validation_metrics(item)
        primary_value = _number(metrics.get(primary))
        secondary_value = _number(metrics.get(secondary))
        return (
            primary_value is None,
            -(primary_value if primary_value is not None else 0.0),
            secondary_value is None,
            -(secondary_value if secondary_value is not None else 0.0),
            str(item.get("candidate_id") or item.get("candidate_hash") or ""),
        )

    return sorted(candidates, key=sort_key)


def _has_executed_buy(candidate: Mapping[str, object]) -> bool:
    """训练段（也就是风控寻优的 search 段）有没有买入成交。

    取不到值时按「无法判定」放行：宁可多跑一组，也不要因为一个缺字段把真实候选悄悄删掉。
    """

    metrics = _mapping(candidate.get("train"))
    executed = _number(metrics.get("executed_buy_orders"))
    return executed is None or executed > 0


def _select_rule_pairs(
    candidates: Sequence[dict[str, object]],
) -> list[dict[str, object]]:
    sharpe_board = _rank_candidates(candidates, "sharpe")
    return_board = _rank_candidates(candidates, "annual_return")
    return _unique_candidates(
        [
            *sharpe_board[:RULE_SHORTLIST_PER_BOARD],
            *return_board[:RULE_SHORTLIST_PER_BOARD],
        ],
        key="candidate_id",
    )


def _unique_candidates(
    candidates: Sequence[dict[str, object]],
    *,
    key: str,
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in candidates:
        value = str(item.get(key) or "")
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(item)
    return result


def _split_windows(
    dates: np.ndarray,
    slices: Mapping[str, slice],
) -> dict[str, dict[str, date] | None]:
    result: dict[str, dict[str, date] | None] = {}
    for phase in ("train", "validation", "holdout"):
        current = slices[phase]
        start = current.start or 0
        stop = current.stop if current.stop is not None else len(dates)
        if stop <= start:
            result[phase] = None
            continue
        result[phase] = {
            "start": pd.Timestamp(dates[start]).date(),
            "end": pd.Timestamp(dates[stop - 1]).date(),
        }
    return result


def _segmentation_summary(
    segments: Sequence[object], config: IndividualResearchConfig
) -> dict[str, object]:
    completed = [
        segment
        for segment in segments
        if not bool(getattr(segment, "pending", False))
        and int(getattr(segment, "duration", 0)) >= config.min_bars
    ]
    ups = [segment for segment in completed if getattr(segment, "direction", None) == "up"]
    downs = [segment for segment in completed if getattr(segment, "direction", None) == "down"]
    return {
        "reversal_multiple": config.reversal_multiple,
        "atr_window": config.atr_window,
        "min_bars": config.min_bars,
        "up_segments": len(ups),
        "down_segments": len(downs),
        "completed_segments": len(completed),
        "median_up_amplitude": _median([float(getattr(item, "amplitude", 0.0)) for item in ups]),
        "median_down_amplitude": _median(
            [abs(float(getattr(item, "amplitude", 0.0))) for item in downs]
        ),
        "median_duration": _median([float(getattr(item, "duration", 0)) for item in completed]),
    }


def _integer(value: object, fallback: int = 0) -> int:
    number = _number(value)
    return int(number) if number is not None else fallback


def _trade_count(metrics: Mapping[str, object]) -> int:
    closed = metrics.get("closed_trades")
    if isinstance(closed, (int, float)) and not isinstance(closed, bool):
        return max(0, int(closed))
    return max(0, _integer(metrics.get("total_trades")))


def _mapping_sequence(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _median(values: Sequence[float]) -> float | None:
    return float(np.median(values)) if values else None


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _stable_seed(config: IndividualResearchConfig, pair_id: str) -> int:
    text = f"{config.market}:{config.code}:{config.start_date}:{config.end_date}:{pair_id}"
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)


def _fingerprint_many(base: str, others: Sequence[str]) -> str:
    return hashlib.sha256("|".join([base, *sorted(others)]).encode("utf-8")).hexdigest()


def _configuration_fingerprint(config: IndividualResearchConfig) -> str:
    payload = {
        "market": config.market,
        "code": config.code,
        "start_date": config.start_date.isoformat(),
        "end_date": config.end_date.isoformat(),
        "value_ids": list(config.value_ids),
        "signal_ids": list(config.signal_ids),
        "reversal_multiple": config.reversal_multiple,
        "atr_window": config.atr_window,
        "min_bars": config.min_bars,
        "horizon": config.horizon,
        "candidate_limit": config.candidate_limit,
        "search_policy": search_policy_settings()
        if config.search_policy == SEARCH_POLICY_ID
        else {"id": "legacy"},
        "risk_trials": config.risk_trials,
        "split_windows": {
            phase: [start.isoformat(), end.isoformat()]
            for phase, (start, end) in (config.split_windows or {}).items()
        },
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


def _similar_triggers(left: np.ndarray, right: np.ndarray) -> bool:
    if np.array_equal(left, right):
        return True
    if left.size < 2 or np.all(left == left[0]) or np.all(right == right[0]):
        return False
    return bool(abs(float(np.corrcoef(left.astype(float), right.astype(float))[0, 1])) >= 0.9)
