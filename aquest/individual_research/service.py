"""Single-security swing labels, condition mining, and staged exit optimization."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import date
from typing import cast

import numpy as np
import pandas as pd

from aquest.backtest.service import BacktestService
from aquest.coercion import as_finite_float as _number
from aquest.condition_research.models import rule_to_dict
from aquest.market_data.adapter import MarketDataAdapter
from aquest.market_data.models import StockRef
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.screening.jobs import TaskCancelledError
from aquest.screening.rules import RuleGroup
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
from aquest.strategy_discovery.service import StrategyDiscoveryService
from aquest.strategy_pool.selection import slices_for_common_windows, summarize_objective_winners
from aquest.swing_research.combinations import split_trading_days

from .evaluation import _ResearchEvaluationMixin
from .metrics import candidate_quality
from .models import IndividualResearchConfig
from .research_rules import (
    RULE_SHORTLIST_PER_BOARD,
    _configuration_fingerprint,
    _fingerprint_many,
    _individual_risk_candidate,
    _mapping_sequence,
    _parse_rule,
    _public_conditions,
    _public_rule_candidate,
    _segmentation_summary,
    _split_windows,
    _stable_seed,
    _trade_count,
    _unique_candidates,
)
from .research_rules import _condition_mask as _condition_mask
from .research_rules import _has_executed_buy as _has_executed_buy
from .research_rules import _rank_candidates as _rank_candidates
from .research_rules import _report_metrics as _report_metrics
from .research_rules import _rule_pairs as _rule_pairs
from .research_rules import _select_condition_candidates as _select_condition_candidates
from .research_rules import _select_rule_pairs as _select_rule_pairs
from .research_rules import _similar_triggers as _similar_triggers
from .search_policy import SEARCH_POLICY_ID, search_policy_settings
from .service_base import AbortCheck, ProgressCallback


class InsufficientResearchHistoryError(ValueError):
    """A deterministic split failure tied to the exact prepared market data."""

    def __init__(
        self,
        data_fingerprint: str,
        split_metadata: Mapping[str, object],
        *,
        message: str | None = None,
    ) -> None:
        super().__init__(message or "当前历史区间无法切出训练、验证、留出三段；请扩大历史区间")
        self.data_fingerprint = data_fingerprint
        self.split_metadata = dict(split_metadata)


def _apply_warmup_window(
    config: IndividualResearchConfig,
    frame: pd.DataFrame,
    data_fingerprint: str,
) -> IndividualResearchConfig:
    """Move the research start past the stock's own indicator warm-up.

    引擎只能读 ``start_date`` 之前的 K 线做预热，而每个标的能力不同：2016 年后
    上市的在它之前根本没有数据，老票也只有 2015 年那 244 个交易日（不足 268）。
    所以统一按「累计凑满 ``warmup_bars`` 根」决定研究起点：起点前已有的根数不够，
    就把差额从窗口里继续让出去，研究区间从让完之后的那一根开始；预热段自然落在
    训练/验证/留出与全区间回测之外（2026-10-23 全市场统一，此前只有新上市标的走
    这条路，老票带着没热透的指标起跑）。
    """

    if config.warmup_bars <= 0:
        return config
    dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
    in_window = (dates >= config.start_date) & (dates <= config.end_date)
    window_rows = np.flatnonzero(in_window.to_numpy(dtype=bool, copy=False))
    start_index = int(window_rows[0]) if window_rows.size else 0
    if start_index >= config.warmup_bars:
        return config
    warm_index = config.warmup_bars
    remaining = (
        int((dates.iloc[warm_index:] <= config.end_date).sum())
        if warm_index < len(dates) and dates.iloc[warm_index] <= config.end_date
        else 0
    )
    required = max(1, config.min_research_bars)
    if remaining < required:
        first_date = dates.iloc[0] if dates.size else config.start_date
        raise InsufficientResearchHistoryError(
            data_fingerprint,
            {
                "reason": "warmup_history",
                "warmup_bars": config.warmup_bars,
                "min_research_bars": config.min_research_bars,
                "bars": len(window_rows),
                "first_date": first_date.isoformat(),
                "start_date": config.start_date.isoformat(),
            },
            message=(
                f"上市历史不足：前 {config.warmup_bars} 根只作指标预热，"
                f"之后只剩 {remaining} 根研究样本"
                + (
                    f"，少于要求的 {config.min_research_bars} 根"
                    if config.min_research_bars > 0
                    else ""
                )
            ),
        )
    return replace(config, start_date=dates.iloc[warm_index])


class IndividualStockResearchService(_ResearchEvaluationMixin):
    """Run all stages for one symbol, keeping the final holdout untouched."""

    def __init__(
        self,
        *,
        adapter: MarketDataAdapter,
        backtest_service: BacktestService,
        portfolio_service: PortfolioBacktestService,
        strategy_service: StrategyDiscoveryService,
        validation_database_path: str | None = None,
        validation_workers: int = 1,
        evaluation_worker_budget: EvaluationWorkerBudget | None = None,
    ) -> None:
        self._adapter = adapter
        self._backtest_service = backtest_service
        self._portfolio_service = portfolio_service
        self._strategy_service = strategy_service
        self._validation_database_path = validation_database_path
        self._validation_workers = validation_workers
        self._evaluation_worker_budget = evaluation_worker_budget

    def run(
        self,
        config: IndividualResearchConfig,
        progress_callback: ProgressCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> dict[str, object]:
        run_started = time.perf_counter()
        stage_started = run_started
        stage_durations: dict[str, float] = {}
        ref = self._adapter.stock_ref("", config.market, config.code)
        if getattr(ref, "instrument_type", "stock") != "stock":
            raise ValueError("个股研究只支持股票行情")
        self._check_cancelled(abort_check)
        self._report(progress_callback, 2, "准备行情", "读取单股日线和指标")

        prepared = self._prepare(config, ref)
        if config.warmup_bars > 0:
            config = _apply_warmup_window(config, prepared.frame, prepared.data_fingerprint)
        dates, features, labels, signal_values, segments = self._research_window(prepared, config)
        windows: dict[str, dict[str, date] | None]
        if config.split_windows:
            split_slices = slices_for_common_windows(dates, config.split_windows)
            split_metadata = dict(config.common_split_metadata or {})
            split_metadata.setdefault(
                "method", "按共同市场日历固定切分 60/20/20，并在预测窗口边界清除前视样本"
            )
            split_metadata["holdout_policy"] = "留出段只复核最终风险候选，不参与条件或风险参数排序"
            windows = _split_windows(dates, split_slices)
            split_metadata["observed_windows"] = {
                phase: {
                    "start_date": bounds["start"].isoformat(),
                    "end_date": bounds["end"].isoformat(),
                }
                for phase, bounds in windows.items()
                if bounds is not None
            }
        else:
            split_slices, split_metadata = split_trading_days(dates, config.horizon)
            split_metadata["method"] = "按交易日顺序固定切分 60/20/20，并在预测窗口边界清除前视样本"
            split_metadata["holdout_policy"] = "留出段只复核最终风险候选，不参与条件或风险参数排序"
            windows = _split_windows(dates, split_slices)
        if any(window is None for window in windows.values()):
            raise InsufficientResearchHistoryError(prepared.data_fingerprint, split_metadata)

        segmentation = _segmentation_summary(segments, config)
        self._report(
            progress_callback,
            10,
            "识别波段",
            f"分析 {len(dates)} 个交易日：上涨波段 {segmentation.get('up_segments', 0)} 个，"
            f"下跌波段 {segmentation.get('down_segments', 0)} 个；生成买卖启动标签",
        )
        self._check_cancelled(abort_check)

        stage_durations["prepare_and_segment"] = time.perf_counter() - stage_started
        stage_started = time.perf_counter()
        candidates_by_side = self._mine_conditions(
            config,
            features,
            labels,
            signal_values,
            split_slices["train"],
        )
        stage_durations["mine_conditions"] = time.perf_counter() - stage_started
        stage_started = time.perf_counter()
        buy_candidates = candidates_by_side["buy"]
        sell_candidates = candidates_by_side["sell"]
        self._report(
            progress_callback,
            20,
            "发现买卖条件",
            f"买入候选 {len(buy_candidates)} 个，卖出候选 {len(sell_candidates)} 个",
        )
        if not buy_candidates or not sell_candidates:
            return self._empty_result(
                config,
                ref,
                prepared.data_fingerprint,
                segmentation,
                split_metadata,
                _public_conditions(candidates_by_side),
                "训练段没有足够的上涨/下跌样本，无法组成完整买卖规则；扩大日期区间或更换搜索指标后重试。",
                trading_days=len(dates),
            )

        pairs = _rule_pairs(buy_candidates, sell_candidates)
        train_window = cast(dict[str, date], windows["train"])
        validation_window = cast(dict[str, date], windows["validation"])
        rule_candidates: list[dict[str, object]] = []
        total_pairs = len(pairs)
        if self._evaluation_worker_budget is not None:
            self._report(progress_callback, 20, "验证买卖条件", "候选已生成，等待可用计算资源")
        pair_metrics = self._rule_pair_metrics(
            config, ref, pairs, train_window, validation_window, abort_check
        )
        with closing(pair_metrics):
            for index, ((pair_id, buy, sell), (train_metrics, validation_metrics)) in enumerate(
                zip(pairs, pair_metrics, strict=True), start=1
            ):
                self._check_cancelled(abort_check)
                buy_rule = buy["rule"]
                sell_rule = sell["rule"]
                assert isinstance(buy_rule, RuleGroup)
                assert isinstance(sell_rule, RuleGroup)
                rule_candidates.append(
                    {
                        "candidate_id": pair_id,
                        "buy": _public_rule_candidate(buy),
                        "sell": _public_rule_candidate(sell),
                        "buy_rule": rule_to_dict(buy_rule),
                        "sell_rule": rule_to_dict(sell_rule),
                        "train": train_metrics,
                        "validation": validation_metrics,
                    }
                )
                self._report(
                    progress_callback,
                    20 + int(25 * index / max(1, total_pairs)),
                    "验证买卖条件",
                    f"训练与验证回测：已验证 {index} / {total_pairs} 组买卖组合",
                )

        rule_by_sharpe = _rank_candidates(rule_candidates, "sharpe")
        rule_by_return = _rank_candidates(rule_candidates, "annual_return")
        # 退出风控只能作用在**已经持有**的仓位上：训练段一笔买入都没成交的规则对，跑 3000 组
        # 参数得到的净值与基准恒等——没有仓位就没有卖出，现金不变，之后的买入也永远开不了。
        # 这种对既不该占用短名单名额（它年化 0.00、回撤 0，会排在真实候选前面），也不该进寻优
        # （风控搜索的 min_trades 被设成 0，唯一拦住它的就是"零成交不参评"这条规则）。
        searchable = [item for item in rule_candidates if _has_executed_buy(item)]
        if rule_candidates and not searchable:
            return self._empty_result(
                config,
                ref,
                prepared.data_fingerprint,
                segmentation,
                split_metadata,
                _public_conditions(candidates_by_side),
                "买卖规则候选在训练段没有任何买入成交，退出风控寻优不可能产生交易，已按零成交跳过；"
                "请放宽买入条件或扩大日期区间后重试。",
                trading_days=len(dates),
                rule_candidates=rule_candidates,
            )
        selected_rule_pairs = _select_rule_pairs(searchable)
        if not selected_rule_pairs:
            return self._empty_result(
                config,
                ref,
                prepared.data_fingerprint,
                segmentation,
                split_metadata,
                _public_conditions(candidates_by_side),
                "买卖规则候选没有可计算的验证绩效。",
                trading_days=len(dates),
                rule_candidates=rule_candidates,
            )

        stage_durations["rule_pair_validation"] = time.perf_counter() - stage_started
        stage_started = time.perf_counter()
        risk_candidates: list[dict[str, object]] = []
        risk_search_runs: list[dict[str, object]] = []
        risk_data_fingerprints: set[str] = set()
        evaluation_scope = (
            self._strategy_service.reuse_risk_evaluation_pool()
            if isinstance(self._strategy_service, StrategyDiscoveryService)
            else nullcontext()
        )
        with evaluation_scope:
            for pair_index, pair in enumerate(selected_rule_pairs, start=1):
                self._check_cancelled(abort_check)
                pair_id = str(pair["candidate_id"])
                buy_rule = _parse_rule(pair.get("buy_rule"))
                sell_rule = _parse_rule(pair.get("sell_rule"))
                if buy_rule is None or sell_rule is None:
                    continue
                request_payload = self._risk_base_payload(config, buy_rule, sell_rule)
                discovery_request = self._risk_discovery_request(
                    request_payload,
                    config,
                    windows,
                    seed=_stable_seed(config, pair_id),
                )
                try:
                    result = self._strategy_service.run(
                        discovery_request,
                        progress_callback=self._risk_progress(
                            progress_callback,
                            pair_index,
                            len(selected_rule_pairs),
                            pair_id,
                            pair,
                        ),
                        abort_check=abort_check,
                    )
                except (RuntimeError, ValueError) as exc:
                    if abort_check is not None and abort_check():
                        raise TaskCancelledError("个股研究已取消") from exc
                    risk_search_runs.append(
                        {
                            "rule_id": pair_id,
                            "search_metadata": {
                                "max_trials": config.risk_trials,
                                "stop_reason": "failed",
                            },
                            "error": str(exc),
                        }
                    )
                    risk_candidates.append(
                        {
                            "candidate_id": pair_id,
                            "condition_candidate_id": pair_id,
                            "error": str(exc),
                            "config": request_payload,
                            "metrics": {},
                        }
                    )
                    continue
                risk_search_runs.append(
                    {
                        "rule_id": pair_id,
                        "search_metadata": result.get("search_metadata", {}),
                        "stage_durations_seconds": result.get("stage_durations_seconds", {}),
                    }
                )
                risk_fingerprint = result.get("data_fingerprint")
                if isinstance(risk_fingerprint, str) and risk_fingerprint:
                    risk_data_fingerprints.add(risk_fingerprint)
                for board in ("results_by_sharpe", "results_by_return"):
                    for raw_candidate in _mapping_sequence(result.get(board)):
                        enriched = _individual_risk_candidate(raw_candidate, pair)
                        enriched["research_search"] = risk_search_runs[-1]
                        risk_candidates.append(enriched)

        stage_durations["risk_search"] = time.perf_counter() - stage_started
        stage_started = time.perf_counter()
        if len(risk_data_fingerprints) > 1:
            raise ValueError("本地行情在不同买卖规则寻优之间发生变化，请重新运行个股研究")

        unique_risk_candidates = _unique_candidates(risk_candidates, key="candidate_hash")
        ranked_sharpe = _rank_candidates(unique_risk_candidates, "sharpe")[:10]
        ranked_return = _rank_candidates(unique_risk_candidates, "annual_return")[:10]
        final_holdout = _unique_candidates([*ranked_sharpe, *ranked_return], key="candidate_hash")
        holdout_window = cast(dict[str, date], windows["holdout"])
        final_by_hash: dict[str, dict[str, object]] = {}
        total_holdout = len(final_holdout)
        for index, candidate in enumerate(final_holdout, start=1):
            self._check_cancelled(abort_check)
            candidate_config = candidate.get("config")
            if not isinstance(candidate_config, Mapping):
                continue
            try:
                holdout_metrics = self._backtest_candidate_metrics(
                    candidate_config,
                    holdout_window["start"],
                    holdout_window["end"],
                )
            except (TypeError, ValueError) as exc:
                holdout_metrics = {"error": str(exc), "closed_trades": 0}
            raw_metrics = candidate.get("metrics")
            metrics = dict(raw_metrics) if isinstance(raw_metrics, Mapping) else {}
            metrics["holdout"] = holdout_metrics
            candidate["metrics"] = metrics
            validation = metrics.get("validation")
            final_validation_metrics = validation if isinstance(validation, Mapping) else {}
            candidate["quality"] = dict(
                candidate_quality(
                    _trade_count(final_validation_metrics),
                    _trade_count(holdout_metrics),
                    _number(final_validation_metrics.get("max_drawdown")),
                )
            )
            final_by_hash[str(candidate.get("candidate_hash") or candidate.get("candidate_id"))] = (
                candidate
            )
            self._report(
                progress_callback,
                78 + int(10 * index / max(1, total_holdout)),
                "留出段复核",
                f"已复核 {index} / {total_holdout} 组最终候选",
            )

        full_backtest_fingerprints: set[str] = set()
        full_backtests: dict[str, dict[str, object]] = {}
        winner_hashes: set[object] = set()
        if config.pool_replay_only:
            winners = summarize_objective_winners(
                {"results_by_sharpe": ranked_sharpe, "results_by_return": ranked_return},
                max_hold_days=config.max_hold_days,
            )
            winner_hashes = {
                winner["candidate_hash"]
                for winner in winners.values()
                if winner and "candidate_hash" in winner
            }
        total_full_backtests = len(final_holdout)
        for index, candidate in enumerate(final_holdout, start=1):
            self._check_cancelled(abort_check)
            # 先保留一份成功回放用于核对指纹，余下落选候选无需生成曲线和成交。
            if (
                config.pool_replay_only
                and full_backtest_fingerprints
                and candidate.get("candidate_hash") not in winner_hashes
            ):
                continue
            candidate_config = candidate.get("config")
            if not isinstance(candidate_config, Mapping):
                continue
            try:
                full_backtest = self._backtest_candidate_detail(
                    candidate_config,
                    config.start_date,
                    config.end_date,
                )
            except (TypeError, ValueError, RuntimeError) as exc:
                full_backtest = {
                    "start_date": config.start_date.isoformat(),
                    "end_date": config.end_date.isoformat(),
                    "bars": 0,
                    "performance": {},
                    "equity_curve": [],
                    "trades": [],
                    "error": str(exc),
                }
            fingerprint = full_backtest.get("data_fingerprint")
            if isinstance(fingerprint, str) and fingerprint:
                full_backtest_fingerprints.add(fingerprint)
            candidate_key = str(candidate.get("candidate_hash") or candidate.get("candidate_id"))
            candidate["full_backtest_id"] = candidate_key
            full_backtests[candidate_key] = full_backtest
            self._report(
                progress_callback,
                88 + int(11 * index / max(1, total_full_backtests)),
                "完整区间回测",
                f"已回测 {index} / {total_full_backtests} 组最终候选",
            )

        if len(full_backtest_fingerprints) > 1:
            raise ValueError("最终候选完整区间回测期间本地行情发生变化，请重新运行个股研究")

        def final_board(entries: Sequence[dict[str, object]]) -> list[dict[str, object]]:
            return [
                final_by_hash.get(
                    str(item.get("candidate_hash") or item.get("candidate_id")),
                    item,
                )
                for item in entries
            ]

        data_fingerprint = _fingerprint_many(
            prepared.data_fingerprint,
            sorted(risk_data_fingerprints | full_backtest_fingerprints),
        )
        final_result: dict[str, object] = {
            "market": config.market,
            "code": config.code,
            "name": ref.name or config.name,
            "start_date": config.start_date.isoformat(),
            "end_date": config.end_date.isoformat(),
            "date_range": {
                "start": config.start_date.isoformat(),
                "end": config.end_date.isoformat(),
                "days": len(dates),
            },
            "single_security_mode": True,
            "segmentation": segmentation,
            "split_metadata": split_metadata,
            "condition_candidates": _public_conditions(candidates_by_side),
            "rule_candidates": {
                "results_by_sharpe": rule_by_sharpe[:10],
                "results_by_return": rule_by_return[:10],
                "evaluated_pairs": len(rule_candidates),
                "shortlist_per_board": RULE_SHORTLIST_PER_BOARD,
                "selected_rule_count": len(selected_rule_pairs),
            },
            "results_by_sharpe": final_board(ranked_sharpe),
            "results_by_return": final_board(ranked_return),
            "full_backtests": full_backtests,
            "candidate_count": len(unique_risk_candidates),
            "risk_errors": [
                str(item["error"]) for item in risk_candidates if isinstance(item.get("error"), str)
            ],
            "stage_durations_seconds": {
                **stage_durations,
                "final_replays": time.perf_counter() - stage_started,
                "total": time.perf_counter() - run_started,
            },
            "risk_search_runs": risk_search_runs,
            "search_policy": search_policy_settings()
            if config.search_policy == SEARCH_POLICY_ID
            else {"id": "legacy"},
            "condition_counts": {side: len(items) for side, items in candidates_by_side.items()},
            "risk_rule_sets": [str(item["candidate_id"]) for item in selected_rule_pairs],
            "risk_trials_per_rule_set": config.risk_trials,
            "searched_value_ids": list(config.value_ids),
            "searched_signal_ids": list(config.signal_ids),
            "data_fingerprint": data_fingerprint,
            "market_fingerprint": prepared.data_fingerprint,
            "configuration_fingerprint": _configuration_fingerprint(config),
            "limitations": [
                "个股条件依据单只股票的历史时间序列挖掘，不代表可泛化到其他股票。",
                "留出表现只复核最终候选，仍是历史模拟结果。",
            ],
        }
        if not unique_risk_candidates:
            failures = final_result["risk_errors"]
            detail = str(failures[0]) if isinstance(failures, list) and failures else ""
            final_result["reason"] = (
                f"没有可计算的退出风控候选：{detail}"
                if detail
                else "没有可计算的退出风控候选；可扩大历史区间或放宽指标范围。"
            )
        self._report(progress_callback, 100, "完成", "个股研究完成")
        return final_result

    @staticmethod
    def _risk_progress(
        progress_callback: ProgressCallback | None,
        pair_index: int,
        pair_count: int,
        pair_id: str,
        pair: Mapping[str, object] | None = None,
    ) -> Callable[..., None] | None:
        if progress_callback is None:
            return None

        def report(
            current: int, total: int, stage: str, _details: Mapping[str, object] | None = None
        ) -> None:
            overall = _details.get("overall_progress") if _details is not None else None
            fraction = (
                min(1.0, max(0.0, float(overall)))
                if isinstance(overall, (int, float))
                else (min(1.0, max(0.0, current / total if total else 1.0)))
            )
            stage_label = {
                "preparing_snapshot": "准备行情与指标快照",
                "searching": "搜索止损、止盈和冷却参数",
                "converged": "提前收敛，继续精筛",
                "refining_medium": "中等精度复核候选",
                "refining_full": "完整精度复核候选",
                "validation": "验证区间回测",
                "holdout": "留出区间复核",
                "completed": "本组寻优完成",
            }.get(stage, stage)
            count_label = "已尝试" if stage in {"searching", "converged"} else "阶段进度"
            percent = 45 + int(33 * ((pair_index - 1 + fraction) / max(pair_count, 1)))
            IndividualStockResearchService._report(
                progress_callback,
                percent,
                "止盈止损寻优",
                f"规则 {pair_index}/{pair_count} · {pair_id[:8]} · {stage_label}"
                f" · {count_label} {current}/{total}",
                work_details={
                    "stage": stage_label,
                    "current": current,
                    "total": total,
                    "rule_index": pair_index,
                    "rule_count": pair_count,
                    "buy_rule": pair.get("buy_rule") if pair else None,
                    "sell_rule": pair.get("sell_rule") if pair else None,
                    "elapsed_seconds": _details.get("elapsed_seconds") if _details else None,
                    "best_sharpe": _details.get("best_sharpe") if _details else None,
                    "best_return": _details.get("best_return") if _details else None,
                    "best_orders": _details.get("best_orders") if _details else None,
                },
            )

        return report

    @staticmethod
    def _report(
        progress_callback: ProgressCallback | None,
        percent: int,
        phase: str,
        message: str,
        *,
        work_details: Mapping[str, object] | None = None,
    ) -> None:
        if progress_callback is None:
            return
        from aquest.screening.jobs import report_progress_detail

        bounded = min(100, max(0, percent))
        report_progress_detail(
            progress_callback,
            {
                "phase": phase,
                "phase_label": message,
                "overall_progress": bounded / 100.0,
                "work_details": dict(work_details) if work_details else {},
            },
        )
        progress_callback(bounded, 100)

    @staticmethod
    def _empty_result(
        config: IndividualResearchConfig,
        ref: StockRef,
        data_fingerprint: str,
        segmentation: Mapping[str, object],
        split_metadata: Mapping[str, object],
        condition_candidates: Mapping[str, object],
        reason: str,
        *,
        trading_days: int,
        rule_candidates: Sequence[Mapping[str, object]] = (),
    ) -> dict[str, object]:
        return {
            "market": config.market,
            "code": config.code,
            "name": ref.name or config.name,
            "start_date": config.start_date.isoformat(),
            "end_date": config.end_date.isoformat(),
            "date_range": {
                "start": config.start_date.isoformat(),
                "end": config.end_date.isoformat(),
                "days": trading_days,
            },
            "single_security_mode": True,
            "segmentation": dict(segmentation),
            "split_metadata": dict(split_metadata),
            "condition_candidates": dict(condition_candidates),
            "rule_candidates": {
                "results_by_sharpe": [],
                "results_by_return": list(rule_candidates),
            },
            "results_by_sharpe": [],
            "results_by_return": [],
            "candidate_count": 0,
            "risk_trials_per_rule_set": config.risk_trials,
            "data_fingerprint": data_fingerprint,
            "market_fingerprint": data_fingerprint,
            "configuration_fingerprint": _configuration_fingerprint(config),
            "reason": reason,
        }


__all__ = ["IndividualStockResearchService"]
