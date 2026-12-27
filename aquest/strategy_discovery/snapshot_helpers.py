"""Window, scope and condition helpers for discovery market snapshots."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date
from pathlib import Path
from typing import Any, cast

import numpy as np

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.formulas.types import FormulaResult
from aquest.market_data.adapter import MarketDataAdapter, parse_universe_code
from aquest.market_data.dates import parse_iso_date
from aquest.market_data.models import InstrumentBoard, InstrumentType, StockRef
from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.screening.engine import evaluate_rule_group
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup

from .models import DiscoveryRequest
from .snapshot_models import SNAPSHOT_SYMBOL_BATCH_SIZE, SnapshotWindow


def snapshot_window(request: DiscoveryRequest) -> SnapshotWindow:
    """Return the inclusive window covered by all discovery splits."""

    starts: list[date] = []
    ends: list[date] = []
    base = request.base_config
    for key, target in (("start_date", starts), ("end_date", ends)):
        parsed = parse_iso_date(base.get(key))
        if parsed is not None:
            target.append(parsed)
    for split in request.splits.values():
        parsed_start = parse_iso_date(split.get("start_date"))
        parsed_end = parse_iso_date(split.get("end_date"))
        if parsed_start is not None:
            starts.append(parsed_start)
        if parsed_end is not None:
            ends.append(parsed_end)
    if not starts or not ends:
        raise ValueError("策略实验日期范围无效")
    start = min(starts)
    end = max(ends)
    if start > end:
        raise ValueError("策略实验开始日期不能晚于结束日期")
    return SnapshotWindow(start=start, end=end)


def _iter_ref_batches(
    refs: Iterable[StockRef],
    batch_size: int = SNAPSHOT_SYMBOL_BATCH_SIZE,
) -> Iterator[list[StockRef]]:
    if isinstance(batch_size, bool) or batch_size < 1:
        raise ValueError("策略实验快照批次大小必须大于 0")
    items = list(refs)
    for offset in range(0, len(items), batch_size):
        yield items[offset : offset + batch_size]


def _snapshot_warmup_bars() -> int:
    """Extra bars read before the window so indicators are fully warmed up.

    Uses ``recommended_bars``, not ``minimum_bars``: the latter only guarantees
    ``sufficient_data`` is true, not that a value is actually produced. Reading
    just 34 bars left ``rsrs_zscore`` (268-bar warmup) finite on ~11 of 243
    bars, so mining and the portfolio replay - which computes on full history -
    disagreed on the same indicator.
    """

    return max(1, FORMULA_REGISTRY.max_recommended_bars())


def _condition_to_dict(condition: ScreenCondition) -> dict[str, object]:
    return {
        "left_value": condition.left_value,
        "operator": condition.operator,
        "right_value": condition.right_value,
        "right_constant": condition.right_constant,
    }


def _open_snapshot_memmap(
    path: Path,
    *,
    dtype: type | str | np.dtype[Any] | None,
    shape: tuple[int, ...],
) -> np.memmap:
    typed_open_memmap = cast(Callable[..., np.memmap], np.lib.format.open_memmap)
    return typed_open_memmap(
        path,
        mode="w+",
        dtype=dtype,
        shape=shape,
    )


def _condition_from_dict(value: object) -> ScreenCondition:
    if not isinstance(value, Mapping):
        raise ValueError("策略实验快照中的必选条件格式错误")
    right_value = value.get("right_value")
    right_constant = value.get("right_constant")
    return ScreenCondition(
        left_value=str(value.get("left_value") or ""),
        operator=str(value.get("operator") or "gt"),
        right_value=str(right_value) if right_value is not None else None,
        right_constant=float(right_constant) if right_constant is not None else None,
    )


def _required_rule(conditions: tuple[ScreenCondition, ...]) -> RuleGroup | None:
    return RuleGroup(conditions=conditions, combine_mode="all") if conditions else None


def _evaluate_required_mask(
    rule: RuleGroup | None,
    formula_results: Mapping[str, FormulaResult],
    length: int,
) -> np.ndarray:
    if rule is None:
        return np.ones(length, dtype=bool)
    try:
        mask = np.asarray(evaluate_rule_group(rule, formula_results, FORMULA_REGISTRY), dtype=bool)
    except (KeyError, ValueError):
        return np.zeros(length, dtype=bool)
    return mask if len(mask) == length else np.zeros(length, dtype=bool)


def _value_ids(config: PortfolioBacktestConfig) -> tuple[str, ...]:
    values = [] if config.single_security_mode else [config.ranking_value]
    for rule in (config.buy_rule, config.sell_rule):
        if rule is None:
            continue
        for condition in (*rule.required_conditions, *rule.conditions):
            values.append(condition.left_value)
            if condition.right_value is not None:
                values.append(condition.right_value)
    return tuple(dict.fromkeys(values))


def _request_refs(
    adapter: MarketDataAdapter,
    base: Mapping[str, object],
    *,
    universe: str,
    universe_file: str | None,
    instrument_types: tuple[InstrumentType, ...] | None,
    boards: tuple[InstrumentBoard, ...] | None,
) -> list[StockRef]:
    vipdoc_path = str(base.get("vipdoc_path") or "")
    if universe != "codes":
        return adapter.list_stock_refs(
            vipdoc_path,
            universe,
            universe_file,
            instrument_types=instrument_types,
            boards=boards,
        )

    raw_codes = base.get("codes")
    if not isinstance(raw_codes, (list, tuple)):
        raise ValueError("指定标的范围必须填写代码")
    refs: list[StockRef] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_codes:
        parsed = parse_universe_code(str(raw))
        if parsed is None:
            continue
        market, code = parsed
        key = (market, code)
        if key in seen:
            continue
        seen.add(key)
        ref = adapter.stock_ref(vipdoc_path, market, code)
        if instrument_types and ref.instrument_type not in instrument_types:
            continue
        if boards and ref.board not in boards:
            continue
        refs.append(ref)
    return refs


def _context_config_cache_key(config: PortfolioBacktestConfig) -> str:
    def rule_payload(rule: RuleGroup | None) -> dict[str, object] | None:
        if rule is None:
            return None
        return {
            "signals": list(rule.signals),
            "conditions": [_condition_to_dict(item) for item in rule.conditions],
            "combine_mode": rule.combine_mode,
            "minimum_matches": rule.minimum_matches,
            "required_conditions": [_condition_to_dict(item) for item in rule.required_conditions],
        }

    payload = {
        "start_date": config.start_date.isoformat() if config.start_date else None,
        "end_date": config.end_date.isoformat() if config.end_date else None,
        "atr_period": config.atr_period,
        "value_ids": list(_value_ids(config)),
        "signal_ids": list(_rule_signal_ids(config.buy_rule, config.sell_rule)),
        "buy_rule": rule_payload(config.buy_rule),
        "sell_rule": rule_payload(config.sell_rule),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _rule_signal_ids(*rules: RuleGroup | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(signal_id for rule in rules if rule for signal_id in rule.signals))


def _date_int(value: date) -> int:
    return int(value.strftime("%Y%m%d"))


def _string_tuple(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, (list, tuple)):
        return None
    result = tuple(str(item).strip() for item in value if str(item).strip())
    return result or None
