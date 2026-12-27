"""Per-symbol base series, date index and rule mask helpers for discovery snapshots."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from typing import cast

import numpy as np

from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.formulas.types import FormulaResult
from aquest.portfolio_backtest.context import SortedDateIndex
from aquest.screening.engine import evaluate_rule_group
from aquest.screening.models import ScreenCondition
from aquest.screening.rules import RuleGroup

from .snapshot_models import (
    _ArrayFormulaResult,
    _SnapshotBaseSeries,
    _SnapshotSymbol,
)


class _SnapshotSeriesMixin:
    """Build cached base series, date indexes and candidate masks from snapshot arrays."""

    _dates: np.ndarray
    _bars: np.ndarray
    _values: np.ndarray
    _signals: np.ndarray
    _required_buy: np.ndarray
    _required_sell: np.ndarray
    _value_ids: tuple[str, ...]
    _signal_ids: tuple[str, ...]
    _value_indexes: dict[str, int]
    _signal_indexes: dict[str, int]
    _base_series_cache: OrderedDict[str, _SnapshotBaseSeries]
    _date_index_cache: OrderedDict[tuple[str, int, int], Mapping[int, int]]
    _base_context_cache_hits: int
    _max_cached_symbols: int
    _max_cached_date_indexes: int

    def _base_series(self, item: _SnapshotSymbol) -> _SnapshotBaseSeries:
        cached = self._base_series_cache.get(item.symbol)
        if cached is not None:
            self._base_context_cache_hits += 1
            self._base_series_cache.move_to_end(item.symbol)
            return cached
        offset = item.offset
        limit = offset + item.length
        dates = np.asarray(self._dates[offset:limit], dtype=np.int64)
        opens = np.asarray(self._bars[0, offset:limit], dtype=float)
        highs = np.asarray(self._bars[1, offset:limit], dtype=float)
        lows = np.asarray(self._bars[2, offset:limit], dtype=float)
        closes = np.asarray(self._bars[3, offset:limit], dtype=float)
        atrs = np.asarray(self._bars[4, offset:limit], dtype=float)
        # 第 6 行是复权收盘价（_SNAPSHOT_VERSION 2 起才有）。旧快照会被版本号拦下，
        # 这里的形状判断是给半旧的、已落盘但未被清理的文件兜底。
        adjusted_closes: np.ndarray | None = None
        if self._bars.shape[0] > 5:
            adjusted_closes = np.asarray(self._bars[5, offset:limit], dtype=float)
        values = {
            value_id: np.asarray(
                self._values[self._value_indexes[value_id], offset:limit], dtype=float
            )
            for value_id in self._value_ids
        }
        signals = {
            signal_id: np.asarray(
                self._signals[self._signal_indexes[signal_id], offset:limit], dtype=bool
            )
            for signal_id in self._signal_ids
        }
        formula_results: dict[str, _ArrayFormulaResult] = {}
        for formula_id in FORMULA_REGISTRY.all_formula_ids():
            formula_results[formula_id] = _ArrayFormulaResult(
                values={
                    value_id.split(".", 1)[1]: value
                    for value_id, value in values.items()
                    if value_id.startswith(f"{formula_id}.")
                },
                signals={
                    signal_id.split(".", 1)[1]: signal
                    for signal_id, signal in signals.items()
                    if FORMULA_REGISTRY.signal(signal_id).formula_id == formula_id
                },
            )
        base = _SnapshotBaseSeries(
            market=item.market,
            code=item.code,
            instrument_type=item.instrument_type,
            board=item.board,
            dates=dates,
            opens=opens,
            highs=highs,
            lows=lows,
            closes=closes,
            atrs=atrs,
            adjusted_closes=adjusted_closes,
            buy_required=np.asarray(self._required_buy[offset:limit], dtype=bool),
            sell_required=np.asarray(self._required_sell[offset:limit], dtype=bool),
            signals=signals,
            values=values,
            formula_results=formula_results,
            date_to_index=SortedDateIndex(dates),
            data_fingerprint=item.data_fingerprint,
        )
        self._base_series_cache[item.symbol] = base
        self._base_series_cache.move_to_end(item.symbol)
        while len(self._base_series_cache) > self._max_cached_symbols:
            self._base_series_cache.popitem(last=False)
        return base

    def _date_index(
        self,
        base: _SnapshotBaseSeries,
        left: int,
        right: int,
    ) -> Mapping[int, int]:
        key = (base.symbol, left, right)
        cached = self._date_index_cache.get(key)
        if cached is not None:
            self._date_index_cache.move_to_end(key)
            return cached
        mapping: Mapping[int, int] = SortedDateIndex(base.dates[left:right])
        self._date_index_cache[key] = mapping
        self._date_index_cache.move_to_end(key)
        while len(self._date_index_cache) > self._max_cached_date_indexes:
            self._date_index_cache.popitem(last=False)
        return mapping

    def _candidate_mask(
        self,
        rule: RuleGroup,
        required_conditions: tuple[ScreenCondition, ...],
        required_mask: np.ndarray,
        formula_results: Mapping[str, _ArrayFormulaResult],
    ) -> np.ndarray:
        cast_results = cast(Mapping[str, FormulaResult], formula_results)
        if not required_conditions and not rule.required_conditions:
            return evaluate_rule_group(rule, cast_results, FORMULA_REGISTRY)
        if rule.required_conditions:
            if required_conditions and set(rule.required_conditions) != set(required_conditions):
                raise ValueError("候选规则缺少用户设置的必选条件")
            if required_conditions:
                effective_required_mask = required_mask
            else:
                required_rule = RuleGroup(
                    conditions=rule.required_conditions,
                    combine_mode="all",
                )
                effective_required_mask = np.asarray(
                    evaluate_rule_group(required_rule, cast_results, FORMULA_REGISTRY),
                    dtype=bool,
                )
            auto_conditions = tuple(rule.conditions)
        else:
            required_set = set(required_conditions)
            if not required_set.issubset(set(rule.conditions)):
                raise ValueError("候选规则缺少用户设置的必选条件")
            auto_conditions = tuple(
                condition for condition in rule.conditions if condition not in required_set
            )
            effective_required_mask = required_mask
        if not rule.signals and not auto_conditions:
            return np.asarray(effective_required_mask, dtype=bool)
        auto_rule = RuleGroup(
            signals=rule.signals,
            conditions=auto_conditions,
            combine_mode=rule.combine_mode,
            minimum_matches=rule.minimum_matches,
        )
        auto_mask = np.asarray(
            evaluate_rule_group(
                auto_rule,
                cast_results,
                FORMULA_REGISTRY,
            ),
            dtype=bool,
        )
        combined = np.asarray(effective_required_mask, dtype=bool) & auto_mask
        return cast(np.ndarray, combined)

    def _formula_results(
        self,
        formula_ids: set[str],
        signal_ids: tuple[str, ...],
        value_ids: tuple[str, ...],
        offset: int,
        limit: int,
    ) -> dict[str, _ArrayFormulaResult]:
        results: dict[str, _ArrayFormulaResult] = {}
        for formula_id in formula_ids:
            values = {
                value_id.split(".", 1)[1]: np.asarray(
                    self._values[self._value_indexes[value_id], offset:limit], dtype=float
                )
                for value_id in value_ids
                if value_id.startswith(f"{formula_id}.")
            }
            signals = {
                signal_id.split(".", 1)[1]: np.asarray(
                    self._signals[self._signal_indexes[signal_id], offset:limit], dtype=bool
                )
                for signal_id in signal_ids
                if FORMULA_REGISTRY.signal(signal_id).formula_id == formula_id
            }
            results[formula_id] = _ArrayFormulaResult(values=values, signals=signals)
        return results
