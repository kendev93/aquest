"""Report assembly and portfolio-level metrics."""

from __future__ import annotations

import hashlib
from collections import deque
from collections.abc import Mapping, Sequence
from datetime import date
from typing import cast

import numpy as np
import pandas as pd

from aquest.backtest.performance import PerformanceAnalyzer

from .benchmark import equal_weight_buy_hold
from .context import _ResolvedRefs, _StockSeries
from .models import PortfolioBacktestConfig, PortfolioBacktestReport, PortfolioJsonValue
from .risk import _risk_controls
from .state import _PortfolioServiceState

PERFORMANCE_KEYS = (
    "total_return",
    "annual_return",
    "sharpe",
    "sortino",
    "calmar",
    "max_drawdown",
    "max_dd_duration",
    "total_trades",
    "win_rate",
    "win_trades",
    "lose_trades",
    "rejected_trades",
    "profit_factor",
    "avg_win",
    "avg_loss",
    "max_win",
    "max_loss",
    "avg_holding_days",
    "avg_holding_calendar_days",
    "avg_holding_trading_days",
    "volatility",
)
TRADE_ACTIVITY_KEYS = (
    "executed_buy_orders",
    "executed_sell_orders",
    "rejected_buy_orders",
    "rejected_sell_orders",
    "buy_turnover",
    "sell_turnover",
    "buy_transaction_costs",
    "sell_transaction_costs",
)
SEARCH_SUMMARY_PERFORMANCE_KEYS = (
    *PERFORMANCE_KEYS,
    "payoff_ratio",
    "turnover",
    *TRADE_ACTIVITY_KEYS,
)


class PortfolioReportMixin(_PortfolioServiceState):
    """Turn simulation rows into the public immutable portfolio report."""

    @staticmethod
    def _build_search_summary(
        config: PortfolioBacktestConfig,
        simulation: Mapping[str, object],
        data_fingerprint: str,
    ) -> dict[str, object]:
        """Calculate only the metrics consumed by candidate search.

        Candidate evaluations do not need the public report's full equity,
        holdings, benchmark, and diagnostic tables. Keep the canonical
        PerformanceAnalyzer formulas while constructing only its minimal input
        columns; the normal backtest still uses ``_build_report`` unchanged.
        """

        trades = cast(list[dict[str, PortfolioJsonValue]], simulation["trades"])
        # 内核的 lightweight 形态直接给净值 total 数组；其余调用方（含退回 Python
        # 实现的路径）仍是逐 bar 明细，两条都收成同一列，数值逐点一致。
        totals = simulation.get("equity_totals")
        if totals is None:
            equity = cast(list[dict[str, PortfolioJsonValue]], simulation["equity"])
            totals = [float(cast(float, row["total"])) for row in equity]
        equity_frame = pd.DataFrame({"total": totals})
        trade_frame = pd.DataFrame(
            [
                {
                    "datetime": (_date_int(str(trade["date"])) if trade.get("date") else None),
                    "market": trade.get("market"),
                    "code": trade.get("code"),
                    "direction": trade.get("direction"),
                    "size": trade.get("size"),
                    "pnl": trade.get("pnl"),
                    "cost_basis": trade.get("cost_basis"),
                    "rejected": trade.get("rejected", False),
                }
                for trade in trades
            ],
            columns=[
                "datetime",
                "market",
                "code",
                "direction",
                "size",
                "pnl",
                "cost_basis",
                "rejected",
            ],
        )
        raw_performance = PerformanceAnalyzer(equity_frame, trade_frame).compute()
        performance: dict[str, float | None] = {
            key: _finite_number(raw_performance.get(key)) for key in PERFORMANCE_KEYS
        }
        performance["payoff_ratio"] = _payoff_ratio(performance)
        performance.update(_trade_activity_metrics(trades, config.initial_cash))
        turnover = _portfolio_turnover(trades, config.initial_cash)
        performance["turnover"] = turnover
        return {
            "performance": performance,
            "data_fingerprint": data_fingerprint,
            "turnover": turnover,
            "trades": trades,
            "diagnostic": simulation.get("diagnostic"),
        }

    @staticmethod
    def _search_summary_from_report(report: PortfolioBacktestReport) -> dict[str, object]:
        """Project an empty edge-case report onto the candidate-search contract."""

        return {
            "performance": {
                key: report.performance.get(key) for key in SEARCH_SUMMARY_PERFORMANCE_KEYS
            },
            "data_fingerprint": report.data_fingerprint,
            "turnover": report.performance.get("turnover", 0.0),
            "trades": report.trades,
            "diagnostic": report.diagnostic,
        }

    @staticmethod
    def _report_trade_frame(
        trades: list[dict[str, PortfolioJsonValue]],
    ) -> pd.DataFrame:
        """把模拟成交记录转换为绩效分析用 DataFrame。"""

        return pd.DataFrame(
            [
                {
                    "datetime": _date_int(cast(str, trade["date"])),
                    "market": trade.get("market"),
                    "code": trade.get("code"),
                    "direction": trade["direction"],
                    "size": trade["size"],
                    "price": trade["price"],
                    "commission": float(cast(float, trade["commission"]))
                    + float(cast(float, trade["stamp_tax"])),
                    "slippage": trade["slippage"],
                    "pnl": trade["pnl"],
                    "cost_basis": trade["cost_basis"],
                    "rejected": trade["rejected"],
                }
                for trade in trades
            ],
            columns=[
                "datetime",
                "market",
                "code",
                "direction",
                "size",
                "price",
                "commission",
                "slippage",
                "pnl",
                "cost_basis",
                "rejected",
            ],
        )

    @staticmethod
    def _report_performance(
        equity_frame: pd.DataFrame,
        trade_frame: pd.DataFrame,
        trades: list[dict[str, PortfolioJsonValue]],
        simulation: Mapping[str, object],
        config: PortfolioBacktestConfig,
    ) -> tuple[dict[str, float | None], str | None]:
        """计算绩效指标与诊断文案。"""

        if equity_frame.empty:
            return {}, "没有可用于回测的组合净值数据"
        analyzer = PerformanceAnalyzer(equity_frame, trade_frame)
        performance = {name: _finite_number(value) for name, value in analyzer.compute().items()}
        performance["payoff_ratio"] = _payoff_ratio(performance)
        performance.update(_holding_day_stats(trades))
        performance["turnover"] = _portfolio_turnover(trades, config.initial_cash)
        performance.update(_trade_activity_metrics(trades, config.initial_cash))
        simulation_diagnostic = simulation.get("diagnostic")
        diagnostic = (
            str(simulation_diagnostic)
            if isinstance(simulation_diagnostic, str) and simulation_diagnostic
            else analyzer.diagnostic
        )
        return performance, diagnostic

    @staticmethod
    def _serialize_equity(
        equity: list[dict[str, PortfolioJsonValue]],
        equity_frame: pd.DataFrame,
    ) -> tuple[Mapping[str, PortfolioJsonValue], ...]:
        """给净值序列补充回撤列并转为不可变元组。"""

        peak = equity_frame["total"].cummax()
        equity_frame["drawdown"] = peak - equity_frame["total"]
        equity_frame["drawdown_pct"] = np.divide(
            equity_frame["drawdown"],
            peak,
            out=np.zeros(len(equity_frame), dtype=float),
            where=peak.to_numpy() != 0,
        )
        return tuple(
            {
                **record,
                "drawdown": float(equity_frame.iloc[index]["drawdown"]),
                "drawdown_pct": float(equity_frame.iloc[index]["drawdown_pct"]),
            }
            for index, record in enumerate(equity)
        )

    def _build_report(
        self,
        config: PortfolioBacktestConfig,
        dates: list[int],
        total_candidates: int,
        processed: int,
        skipped: int,
        failure_reasons: Mapping[str, int],
        simulation: Mapping[str, object],
        data_fingerprint: str = "",
        resolved: _ResolvedRefs | None = None,
        benchmark_contexts: Sequence[_StockSeries] | None = None,
        *,
        include_history: bool = True,
    ) -> PortfolioBacktestReport:
        equity = cast(list[dict[str, PortfolioJsonValue]], simulation["equity"])
        trades = cast(list[dict[str, PortfolioJsonValue]], simulation["trades"])
        states = cast(list[dict[str, PortfolioJsonValue]], simulation["states"])
        ranking_events = cast(list[dict[str, PortfolioJsonValue]], simulation["ranking_events"])
        equity_frame = pd.DataFrame(equity)
        trade_frame = self._report_trade_frame(trades)
        performance, diagnostic = self._report_performance(
            equity_frame, trade_frame, trades, simulation, config
        )
        serialized_equity: tuple[Mapping[str, PortfolioJsonValue], ...] = ()
        if include_history and equity:
            serialized_equity = self._serialize_equity(equity, equity_frame)
        return PortfolioBacktestReport(
            universe=config.universe,
            total_candidates=total_candidates,
            processed=processed,
            skipped=skipped,
            errors=sum(failure_reasons.values()),
            bars=len(dates),
            start_date=_date_text(dates[0]),
            end_date=_date_text(dates[-1]),
            max_positions=config.max_positions,
            ranking_value=None if config.single_security_mode else config.ranking_value,
            rank_order=None if config.single_security_mode else config.rank_order,
            fitness_rank_weight=config.fitness_rank_weight,
            fitness_min_trades=config.fitness_min_trades,
            fitness_max_drawdown=config.fitness_max_drawdown,
            performance=performance,
            equity_curve=serialized_equity,
            trades=tuple(trades) if include_history else (),
            states=tuple(states) if include_history else (),
            ranking_events=tuple(ranking_events) if include_history else (),
            failure_reasons=failure_reasons,
            diagnostic=diagnostic,
            data_fingerprint=data_fingerprint,
            risk_controls=_risk_controls(config),
            missing_codes=resolved.missing if resolved is not None else (),
            filtered_codes=resolved.filtered if resolved is not None else (),
            excluded_st_codes=resolved.excluded_st if resolved is not None else (),
            excluded_st_count=len(resolved.excluded_st) if resolved is not None else 0,
            benchmark=_benchmark_block(benchmark_contexts, dates, config),
            next_plan=_next_plan_block(simulation),
            today_candidates=cast(
                Mapping[str, PortfolioJsonValue],
                simulation.get(
                    "today_candidates",
                    {"as_of": _date_text(dates[-1]) if dates else None, "total": 0, "rows": []},
                ),
            ),
            current_state=(
                cast(Mapping[str, PortfolioJsonValue], simulation["current_state"])
                if isinstance(simulation.get("current_state"), Mapping)
                else None
            ),
            single_security_mode=config.single_security_mode,
        )

    @staticmethod
    def _empty_report(
        config: PortfolioBacktestConfig,
        total_candidates: int,
        failure_reasons: Mapping[str, int],
        resolved: _ResolvedRefs | None = None,
    ) -> PortfolioBacktestReport:
        return PortfolioBacktestReport(
            universe=config.universe,
            total_candidates=total_candidates,
            processed=0,
            skipped=total_candidates,
            errors=sum(failure_reasons.values()),
            bars=0,
            start_date=config.start_date.isoformat() if config.start_date else "",
            end_date=config.end_date.isoformat() if config.end_date else "",
            max_positions=config.max_positions,
            ranking_value=None if config.single_security_mode else config.ranking_value,
            rank_order=None if config.single_security_mode else config.rank_order,
            fitness_rank_weight=config.fitness_rank_weight,
            fitness_min_trades=config.fitness_min_trades,
            fitness_max_drawdown=config.fitness_max_drawdown,
            performance={},
            equity_curve=(),
            trades=(),
            states=(),
            ranking_events=(),
            failure_reasons=failure_reasons,
            diagnostic="没有可用于回测的股票数据",
            risk_controls=_risk_controls(config),
            missing_codes=resolved.missing if resolved is not None else (),
            filtered_codes=resolved.filtered if resolved is not None else (),
            excluded_st_codes=resolved.excluded_st if resolved is not None else (),
            excluded_st_count=len(resolved.excluded_st) if resolved is not None else 0,
            today_candidates={
                "as_of": config.end_date.isoformat() if config.end_date else None,
                "ranking_value": None if config.single_security_mode else config.ranking_value,
                "total": 0,
                "rows": [],
            },
            single_security_mode=config.single_security_mode,
        )


def _next_plan_block(
    simulation: Mapping[str, object],
) -> dict[str, PortfolioJsonValue]:
    """把模拟收尾时排定的明日计划透传出来。没有就给空，不算错误。"""

    plan = simulation.get("next_plan")
    if not isinstance(plan, Mapping):
        return {}
    return {str(key): value for key, value in plan.items()}


def _benchmark_block(
    contexts: Sequence[_StockSeries] | None,
    dates: list[int],
    config: PortfolioBacktestConfig,
) -> dict[str, object] | None:
    """基准对照。算不出来就返回 None，报告其余部分照常。"""

    if not contexts:
        return None
    curve = equal_weight_buy_hold(contexts, dates, config.initial_cash)
    return curve.to_dict() if curve is not None else None


def _date_text(value: int) -> str:
    """YYYYMMDD 整数转 ISO 文本，与内核的 `_fast_date_text` 逐字符一致。

    原来每次调用要走两趟 pandas（解析再格式化），而明细路径每根 bar、每笔成交
    都调它——实测占掉最终重放阶段三成时间（182,841 次调用 19.5 秒）。
    """

    text = str(value)
    return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def _portfolio_fingerprint(contexts: list[_StockSeries]) -> str:
    digest = hashlib.sha256()
    for context in sorted(contexts, key=lambda item: item.symbol):
        digest.update(f"{context.symbol}:{context.data_fingerprint}\n".encode("ascii"))
    return digest.hexdigest()


def _portfolio_turnover(
    trades: Sequence[Mapping[str, PortfolioJsonValue]], initial_cash: float
) -> float:
    if initial_cash <= 0:
        return 0.0
    total_notional = sum(
        float(cast(float, trade.get("size", 0))) * float(cast(float, trade.get("price", 0)))
        for trade in trades
    )
    return total_notional / initial_cash


def _payoff_ratio(performance: Mapping[str, float | None]) -> float | None:
    """Average winning return divided by the absolute average losing return."""

    average_win = performance.get("avg_win")
    average_loss = performance.get("avg_loss")
    if (
        average_win is None
        or average_loss is None
        or not np.isfinite(average_win)
        or not np.isfinite(average_loss)
        or average_loss >= 0
    ):
        return None
    return average_win / abs(average_loss)


def _trade_activity_metrics(
    trades: Sequence[Mapping[str, PortfolioJsonValue]],
    initial_cash: float,
) -> dict[str, float]:
    """Expose executed order counts, side turnover, and explicit trading costs."""

    result = {
        "executed_buy_orders": 0.0,
        "executed_sell_orders": 0.0,
        "rejected_buy_orders": 0.0,
        "rejected_sell_orders": 0.0,
        "buy_turnover": 0.0,
        "sell_turnover": 0.0,
        "buy_transaction_costs": 0.0,
        "sell_transaction_costs": 0.0,
    }
    notionals = {"BUY": 0.0, "SELL": 0.0}
    for trade in trades:
        direction = trade.get("direction")
        if direction not in {"BUY", "SELL"}:
            continue
        side = "buy" if direction == "BUY" else "sell"
        rejected = bool(trade.get("rejected", False))
        if rejected:
            result[f"rejected_{side}_orders"] += 1.0
            continue
        result[f"executed_{side}_orders"] += 1.0
        size = _safe_float(trade.get("size"))
        price = _safe_float(trade.get("price"))
        notionals[direction] += size * price
        result[f"{side}_transaction_costs"] += sum(
            _safe_float(trade.get(key)) for key in ("commission", "stamp_tax", "slippage")
        )
    if initial_cash > 0:
        result["buy_turnover"] = notionals["BUY"] / initial_cash
        result["sell_turnover"] = notionals["SELL"] / initial_cash
    return result


def _safe_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(cast(float, value))
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if np.isfinite(number) else 0.0


def _date_int(value: str) -> int:
    return int(value.replace("-", ""))


def _finite_number(value: object) -> float | None:
    if value is None:
        return None
    number = float(cast(float, value))
    return number if np.isfinite(number) else None


def _holding_day_stats(
    trades: list[dict[str, PortfolioJsonValue]], *, start_date: date | None = None
) -> dict[str, float]:
    """Pair buys and sells with FIFO queues kept separately for each stock.

    天数按**自然日**计算（卖出日减买入日），不是交易日。

    均值的诊断价值有限：一笔拿几百天的仓位就能把均值拉高一大截，看不出长仓
    到底是"赢家在跑"还是"亏损票被套住"。这两种情形的处理方向完全相反 ——
    前者不该动，后者该收紧左侧出口。所以同时给出按盈亏拆分的结果和最长单笔，
    用来定位长仓集中在哪一侧。
    """

    buy_queues: dict[str, deque[tuple[date, float]]] = {}
    total_days = 0.0
    total_size = 0.0
    win_days = 0.0
    win_size = 0.0
    loss_days = 0.0
    loss_size = 0.0
    longest = 0.0
    for trade in trades:
        if bool(trade.get("rejected", False)):
            continue
        try:
            timestamp = pd.Timestamp(trade["date"])
            if pd.isna(timestamp):
                continue
            trade_date = timestamp.date()
            size = float(cast(float, trade["size"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if size <= 0:
            continue
        symbol = f"{trade.get('market', '')}{trade.get('code', '')}"
        queue = buy_queues.setdefault(symbol, deque())
        if trade.get("direction") == "BUY":
            queue.append((trade_date, size))
            continue
        if trade.get("direction") != "SELL":
            continue
        trade_pnl = float(cast(float, trade.get("pnl", 0.0)) or 0.0)
        remaining = size
        while remaining > 0 and queue:
            buy_date, buy_size = queue[0]
            consumed = min(remaining, buy_size)
            if start_date is None or trade_date >= start_date:
                days = max((trade_date - buy_date).days, 0)
                # 一笔卖出可能吃掉多笔买入，按吃掉的数量把整笔 pnl 摊到每一段持仓上。
                shared_pnl = trade_pnl * (consumed / size) if size else 0.0
                total_days += days * consumed
                total_size += consumed
                longest = max(longest, days)
                if shared_pnl > 0:
                    win_days += days * consumed
                    win_size += consumed
                elif shared_pnl < 0:
                    loss_days += days * consumed
                    loss_size += consumed
            remaining -= consumed
            buy_size -= consumed
            if buy_size <= 0:
                queue.popleft()
            else:
                queue[0] = (buy_date, buy_size)
    return {
        "avg_holding_days": total_days / total_size if total_size else 0.0,
        "win_holding_days": win_days / win_size if win_size else 0.0,
        "loss_holding_days": loss_days / loss_size if loss_size else 0.0,
        "max_holding_days": longest,
    }


__all__ = ["PortfolioReportMixin"]
