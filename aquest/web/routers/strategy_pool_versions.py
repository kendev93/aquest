"""Strategy-pool detail, version, curve and trade routes."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import APIRouter, HTTPException, Query, Request

from aquest.backtest.performance import PerformanceAnalyzer
from aquest.backtest.trades import count_closed_trades
from aquest.portfolio_backtest.benchmark import curve_return
from aquest.portfolio_backtest.report import _holding_day_stats, _payoff_ratio
from aquest.strategy_pool.tracking_store import PoolTrackingStore

from .strategy_pool_common import (
    CodePath,
    MarketPath,
    VersionIdPath,
    _entry_or_404,
    _market_store,
)

router = APIRouter()


@router.get("/entries/{market}/{code}/detail")
def pool_detail(market: MarketPath, code: CodePath, request: Request) -> dict[str, object]:
    item = _entry_or_404(market, code, request)
    tracks = PoolTrackingStore(_market_store(request))
    return {
        "data": {
            "market": market,
            "code": code,
            "name": item["name"],
            # 版本下拉只要摘要：历史版本会随重研持续累积，全部 candidate_json
            # 一次读出来只为渲染一个下拉框，选中版本再由下面的接口单行取。
            "objectives": {
                goal: tracks.versions(market, code, goal, with_candidate=False)
                for goal in ("annual_return", "sharpe")
            },
            "manual_overrides": item["manual_overrides"],
        }
    }


@router.get("/entries/{market}/{code}/versions/{version_id}")
def pool_version(
    market: MarketPath,
    code: CodePath,
    version_id: VersionIdPath,
    request: Request,
) -> dict[str, object]:
    """选中版本的完整内容（含买卖规则与风控配置）；列表接口不再携带。"""

    _tracks, version = _owned_version(market, code, version_id, request)
    return {"data": version}


def _owned_version(
    market: str, code: str, version_id: str, request: Request
) -> tuple[PoolTrackingStore, dict[str, Any]]:
    tracks = PoolTrackingStore(_market_store(request))
    version = tracks.version(market, code, version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="跟踪版本不存在")
    return tracks, version


#: 详情页收益曲线的快捷区间：研究全区间、策略成立以来，以及最近一年 / 今年 / 两年 / 三年。
PoolCurveRange = Literal["1y", "ytd", "2y", "3y", "all", "created"]
POOL_CURVE_RANGES: tuple[PoolCurveRange, ...] = ("1y", "ytd", "2y", "3y", "all", "created")
POOL_CURVE_RANGE_LABELS = {
    "1y": "最近一年",
    "ytd": "今年以来",
    "2y": "最近两年",
    "3y": "最近三年",
    "all": "全部区间",
    "created": "成立以来",
}


def _range_start(kind: PoolCurveRange, end_day: date, baseline: str) -> str:
    """区间起点；空串表示不裁剪。``created`` 用基线日，其余从终点往前推。"""

    if kind == "all":
        return ""
    if kind == "created":
        return baseline
    if kind == "ytd":
        return date(end_day.year, 1, 1).isoformat()
    years = {"1y": 1, "2y": 2, "3y": 3}[kind]
    try:
        start = end_day.replace(year=end_day.year - years)
    except ValueError:
        # 2 月 29 日推到平年：取 2 月 28 日，别让快捷区间整只失效。
        start = end_day.replace(year=end_day.year - years, day=28)
    return start.isoformat()


#: 出场原因：规则卖出、三条风控线、以及「持有到期」的强平。
_EXIT_REASON_LABELS = {
    "rule": "规则卖出",
    "stop_loss": "止损",
    "take_profit": "止盈",
    "trailing_stop": "移动止盈",
    "max_hold": "持有到期",
}
_EXIT_REASON_ORDER = ("rule", "stop_loss", "take_profit", "trailing_stop", "max_hold")


def _window_analysis(
    points: Sequence[Mapping[str, object]], trades: Sequence[Mapping[str, object]]
) -> dict[str, object]:
    max_losses, max_wins = _trade_streaks(trades)
    concentration, cost_total, cost_share = _concentration_and_cost(trades)
    return {
        "exposure": _exposure(points),
        "max_consecutive_losses": max_losses,
        "max_consecutive_wins": max_wins,
        "top3_profit_share": concentration,
        "cost_total": cost_total,
        "cost_share": cost_share,
        "yearly": _yearly_performance(points),
    }


def _exit_reasons(trades: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """按出场原因汇总窗口内的卖出成交：笔数与累计盈亏（净额，已扣成本）。"""

    buckets: dict[str, dict[str, float | int]] = {}
    for trade in trades:
        if str(trade.get("direction")) != "SELL" or trade.get("rejected"):
            continue
        trigger = str(trade.get("risk_trigger") or "")
        if trigger in {"stop_loss", "take_profit", "trailing_stop"}:
            key = trigger
        elif str(trade.get("reason") or "") == "持有到期":
            key = "max_hold"
        else:
            key = "rule"
        bucket = buckets.setdefault(key, {"trades": 0, "pnl": 0.0})
        bucket["trades"] = int(bucket["trades"]) + 1
        pnl = trade.get("pnl")
        if isinstance(pnl, (int, float)) and not isinstance(pnl, bool):
            bucket["pnl"] = float(bucket["pnl"]) + float(pnl)
    return [
        {
            "key": key,
            "label": _EXIT_REASON_LABELS[key],
            "trades": int(buckets[key]["trades"]),
            "pnl": float(buckets[key]["pnl"]),
        }
        for key in _EXIT_REASON_ORDER
        if key in buckets
    ]


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _exposure(points: Sequence[Mapping[str, object]]) -> float | None:
    """在场时间占比：窗口里有持仓的交易日 ÷ 全部交易日。"""

    days = [point for point in points if _number(point.get("total")) is not None]
    if not days:
        return None
    holding = sum(1 for point in days if (_number(point.get("positions_count")) or 0) > 0)
    return holding / len(days)


def _trade_streaks(trades: Sequence[Mapping[str, object]]) -> tuple[int, int]:
    """最长连亏 / 连盈笔数；被拒的卖单不是成交，按平局处理——不打断也不延续。"""

    max_losses = max_wins = current_losses = current_wins = 0
    for trade in sorted(trades, key=lambda item: str(item.get("date") or "")):
        if str(trade.get("direction")) != "SELL" or trade.get("rejected"):
            continue
        pnl = _number(trade.get("pnl"))
        if pnl is None:
            continue
        if pnl < 0:
            current_losses += 1
            current_wins = 0
        elif pnl > 0:
            current_wins += 1
            current_losses = 0
        else:
            current_losses = current_wins = 0
        max_losses = max(max_losses, current_losses)
        max_wins = max(max_wins, current_wins)
    return max_losses, max_wins


def _concentration_and_cost(
    trades: Sequence[Mapping[str, object]],
) -> tuple[float | None, float, float | None]:
    """前 3 笔盈利占净利润的比例，以及交易成本（佣金+印花税+滑点）占毛利的比例。"""

    wins: list[float] = []
    net_pnl = 0.0
    cost = 0.0
    for trade in trades:
        if trade.get("rejected"):
            continue
        for field in ("commission", "stamp_tax", "slippage"):
            value = _number(trade.get(field))
            if value is not None:
                cost += value
        if str(trade.get("direction")) != "SELL":
            continue
        pnl = _number(trade.get("pnl"))
        if pnl is None:
            continue
        net_pnl += pnl
        if pnl > 0:
            wins.append(pnl)
    top3 = sum(sorted(wins, reverse=True)[:3])
    concentration = top3 / net_pnl if net_pnl > 0 else None
    gross = net_pnl + cost
    return concentration, cost, (cost / gross if gross > 0 else None)


def _yearly_performance(points: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """按自然年切窗口净值：年收益与年内最大回撤；首尾年份按区间实际起止日计算。"""

    by_year: dict[int, list[float]] = {}
    days_by_year: dict[int, list[str]] = {}
    for point in points:
        value = _number(point.get("total"))
        day = str(point.get("date") or "")
        if value is None or len(day) < 10:
            continue
        year = int(day[:4])
        by_year.setdefault(year, []).append(value)
        days_by_year.setdefault(year, []).append(day)
    rows: list[dict[str, object]] = []
    previous_close: float | None = None
    for year in sorted(by_year):
        totals = by_year[year]
        days = days_by_year[year]
        base = previous_close if previous_close is not None else totals[0]
        # 年内回撤从上一年收盘起算：跨年第一天下跌也是这一年的回撤，不能从当年首日重新计峰。
        peak = base
        drawdown = 0.0
        for value in totals:
            peak = max(peak, value)
            drawdown = min(drawdown, value / peak - 1)
        rows.append(
            {
                "year": year,
                "start_date": days[0],
                "end_date": days[-1],
                "total_return": (totals[-1] / base - 1) if base else None,
                "max_drawdown": drawdown,
            }
        )
        previous_close = totals[-1]
    return rows


def _window_stats(points: Sequence[Mapping[str, object]]) -> tuple[float | None, float | None]:
    """窗口收益与最大回撤：都用账户总净值，和曲线同源。"""

    totals: list[float] = []
    for point in points:
        value = point.get("total")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            totals.append(float(value))
    if len(totals) < 2 or not totals[0]:
        return None, None
    peak = totals[0]
    drawdown = 0.0
    for value in totals:
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1)
    return totals[-1] / totals[0] - 1, drawdown


def _curve_window_performance(
    points: Sequence[Mapping[str, object]],
    trades: list[dict[str, Any]],
    all_trades: list[dict[str, Any]],
    start: str,
) -> dict[str, float | None]:
    accepted = [trade for trade in trades if not trade.get("rejected")]
    analyzer = PerformanceAnalyzer(pd.DataFrame(points), pd.DataFrame(accepted))
    performance = {
        key: value if value is not None and math.isfinite(value) else None
        for key, value in analyzer.compute().items()
    }
    if len(points) < 2:
        for key in ("sharpe", "sortino", "calmar", "volatility", "max_dd_duration"):
            performance[key] = None
    performance["payoff_ratio"] = _payoff_ratio(performance)
    if start:
        performance.update(_holding_day_stats(all_trades, start_date=date.fromisoformat(start)))
    closed = count_closed_trades(accepted)
    performance["total_trades"] = float(closed)
    if not closed:
        for key in ("win_rate", "profit_factor", "avg_holding_days"):
            performance[key] = None
    return performance


def _curve_events(trades: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, object]]]:
    """按日期汇总曲线标记所需的成交摘要。"""

    events: dict[str, list[dict[str, object]]] = {}
    for trade in trades:
        events.setdefault(trade["date"], []).append(
            {
                key: trade.get(key)
                for key in ("date", "direction", "price", "size", "pnl", "reason", "signal_date")
            }
        )
    return events


def _sample_curve_points(
    points: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    launch_day: str,
    baseline: float,
) -> list[dict[str, Any]]:
    """按成交日与上线日抽稀净值曲线并附带当日成交标记。"""

    preserve = {0, len(points) - 1}
    event_dates = {t["date"] for t in trades}
    launch_index = next((j for j, p in enumerate(points) if p["date"] >= launch_day), len(points))
    for i, point in enumerate(points):
        if point["date"] in event_dates or abs(i - launch_index) <= 1:
            preserve.add(i)
    step = max(1, len(points) // 240)
    # 曲线标记携带当天成交摘要，不依赖下方交易表的当前页。
    events = _curve_events(trades)
    return [
        dict(
            p,
            return_pct=float(p["total"]) / baseline - 1,
            trade_directions=[trade["direction"] for trade in events.get(p["date"], [])],
            trade_events=events.get(p["date"], []),
        )
        for i, p in enumerate(points)
        if i in preserve or i % step == 0
    ]


def _window_range_rows(
    equity: list[dict[str, Any]],
    *,
    end_day: date,
    baseline_date: str,
    report: Mapping[str, Any],
    summary: Mapping[str, Any],
) -> list[dict[str, object]]:
    """一次算全所有快捷区间的收益与最大回撤。"""

    window_ranges: list[dict[str, object]] = []
    for kind in POOL_CURVE_RANGES:
        window_start = _range_start(kind, end_day, baseline_date)
        window_points = [p for p in equity if p["date"] >= window_start]
        total_return, drawdown = _window_stats(window_points)
        if kind == "created":
            total_return = summary["created_return"]
        elif kind == "all":
            total_return = report["performance"].get("total_return")
        window_ranges.append(
            {
                "key": kind,
                "label": POOL_CURVE_RANGE_LABELS[kind],
                "start_date": window_points[0]["date"] if window_points else None,
                "end_date": window_points[-1]["date"] if window_points else None,
                "total_return": total_return,
                "max_drawdown": drawdown,
            }
        )
    return window_ranges


def _curve_backtest_payload(
    report: Mapping[str, Any],
    *,
    points: list[dict[str, Any]],
    sampled: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    performance: dict[str, Any],
    benchmark_curve: object,
    benchmark_return: float | None,
    excess_return: float | None,
    range_key: PoolCurveRange,
    launch_day: str,
    baseline_date: str,
) -> dict[str, object]:
    """组装曲线接口的 backtest 区块。"""

    return {
        **report,
        "equity_curve": sampled,
        "closed_trades": count_closed_trades(trades),
        "start_date": points[0]["date"] if points else report["start_date"],
        "end_date": points[-1]["date"] if points else report["end_date"],
        # 子区间按窗口给交易日数；全部/成立以来沿用整段报告的根数。
        "bars": len(points) if range_key not in {"all", "created"} else report.get("bars", 0),
        "trades": [],
        "performance": performance,
        "benchmark": (
            {**benchmark_curve, "total_return": benchmark_return}
            if isinstance(benchmark_curve, Mapping)
            else None
        ),
        "benchmark_return": benchmark_return,
        "excess_return": excess_return,
        "launch_date": launch_day,
        "baseline_date": baseline_date,
    }


def _curve_window_metrics(
    report: Mapping[str, Any],
    *,
    range_key: PoolCurveRange,
    start: str,
    points: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    all_trades: list[dict[str, Any]],
    strategy_return: float | None,
    window_drawdown: float | None,
) -> tuple[dict[str, Any], float | None, float | None]:
    """计算同窗口基准收益、超额收益与窗口绩效。"""

    # 基准按**同一窗口**重算：full 是整段研究，created 从账户基线日起算。直接取全段
    # performance.total_return 会把基线日之前的涨跌算进「创建以来」，与策略收益口径不
    # 一致；这两个值此前根本没进 payload，所以详情页的持有基准与超额收益一直是空的。
    benchmark_curve = report.get("benchmark")
    benchmark_return = curve_return(benchmark_curve, start)
    excess_return = (
        float(strategy_return) - benchmark_return
        if isinstance(strategy_return, (int, float)) and benchmark_return is not None
        else None
    )
    performance = (
        dict(report["performance"])
        if range_key == "all"
        else _curve_window_performance(points, trades, all_trades, start)
    )
    performance["total_return"] = strategy_return
    if range_key != "all":
        performance["max_drawdown"] = window_drawdown
    return performance, benchmark_return, excess_return


@router.get("/entries/{market}/{code}/versions/{version_id}/curve")
def pool_curve(
    market: MarketPath,
    code: CodePath,
    version_id: VersionIdPath,
    request: Request,
    range_key: PoolCurveRange = Query("all", alias="range"),
) -> dict[str, object]:
    tracks, version = _owned_version(market, code, version_id, request)
    snapshot = tracks.snapshot(version_id)
    if not snapshot:
        return {"data": {"version": version, "backtest": None}}
    cp = snapshot["checkpoint"]
    summary = snapshot["summary"]
    report = snapshot["report"]
    equity = list(cp["equity"])
    end_day = date.fromisoformat(str(equity[-1]["date"])) if equity else date.today()
    start = _range_start(range_key, end_day, summary["baseline_date"]) if equity else ""
    points = [p for p in equity if p["date"] >= start]
    initial_cash = float(version["candidate"].get("config", {}).get("initial_cash", 1000000))
    # 子区间的分母取窗口第一天的总净值：拿初始资金当分母，曲线一开局就是几倍收益。
    baseline = (
        summary["baseline_equity"]
        if range_key == "created"
        else (float(points[0]["total"]) if range_key != "all" and points else initial_cash)
    )
    all_trades = cp["trades"]
    trades = [t for t in all_trades if t["date"] >= start]
    launch_day = (
        datetime.fromisoformat(version["created_at"])
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .date()
        .isoformat()
    )
    sampled = _sample_curve_points(points, trades, launch_day, baseline)
    strategy_return, window_drawdown = _window_stats(points)
    if range_key == "created":
        strategy_return = summary["created_return"]
    elif range_key == "all":
        strategy_return = report["performance"].get("total_return")
    # 六个快捷区间的收益与回撤一次算全：下面这张表要让用户一眼横向比较，点按钮时不再请求。
    window_ranges = _window_range_rows(
        equity,
        end_day=end_day,
        baseline_date=summary["baseline_date"],
        report=report,
        summary=summary,
    )
    performance, benchmark_return, excess_return = _curve_window_metrics(
        report,
        range_key=range_key,
        start=start,
        points=points,
        trades=trades,
        all_trades=all_trades,
        strategy_return=strategy_return,
        window_drawdown=window_drawdown,
    )
    return {
        "data": {
            "version": version,
            "summary": summary,
            "ranges": window_ranges,
            "exits": _exit_reasons(trades),
            "analysis": _window_analysis(points, trades),
            "backtest": _curve_backtest_payload(
                report,
                points=points,
                sampled=sampled,
                trades=trades,
                performance=performance,
                benchmark_curve=report.get("benchmark"),
                benchmark_return=benchmark_return,
                excess_return=excess_return,
                range_key=range_key,
                launch_day=launch_day,
                baseline_date=summary["baseline_date"],
            ),
        }
    }


@router.get("/entries/{market}/{code}/versions/{version_id}/trades")
def pool_trades(
    market: MarketPath,
    code: CodePath,
    version_id: VersionIdPath,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    range_key: PoolCurveRange = Query("all", alias="range"),
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, object]:
    tracks, version = _owned_version(market, code, version_id, request)
    snapshot = tracks.snapshot(version_id)
    trades = snapshot["checkpoint"]["trades"] if snapshot else []
    if snapshot:
        # 成交明细跟着曲线同一个区间走：看「最近一年」时，表里就不该出现更早的成交。
        equity = snapshot["checkpoint"]["equity"]
        end_day = date.fromisoformat(str(equity[-1]["date"])) if equity else date.today()
        start = _range_start(range_key, end_day, snapshot["summary"]["baseline_date"])
        if start:
            trades = [t for t in trades if t["date"] >= start]
    if order == "desc":
        # 默认最近成交在前：详情里要看的是刚发生的买卖，不是 2015 年的第一笔。
        # 排序是稳定的，同一天的买入仍然排在卖出前面。分页按 offset 切片，
        # 所以翻转必须在这里做——前端反转 items 只会把第 2 页变成次旧的 50 笔。
        trades = sorted(trades, key=lambda trade: str(trade["date"]), reverse=True)
    return {"data": {"items": trades[offset : offset + limit], "total": len(trades)}}
