"""Signal scanning and per-stock strategy replay for the market pool."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import cast

from aquest.backtest.models import BacktestConfig
from aquest.backtest.trades import count_closed_trades
from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.errors import error_reason
from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.market_data.models import StockRef
from aquest.market_data.risk_warning import is_risk_warning_symbol
from aquest.portfolio_backtest.models import HOLDING_RISK_FIELDS
from aquest.screening.engine import evaluate_rule_group
from aquest.screening.jobs import TaskCancelledError

from .candidate_rules import (
    PoolObjective,
    _active_candidate,
    _feature_ids,
    _holding_strategy_is_weak,
    _parse_rule,
    _payload_session,
    _pool_portfolio_config,
    _portfolio_strategies,
    _signal_row,
    _signal_sort_key,
    _signal_state,
    _status_order,
    _union_rule,
)
from .progress import PoolProgressCallback, _report
from .quality import (
    benchmark_full_return,
    fresh_quality_inputs,
    research_end_from_entry,
    weak_strategy_reasons,
)
from .service_base import _StrategyPoolServiceBase
from .signal_session import resolve_signal_session
from .tracking_store import PoolTrackingStore

STRATEGY_HOLDING_BATCH_SIZE = 100
STRATEGY_HOLDING_VIRTUAL_CASH = 1_000_000_000_000.0


class _SignalScanMixin(_StrategyPoolServiceBase):
    """Methods for latest-session signal scanning and strategy holding replay."""

    def _portfolio_summary(
        self,
        objective: PoolObjective,
        windows: Mapping[str, tuple[date, date]],
        latest_date: date,
        *,
        progress_callback: PoolProgressCallback | None,
        progress_index: int,
        progress_total: int,
        abort_check: Callable[[], bool] | None,
    ) -> dict[str, object]:
        if self._portfolio_service is None or self._pool_store is None:
            return {"objective": objective, "available": False, "reason": "组合回测服务未配置"}
        refs = self._list_refs(None)
        strategies, priorities = _portfolio_strategies(
            self._pool_store.list_entries(),
            refs,
            objective,
        )
        if not strategies:
            return {"objective": objective, "available": False, "reason": "没有可用策略"}
        config = _pool_portfolio_config(
            refs,
            strategies,
            priorities,
            start_date=windows["holdout"][0],
            end_date=windows["holdout"][1],
        )

        def report_progress(current: int, total: int) -> None:
            if abort_check is not None and abort_check():
                raise TaskCancelledError("组合留出段回测已取消")
            if progress_callback is not None:
                ratio = current / total if total else 1.0
                progress_callback(
                    progress_index + (1 if ratio >= 1.0 else 0),
                    progress_total,
                    "组合留出段回测",
                    {
                        "overall_progress": (progress_index + ratio) / max(1, progress_total),
                        "objective": objective,
                        "completed_symbols": current,
                        "total_symbols": total,
                    },
                )

        try:
            report = self._portfolio_service.run(
                config,
                report_progress,
                abort_check=abort_check,
            )
        except TaskCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve per-symbol pool results if portfolio fails
            return {
                "objective": objective,
                "available": False,
                "reason": error_reason(exc, limit=500, fallback="组合留出段回测失败"),
            }
        return {
            "objective": objective,
            "available": True,
            "start_date": report.start_date,
            "end_date": report.end_date,
            "strategy_count": len(strategies),
            "performance": dict(report.performance),
            "benchmark": dict(report.benchmark) if report.benchmark is not None else None,
            "risk_controls": dict(report.risk_controls),
            "transactions": len(report.trades),
            "closed_trades": count_closed_trades(report.trades),
            "data_fingerprint": report.data_fingerprint,
        }

    def _current_strategy_snapshot(
        self,
        refs: Sequence[StockRef],
        strategies: Mapping[str, Mapping[str, object]],
        priorities: Mapping[str, float],
        *,
        start_date: date,
        latest_date: date,
        progress_callback: PoolProgressCallback | None,
        progress_index: int,
        progress_total: int,
        abort_check: Callable[[], bool] | None,
    ) -> dict[str, object]:
        if self._portfolio_service is None:
            return {"available": False, "reason": "逐股持仓回放服务未配置"}
        selected_refs = [ref for ref in refs if f"{ref.market}{ref.code}" in strategies]
        if not selected_refs:
            if progress_callback is not None:
                _report(
                    progress_callback,
                    progress_index + 1,
                    progress_total,
                    "没有可用的逐股持仓策略",
                    "",
                    0,
                )
            return {
                "available": True,
                "holding_scope": "per_stock_strategy",
                "as_of_date": latest_date.isoformat(),
                "current_state": {"as_of": latest_date.isoformat(), "holdings": []},
                "holdings": [],
                "risk_exit_signals": [],
            }

        holdings: list[dict[str, object]] = []
        risk_exits: list[dict[str, object]] = []
        fingerprints: list[str] = []
        failures: list[str] = []
        batches = [
            selected_refs[offset : offset + STRATEGY_HOLDING_BATCH_SIZE]
            for offset in range(0, len(selected_refs), STRATEGY_HOLDING_BATCH_SIZE)
        ]
        for batch_index, batch_refs in enumerate(batches):
            if abort_check is not None and abort_check():
                raise TaskCancelledError("逐股持仓状态回放已取消")
            batch_strategies = {
                f"{ref.market}{ref.code}": strategies[f"{ref.market}{ref.code}"]
                for ref in batch_refs
            }
            batch_priorities = {symbol: priorities.get(symbol, 1.0) for symbol in batch_strategies}

            def report_progress(current: int, total: int) -> None:
                if abort_check is not None and abort_check():
                    raise TaskCancelledError("逐股持仓状态回放已取消")
                if progress_callback is None:
                    return
                ratio = current / total if total else 1.0
                progress_callback(
                    progress_index + batch_index + (1 if ratio >= 1.0 else 0),
                    progress_total,
                    "回放各股策略持仓",
                    {
                        "overall_progress": (progress_index + batch_index + ratio)
                        / max(1, progress_total),
                        "completed_symbols": min(
                            len(selected_refs),
                            batch_index * STRATEGY_HOLDING_BATCH_SIZE + current,
                        ),
                        "total_symbols": len(selected_refs),
                        "current_parallelism": 1,
                        "maximum_parallelism": 1,
                    },
                )

            config = _pool_portfolio_config(
                batch_refs,
                batch_strategies,
                batch_priorities,
                start_date=start_date,
                end_date=latest_date,
                max_positions=len(batch_refs),
                initial_cash=STRATEGY_HOLDING_VIRTUAL_CASH,
            )
            try:
                report = self._portfolio_service.run(
                    config,
                    report_progress,
                    abort_check=abort_check,
                )
            except TaskCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one group of ticker failures
                failures.append(error_reason(exc))
                continue

            fingerprints.append(report.data_fingerprint)
            current_state = report.current_state or {}
            batch_as_of = str(current_state.get("as_of") or latest_date.isoformat())
            raw_holdings = current_state.get("holdings")
            if isinstance(raw_holdings, (list, tuple)):
                for item in raw_holdings:
                    if not isinstance(item, Mapping):
                        continue
                    holding: dict[str, object] = {
                        "market": str(item.get("market") or ""),
                        "code": str(item.get("code") or ""),
                        "name": str(item.get("name") or ""),
                        "status": "held",
                    }
                    # 三档风控线、挂单状态与持有到期原样透传：界面上「今日触发风控、
                    # 下一交易日开盘卖出」就靠这几个字段说清楚。
                    holding.update(
                        {key: item.get(key) for key in HOLDING_RISK_FIELDS if key in item}
                    )
                    holding_return = _finite_metric(item.get("unrealized_pnl_pct"))
                    if holding_return is not None:
                        holding["holding_return_pct"] = holding_return
                    holdings.append(holding)
            for trade in report.trades:
                if trade.get("date") != batch_as_of or trade.get("risk_trigger") is None:
                    continue
                risk_exit = dict(trade)
                pnl = _finite_metric(trade.get("pnl"))
                cost_basis = _finite_metric(trade.get("cost_basis"))
                if pnl is not None and cost_basis is not None and cost_basis > 0:
                    risk_exit["trade_return_pct"] = pnl / cost_basis
                risk_exits.append(risk_exit)

        if progress_callback is not None:
            progress_callback(
                progress_index + len(batches),
                progress_total,
                "完成逐股持仓回放",
                {
                    "overall_progress": min(
                        1.0,
                        (progress_index + len(batches)) / max(1, progress_total),
                    ),
                    "completed_symbols": len(selected_refs),
                    "total_symbols": len(selected_refs),
                },
            )
        data_fingerprint = hashlib.sha256(
            "|".join(sorted(fingerprints)).encode("utf-8")
        ).hexdigest()
        return {
            "available": bool(fingerprints),
            "as_of_date": latest_date.isoformat(),
            "current_state": {
                "as_of": latest_date.isoformat(),
                "positions_count": len(holdings),
                "holdings": holdings,
            },
            "holdings": holdings,
            "risk_exit_signals": risk_exits,
            "data_fingerprint": data_fingerprint,
            "failed_batches": len(failures),
            "reason": "；".join(failures[:3]) if failures else None,
        }

    def _scan_signals(
        self,
        payload: Mapping[str, object],
        *,
        job_id: str,
        single_symbol: tuple[str, str] | None,
        progress_callback: PoolProgressCallback | None,
        abort_check: Callable[[], bool] | None,
    ) -> dict[str, object]:
        exclude_st = (
            self._pool_store is not None
            and (self._pool_store.read_research_settings() or {}).get("exclude_st") is True
        )
        objective = str(payload.get("objective") or "annual_return")
        if objective not in {"annual_return", "sharpe"}:
            raise ValueError("策略池目标必须是 annual_return 或 sharpe")
        if self._backtest_service is None or self._pool_store is None:
            raise ValueError("策略池信号扫描服务未配置")
        refs = self._list_refs(single_symbol)
        raw_entries = self._pool_store.list_entries()
        entries = {(str(item.get("market")), str(item.get("code"))): item for item in raw_entries}
        position_strategies, position_priorities = _portfolio_strategies(
            raw_entries,
            refs,
            cast(PoolObjective, objective),
            require_validation_metric=False,
        )
        position_refs = [ref for ref in refs if f"{ref.market}{ref.code}" in position_strategies]
        strategy_snapshot = []
        for ref in position_refs:
            active = position_strategies.get(f"{ref.market}{ref.code}")
            if active is None:
                continue
            candidate_version = active.get("candidate_id") or active.get("candidate_hash")
            strategy_snapshot.append(
                {
                    "market": ref.market,
                    "code": ref.code,
                    "candidate_id": str(candidate_version or ""),
                }
            )
        strategy_snapshot.sort(key=lambda item: (item["market"], item["code"]))
        market_status = self._store.status()
        # 这条路径只按规则求值，不跑模拟，拿不到冷却期——所以直接读跟踪快照写下的
        # 结论，让两条路径的买入口径一致（2026-10-08 用户澄清：冷却期内不触发买入
        # 信号）。读不到就当没有阻断，行为退回改动前，不会因为查询失败把信号全吃掉。
        blockades = PoolTrackingStore(self._store).buy_blockades(objective)
        # 弱策略判定改用跟踪摘要里的最新口径：那是每天回放到最新收盘的全区间指标，
        # 研究时冻结的候选指标只作为老快照的兜底。
        summaries = PoolTrackingStore(self._store).applied_summaries()
        buy_signals: list[dict[str, object]] = []
        sell_signals: list[dict[str, object]] = []
        states: list[dict[str, object]] = []
        failed = 0
        position_batches = (
            math.ceil(len(position_refs) / STRATEGY_HOLDING_BATCH_SIZE)
            if self._portfolio_service is not None
            else 0
        )
        total_work = len(position_refs) + max(1, position_batches)
        # 扫描日以提交时定下的 as_of_date 为准：任务排队期间行情又同步了新一天，
        # 也不能把这一轮的结果改挂到另一天（历史视图按这个日期分组）。
        target_session = _payload_session(payload.get("as_of_date"))
        data_lag: object = payload.get("data_lag")
        if target_session is None:
            session = resolve_signal_session(self._store)
            target_session = session.scanned
            data_lag = data_lag or session.lag
        latest_date: date | None = target_session
        if latest_date is None and market_status.data_end:
            try:
                latest_date = date.fromisoformat(market_status.data_end[:10])
            except ValueError:
                latest_date = None
        for index, ref in enumerate(position_refs, start=1):
            if abort_check is not None and abort_check():
                raise TaskCancelledError("策略池信号扫描已取消")
            symbol = f"{ref.market}{ref.code}"
            entry = entries.get((ref.market, ref.code))
            active_candidate = _active_candidate(entry, objective)
            if active_candidate is None:
                continue
            try:
                buy_rule = _parse_rule(active_candidate.get("buy_rule"))
                sell_rule = _parse_rule(active_candidate.get("sell_rule"))
                if buy_rule is None or sell_rule is None:
                    raise ValueError("策略缺少买入或卖出规则")
                union_rule = _union_rule(buy_rule, sell_rule)
                feature_ids = _feature_ids(buy_rule, sell_rule)
                backtest_config = BacktestConfig(
                    market=ref.market,
                    code=ref.code,
                    vipdoc_path="",
                    buy_rule=union_rule,
                    sell_rule=union_rule,
                    always_in_market=False,
                    close_at_end=False,
                    instrument_type="stock",
                    board=ref.board,
                )
                prepared = self._backtest_service.prepare_for_ref(
                    backtest_config,
                    ref,
                    feature_ids=feature_ids,
                )
                observed_date = prepared.frame.iloc[-1]["date"]
                if hasattr(observed_date, "date"):
                    observed_date = observed_date.date()
                if isinstance(observed_date, date):
                    # 单只标的的最后一根 bar 不能晚于这一轮的扫描日，否则未来日期或
                    # 错年份的已完成行会把整轮的 as_of_date 推后。
                    if target_session is not None:
                        observed_date = min(observed_date, target_session)
                    latest_date = max(latest_date, observed_date) if latest_date else observed_date
                buy = bool(
                    evaluate_rule_group(buy_rule, prepared.formula_results, FORMULA_REGISTRY)[-1]
                )
                sell = bool(
                    evaluate_rule_group(sell_rule, prepared.formula_results, FORMULA_REGISTRY)[-1]
                )
                as_of = str(prepared.frame.iloc[-1]["date"])[:10]
                # 阻断结论跟着快照日期走：快照停在更早的交易日说明这只标的没参与最近的
                # 回放，那份冷却状态不能用来否决今天的信号。
                blockade = blockades.get((ref.market, ref.code))
                blocked = blockade is not None and blockade[1] == as_of
                # 质量过滤（2026-10-09 用户决策）：全区间平仓交易不足 20 笔或跑输
                # 全段基准的策略，三个信号列表都不展示——规则事实照常评估，但
                # 「不值得按其行动」的信号隐藏、状态退回 flat。判定与跟踪路径共用
                # quality 模块，两处口径必须一致。
                weak_metrics, weak_benchmark = fresh_quality_inputs(
                    summaries.get((ref.market, ref.code, objective)),
                    active_candidate,
                    fallback_benchmark=benchmark_full_return(
                        _mapping(entry.get("benchmark") if entry else None)
                    ),
                    research_end=research_end_from_entry(entry),
                )
                weak_reasons = weak_strategy_reasons(weak_metrics, weak_benchmark)
                buy = (
                    buy
                    and not blocked
                    and not weak_reasons
                    and not (exclude_st and is_risk_warning_symbol(ref))
                )
                sell = sell and not weak_reasons
                if buy:
                    buy_signals.append(_signal_row(ref, active_candidate, objective, as_of, "buy"))
                if sell:
                    sell_signals.append(
                        _signal_row(ref, active_candidate, objective, as_of, "sell")
                    )
                state = "buy_sell" if buy and sell else "buy" if buy else "sell" if sell else "flat"
                states.append(_signal_state(ref, state, active_candidate, objective))
            except Exception as exc:  # noqa: BLE001 - one unavailable formula cannot hide other signals
                failed += 1
                states.append(
                    _signal_state(ref, "error", active_candidate, objective, str(exc)[:200])
                )
            _report(progress_callback, index, total_work, "扫描当天买卖信号", symbol, 0)
        buy_signals.sort(key=lambda row: _signal_sort_key(row, objective))
        sell_signals.sort(key=lambda row: _signal_sort_key(row, objective))
        model_portfolio: dict[str, object] = {
            "available": False,
            "holding_scope": "per_stock_strategy",
            "holdings": [],
            "risk_exit_signals": [],
            "reason": "没有可用于逐股回放的策略",
        }
        if (
            latest_date is not None
            and self._portfolio_service is not None
            and self._pool_store is not None
        ):
            try:
                start_date = (
                    date.fromisoformat(market_status.data_start[:10])
                    if market_status.data_start
                    else latest_date
                )
                model_portfolio = self._current_strategy_snapshot(
                    position_refs,
                    position_strategies,
                    position_priorities,
                    start_date=start_date,
                    latest_date=latest_date,
                    progress_callback=progress_callback,
                    progress_index=len(position_refs),
                    progress_total=total_work,
                    abort_check=abort_check,
                )
            except ValueError as exc:
                model_portfolio = {
                    "available": False,
                    "holding_scope": "per_stock_strategy",
                    "holdings": [],
                    "risk_exit_signals": [],
                    "reason": str(exc),
                }
            except TaskCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - direct rule signals are still useful
                model_portfolio = {
                    "available": False,
                    "holding_scope": "per_stock_strategy",
                    "holdings": [],
                    "risk_exit_signals": [],
                    "reason": error_reason(exc, limit=500, fallback="模拟组合状态计算失败"),
                }
        elif progress_callback is not None:
            _report(
                progress_callback,
                len(position_refs) + 1,
                total_work,
                "逐股持仓回放服务不可用",
                "",
                0,
            )
        model_portfolio["holding_scope"] = "per_stock_strategy"
        current_state = _mapping(model_portfolio.get("current_state"))
        current_holdings = current_state.get("holdings")
        risk_exit_signals = model_portfolio.get("risk_exit_signals")
        raw_holdings = list(current_holdings) if isinstance(current_holdings, (list, tuple)) else []
        # 持仓行同样按策略质量过滤（2026-10-09 用户决策，三个列表口径一致）：
        # 弱策略的持仓行隐藏。判定用该目标当前生效候选（与回放所用策略一致）。
        model_portfolio["holdings"] = [
            row
            for row in raw_holdings
            if not _holding_strategy_is_weak(row, entries, objective, summaries)
        ]
        model_portfolio["risk_exit_signals"] = (
            list(risk_exit_signals) if isinstance(risk_exit_signals, (list, tuple)) else []
        )
        states.sort(
            key=lambda row: (
                _status_order(str(row["status"])),
                *_signal_sort_key(row, objective),
            )
        )
        return {
            "mode": "signals",
            "objective": objective,
            "holding_scope": "per_stock_strategy",
            "holding_snapshot_complete": (
                single_symbol is None
                and model_portfolio.get("available") is True
                and not model_portfolio.get("failed_batches")
            ),
            "as_of_date": latest_date.isoformat() if latest_date else None,
            "data_lag": data_lag,
            "signal_target": (
                {"market": single_symbol[0], "code": single_symbol[1]}
                if single_symbol is not None
                else None
            ),
            "market_snapshot": {
                "data_end": market_status.data_end,
                "bar_count": market_status.bar_count,
                "last_online_sync_at": market_status.last_online_sync_at,
            },
            "strategy_snapshot": strategy_snapshot,
            "buy_signals": buy_signals,
            "sell_signals": sell_signals,
            "states": states,
            "failed_symbols": failed,
            "completed_symbols": len(position_refs) - failed,
            "skipped_symbols": 0,
            "total_symbols": len(position_refs),
            "model_portfolio": model_portfolio,
            "signal_job_id": job_id,
        }
