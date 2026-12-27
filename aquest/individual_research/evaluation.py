"""Preparation, condition mining, rule-pair evaluation, and candidate backtests."""

from __future__ import annotations

from collections.abc import Generator, Iterator, Mapping, Sequence
from datetime import date
from typing import cast

import numpy as np
import pandas as pd

from aquest.backtest.models import BacktestConfig
from aquest.backtest.service import PreparedBacktest
from aquest.backtest.trades import count_closed_trades
from aquest.coercion import as_finite_float as _number
from aquest.condition_research.mining import mine_binary_conditions
from aquest.condition_research.models import rule_to_dict
from aquest.market_data.models import MarketCode, StockRef
from aquest.portfolio_backtest.models import (
    PortfolioBacktestReport,
)
from aquest.screening.rules import RuleGroup
from aquest.strategy_discovery.models import DiscoveryRequest
from aquest.swing_research.labels import bar_labels
from aquest.swing_research.segments import SwingSegment, split_swings
from aquest.web.schemas import PortfolioBacktestRequest

from .models import IndividualResearchConfig
from .research_rules import (
    _combine_condition_candidates,
    _condition_candidate,
    _condition_mask,
    _integer,
    _portfolio_config,
    _report_metrics,
    _rule_signature,
    _select_condition_candidates,
)
from .search_policy import SEARCH_POLICY_ID
from .service_base import AbortCheck, _IndividualResearchBase


class _ResearchEvaluationMixin(_IndividualResearchBase):
    """Evaluation stages used by the individual-research service."""

    def _prepare(self, config: IndividualResearchConfig, ref: StockRef) -> PreparedBacktest:
        signals_rule = (
            RuleGroup(signals=config.signal_ids, combine_mode="any") if config.signal_ids else None
        )
        backtest_config = BacktestConfig(
            market=config.market,
            code=config.code,
            vipdoc_path="",
            buy_rule=signals_rule,
            always_in_market=True,
            close_at_end=True,
            start_date=config.start_date,
            end_date=config.end_date,
            initial_cash=config.initial_cash,
            commission=config.commission,
            min_commission=config.min_commission,
            stamp_tax=config.stamp_tax,
            slippage=config.slippage,
            execution=config.execution,
            position_mode=config.position_mode,
            fixed_size=config.fixed_size,
            instrument_type="stock",
            board=ref.board,
        )
        return self._backtest_service.prepare_for_ref(
            backtest_config,
            ref,
            feature_ids=config.value_ids,
        )

    def _research_window(
        self,
        prepared: PreparedBacktest,
        config: IndividualResearchConfig,
    ) -> tuple[
        np.ndarray,
        pd.DataFrame,
        dict[str, np.ndarray],
        dict[str, np.ndarray],
        list[SwingSegment],
    ]:
        frame = prepared.frame
        frame_dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
        start_rows = np.flatnonzero((frame_dates >= config.start_date).to_numpy())
        end_rows = np.flatnonzero((frame_dates <= config.end_date).to_numpy())
        if not start_rows.size or not end_rows.size:
            raise ValueError("所选股票在研究区间内没有日线数据")
        window_start = int(start_rows[0])
        window_end = int(end_rows[-1]) + 1
        if window_start >= window_end:
            raise ValueError("所选股票在研究区间内没有连续可用日线")
        warm_start = max(0, window_start - config.atr_window * 3 - 10)
        calculation_frame = frame.iloc[warm_start:window_end].reset_index(drop=True)
        segments = split_swings(
            calculation_frame,
            reversal_multiple=config.reversal_multiple,
            atr_window=config.atr_window,
            include_pending=False,
        )
        labels_all = bar_labels(
            calculation_frame,
            segments,
            min_bars=config.min_bars,
            horizon=config.horizon,
        )
        offset = window_start - warm_start
        length = window_end - window_start
        labels = {
            label: np.asarray(values[offset : offset + length], dtype=float)
            for label, values in labels_all.items()
        }
        features = prepared.feature_values.iloc[window_start:window_end].reset_index(drop=True)
        features = features[
            ["date", *[value for value in config.value_ids if value in features.columns]]
        ]
        if len(features) != length:
            raise ValueError("指标数据与行情日期无法对齐，请重试")
        signal_values: dict[str, np.ndarray] = {}
        for signal_id in config.signal_ids:
            formula_id, _, signal_name = signal_id.partition(".")
            formula_result = prepared.formula_results.get(formula_id)
            values = formula_result.signals.get(signal_name) if formula_result is not None else None
            if values is None:
                continue
            signal_values[signal_id] = np.asarray(values, dtype=bool)[window_start:window_end]
        dates = pd.to_datetime(features["date"], errors="coerce").to_numpy()
        # 波段是在带预热段的计算帧上切的，研究区间只从 window_start 起算（labels 已
        # 按 offset 裁过）。不裁 segments 的话，预热期（约两个月）的完整波段会被计入
        # up/down_segments 与中位数振幅 ⇒ 页面「分析 N 个交易日」和统计的样本不是同一
        # 段，改一个纯指标参数（atr_window）也会连带改变分段结论。
        in_window = [
            segment
            for segment in segments
            if segment.start_index >= offset and segment.end_index < offset + length
        ]
        return dates, features.drop(columns=["date"]), labels, signal_values, in_window

    def _mine_conditions(
        self,
        config: IndividualResearchConfig,
        features: pd.DataFrame,
        labels: Mapping[str, np.ndarray],
        signals: Mapping[str, np.ndarray],
        train_slice: slice,
    ) -> dict[str, list[dict[str, object]]]:
        result: dict[str, list[dict[str, object]]] = {"buy": [], "sell": []}
        for side, label_id in (("buy", "up_onset_ahead"), ("sell", "down_onset_ahead")):
            outcomes = labels[label_id][train_slice]
            side_features = features.iloc[train_slice].reset_index(drop=True)
            valid = np.isfinite(outcomes)
            if int(valid.sum()) < 5:
                continue
            x = side_features.loc[valid].reset_index(drop=True)
            y = outcomes[valid] > 0.5
            row_indices = np.flatnonzero(valid)
            groups = (row_indices // max(1, config.horizon)).astype(str)
            previous = side_features.shift(1).iloc[valid].reset_index(drop=True)
            candidates, candidate_masks = self._mine_side_candidates(
                config,
                side,
                x,
                y,
                groups,
                previous,
                signals,
                train_slice,
                valid,
            )
            candidates.extend(
                _combine_condition_candidates(
                    side,
                    candidates,
                    candidate_masks,
                    y,
                    groups,
                    candidate_limit=config.candidate_limit,
                )
            )
            trigger_masks = self._side_trigger_masks(
                signals, train_slice, valid, x, previous, candidates
            )
            result[side] = _select_condition_candidates(
                candidates,
                config.candidate_limit,
                trigger_masks=trigger_masks if config.search_policy == SEARCH_POLICY_ID else None,
            )
        return result

    def _mine_side_candidates(
        self,
        config: IndividualResearchConfig,
        side: str,
        x: pd.DataFrame,
        y: np.ndarray,
        groups: np.ndarray,
        previous: pd.DataFrame,
        signals: Mapping[str, np.ndarray],
        train_slice: slice,
        valid: np.ndarray,
    ) -> tuple[list[dict[str, object]], list[np.ndarray]]:
        """挖掘单侧的条件候选与信号候选，返回候选列表和掩码列表。"""

        mined = mine_binary_conditions(
            x,
            y,
            [config.symbol] * len(y),
            sample_groups=groups,
            min_support=5,
            min_instruments=1,
            limit=config.candidate_limit * 4,
            permutations=0,
            duplicate_correlation=0.9,
            previous_features=previous,
            allow_price_scale_features=True,
        )
        candidates: list[dict[str, object]] = [
            _condition_candidate(side, index, item) for index, item in enumerate(mined, start=1)
        ]
        candidate_masks = [_condition_mask(item.condition, x, previous) for item in mined]
        baseline_rate = float(np.mean(y)) if len(y) else 0.0
        for signal_id, signal_values in signals.items():
            signal_train = np.asarray(signal_values[train_slice], dtype=bool)[valid]
            support = int(signal_train.sum())
            if support < 5 or support == len(y) or baseline_rate <= 0 or baseline_rate >= 1:
                continue
            outcome_rate = float(np.mean(y[signal_train]))
            if outcome_rate <= baseline_rate:
                continue
            rule = RuleGroup(signals=(signal_id,), combine_mode="all")
            candidates.append(
                {
                    "candidate_id": f"{side}-signal-{signal_id}",
                    "side": side,
                    "kind": "signal",
                    "display": signal_id,
                    "support_count": support,
                    "outcome_rate": outcome_rate,
                    "baseline_rate": baseline_rate,
                    "lift": outcome_rate / baseline_rate,
                    "rule": rule,
                }
            )
            candidate_masks.append(signal_train)
        return candidates, candidate_masks

    def _side_trigger_masks(
        self,
        signals: Mapping[str, np.ndarray],
        train_slice: slice,
        valid: np.ndarray,
        x: pd.DataFrame,
        previous: pd.DataFrame,
        candidates: Sequence[dict[str, object]],
    ) -> dict[str, np.ndarray]:
        """按规则签名汇总每个候选在训练段上的触发掩码。"""

        trigger_masks: dict[str, np.ndarray] = {}
        for candidate in candidates:
            rule = cast(RuleGroup, candidate["rule"])
            parts = [
                np.asarray(signals[signal][train_slice], dtype=bool)[valid]
                for signal in rule.signals
            ]
            parts.extend(_condition_mask(condition, x, previous) for condition in rule.conditions)
            if parts:
                trigger_masks[_rule_signature(rule)] = (
                    np.logical_and.reduce(parts)
                    if rule.combine_mode == "all"
                    else np.logical_or.reduce(parts)
                )
        return trigger_masks

    def _rule_pair_metrics(
        self,
        config: IndividualResearchConfig,
        ref: StockRef,
        pairs: Sequence[tuple[str, dict[str, object], dict[str, object]]],
        train: Mapping[str, date],
        validation: Mapping[str, date],
        abort_check: AbortCheck | None,
    ) -> Generator[tuple[dict[str, object], dict[str, object]], None, None]:
        if (
            self._validation_database_path is not None
            and self._evaluation_worker_budget is not None
        ):
            from .parallel_validation import RulePairJob, config_payload, evaluate_rule_pairs

            if not pairs:
                return
            _, first_buy, first_sell = pairs[0]
            buy_rule = cast(RuleGroup, first_buy["rule"])
            sell_rule = cast(RuleGroup, first_sell["rule"])

            def jobs() -> Iterator[RulePairJob]:
                for _pair_id, buy, sell in pairs:
                    yield cast(RuleGroup, buy["rule"]), cast(RuleGroup, sell["rule"])

            yield from evaluate_rule_pairs(
                self._validation_database_path,
                jobs(),
                ref=ref,
                train_payload=config_payload(
                    _portfolio_config(config, buy_rule, sell_rule, train["start"], train["end"])
                ),
                validation_payload=config_payload(
                    _portfolio_config(
                        config, buy_rule, sell_rule, validation["start"], validation["end"]
                    )
                ),
                budget=self._evaluation_worker_budget,
                requested_workers=self._validation_workers,
                abort_check=abort_check,
            )
            return
        for _pair_id, buy, sell in pairs:
            self._check_cancelled(abort_check)
            buy_rule = cast(RuleGroup, buy["rule"])
            sell_rule = cast(RuleGroup, sell["rule"])
            yield (
                self._backtest_metrics(
                    config, ref, buy_rule, sell_rule, train["start"], train["end"]
                ),
                self._backtest_metrics(
                    config, ref, buy_rule, sell_rule, validation["start"], validation["end"]
                ),
            )

    def _backtest_metrics(
        self,
        config: IndividualResearchConfig,
        ref: StockRef,
        buy_rule: RuleGroup,
        sell_rule: RuleGroup,
        start_date: date,
        end_date: date,
    ) -> dict[str, object]:
        report = self._portfolio_service.run_stock(
            ref,
            _portfolio_config(config, buy_rule, sell_rule, start_date, end_date),
            metrics_only=True,
        )
        return _report_metrics(report)

    def _risk_base_payload(
        self,
        config: IndividualResearchConfig,
        buy_rule: RuleGroup,
        sell_rule: RuleGroup,
    ) -> dict[str, object]:
        payload = {
            "vipdoc_path": "",
            "universe": "codes",
            "codes": [f"{config.market}:{config.code}"],
            "instrument_types": ["stock"],
            "boards": [],
            "selected_signals": [],
            "combine_mode": "all",
            "minimum_matches": None,
            "buy_rule": rule_to_dict(buy_rule),
            "ranking_value": None,
            "single_security_mode": True,
            "rank_order": "desc",
            "max_positions": 1,
            "rebalance_frequency": "daily",
            "formula_text": None,
            "formula_parameters": {},
            "sell_signal": None,
            "stop_loss_pct": None,
            "take_profit_pct": None,
            "take_profit_mode": "pct",
            "take_profit_atr_multiplier": None,
            "take_profit_cooldown_days": 0,
            "stop_loss_mode": "pct",
            "stop_loss_atr_multiplier": None,
            "stop_loss_cooldown_days": 0,
            "trailing_stop_pct": None,
            "trailing_stop_mode": "pct",
            "trailing_stop_atr_multiplier": None,
            "trailing_stop_cooldown_days": 0,
            # 最长持仓交易日数随页面参数下发；None 表示不限制。候选采样在
            # strategy_discovery.candidates 里读这个键。
            "max_hold_days": config.max_hold_days,
            "atr_period": 14,
            "sell_value": None,
            "sell_value_operator": None,
            "sell_value_threshold": None,
            "compare_left_value": None,
            "compare_operator": None,
            "compare_right_value": None,
            "sell_rule": rule_to_dict(sell_rule),
            "date_mode": "custom",
            "start_date": config.start_date.isoformat(),
            "end_date": config.end_date.isoformat(),
            "initial_cash": config.initial_cash,
            "commission": config.commission,
            "min_commission": config.min_commission,
            "stamp_tax": config.stamp_tax,
            "slippage": config.slippage,
            "execution": config.execution,
            "fitness_rank_weight": 0.0,
            "fitness_min_trades": 5,
            "fitness_max_drawdown": 0.3,
            "position_mode": config.position_mode,
            "fixed_size": config.fixed_size,
            "exclude_st": False,
        }
        return cast(
            dict[str, object],
            PortfolioBacktestRequest.model_validate(payload).model_dump(mode="json"),
        )

    @staticmethod
    def _risk_complexity_cap(payload: Mapping[str, object]) -> int:
        """风控寻优的复杂度上限 = 这对规则自身的项数 + 三组风控参数。

        ``max_complexity`` 本来是给「规则本身正在被搜索」的条件挖掘用的；risk_only 搜索里
        规则是从父代继承的、只有止损 / 止盈 / 移动止盈三组在变。沿用挖掘那档 3 会让规则稍微
        复杂一点的标的**永远**没有候选能过约束：实测 SH600067 的短名单 6 对里有 2 对算出来
        上限是负数，1000 组全部撞在约束上，最后报「没有找到满足约束的策略候选」，整只标的被
        记成无可用策略——它其实有 10 对规则、训练段 3–19 笔买入。
        """

        parts = 0
        for side in ("buy_rule", "sell_rule"):
            rule = payload.get(side)
            if not isinstance(rule, Mapping):
                continue
            for key in ("signals", "conditions", "required_conditions"):
                items = rule.get(key)
                if isinstance(items, (list, tuple)):
                    parts += len(items)
        return parts + 3

    def _risk_discovery_request(
        self,
        base_config: Mapping[str, object],
        config: IndividualResearchConfig,
        windows: Mapping[str, Mapping[str, date] | None],
        *,
        seed: int,
    ) -> DiscoveryRequest:
        split_payload: dict[str, dict[str, str]] = {}
        for phase in ("search", "validation", "holdout"):
            window = windows.get("train" if phase == "search" else phase)
            if window is None:
                raise ValueError(f"{phase} 区间没有足够的交易日")
            split_payload[phase] = {
                "start_date": window["start"].isoformat(),
                "end_date": window["end"].isoformat(),
            }
        return DiscoveryRequest(
            base_config=dict(base_config),
            splits=split_payload,
            max_trials=config.risk_trials,
            timeout_seconds=7_200,
            validation_candidates=50,
            holdout_candidates=0,
            min_trades=0,
            max_drawdown=None,
            max_complexity=_ResearchEvaluationMixin._risk_complexity_cap(base_config),
            multifidelity_enabled=True,
            convergence_enabled=config.search_policy == SEARCH_POLICY_ID,
            research_search_policy=config.search_policy,
            seed=seed,
            candidate_mode="risk_only",
        )

    def _backtest_candidate_metrics(
        self,
        raw_config: Mapping[str, object],
        start_date: date,
        end_date: date,
    ) -> dict[str, object]:
        return _report_metrics(
            self._backtest_candidate_report(raw_config, start_date, end_date, metrics_only=True)
        )

    def full_period_metrics(
        self,
        candidate: Mapping[str, object],
        start_date: date,
        end_date: date,
    ) -> dict[str, object]:
        """Replay a selected candidate over the complete research interval."""

        config = candidate.get("config")
        if not isinstance(config, Mapping):
            raise ValueError("策略候选缺少完整回测配置")
        return self._backtest_candidate_metrics(config, start_date, end_date)

    def _backtest_candidate_detail(
        self,
        raw_config: Mapping[str, object],
        start_date: date,
        end_date: date,
    ) -> dict[str, object]:
        report = self._backtest_candidate_report(raw_config, start_date, end_date)
        benchmark_source = report.benchmark
        benchmark_metrics_source = (
            benchmark_source.get("performance") if benchmark_source is not None else None
        )
        benchmark_metrics = (
            dict(benchmark_metrics_source) if isinstance(benchmark_metrics_source, Mapping) else {}
        )
        benchmark_return = _number(benchmark_metrics.get("total_return"))
        strategy_return = _number(report.performance.get("total_return"))
        excess_return = (
            strategy_return - benchmark_return
            if strategy_return is not None and benchmark_return is not None
            else None
        )
        benchmark = (
            {
                "label": str(benchmark_source.get("label") or "个股买入持有"),
                "instrument_count": _integer(benchmark_source.get("instrument_count")),
                "total_return": benchmark_return,
                "annual_return": _number(benchmark_metrics.get("annual_return")),
                "max_drawdown": _number(benchmark_metrics.get("max_drawdown")),
            }
            if benchmark_source is not None
            else None
        )
        return {
            "start_date": report.start_date,
            "end_date": report.end_date,
            "bars": report.bars,
            "closed_trades": count_closed_trades(report.trades),
            "performance": dict(report.performance),
            "benchmark": benchmark,
            "benchmark_return": benchmark_return,
            "excess_return": excess_return,
            "equity_curve": [dict(point) for point in report.equity_curve],
            "trades": [dict(trade) for trade in report.trades],
            "data_fingerprint": report.data_fingerprint,
        }

    def _backtest_candidate_report(
        self,
        raw_config: Mapping[str, object],
        start_date: date,
        end_date: date,
        *,
        metrics_only: bool = False,
    ) -> PortfolioBacktestReport:
        payload = dict(raw_config)
        payload["date_mode"] = "custom"
        payload["start_date"] = start_date.isoformat()
        payload["end_date"] = end_date.isoformat()
        request = PortfolioBacktestRequest.model_validate(payload)
        config = request.to_config()
        if not config.codes or len(config.codes) != 1:
            raise ValueError("候选策略没有绑定到唯一股票")
        market_code = config.codes[0]
        market, code = market_code.split(":", 1) if ":" in market_code else ("SH", market_code)
        ref = self._adapter.stock_ref(config.vipdoc_path, cast(MarketCode, market), code)
        return self._portfolio_service.run_stock(ref, config, metrics_only=metrics_only)
