"""Project a tracked version into signal, holding and status rows."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from aquest.market_data.risk_warning import is_risk_warning_name

from .quality import fresh_quality_inputs, weak_strategy_reasons


def _tracking_buy_allowed(
    row: Mapping[str, Any],
    summary: Mapping[str, Any],
    *,
    fresh: bool,
    weak_reasons: Sequence[str],
    exclude_st: bool,
) -> bool:
    """买入信号需同时满足新鲜度、规则、阻断、质量与 ST 过滤。"""

    return (
        fresh
        and summary["signal_buy"]
        and not summary.get("buy_blocked_reason")
        and not weak_reasons
        and not (exclude_st and is_risk_warning_name(row["name"]))
    )


def _project_buy_signal(
    row: Mapping[str, Any],
    summary: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """组装买入信号行：叠加全区间指标、上线后收益与持仓收益。"""

    # 信号榜按全区间指标排序，与上线后收益榜的窗口不同。
    full_period = summary.get("full_period")
    if not isinstance(full_period, Mapping):
        metrics = candidate.get("metrics") or {}
        full_period = metrics.get("full_period") or {}
    post_return = summary.get("post_launch_return")
    if summary.get("has_post_launch_data") is False:
        post_return = None
    benchmark = summary.get("post_launch_benchmark_return")
    held: Mapping[str, Any] = next(iter(summary["holding"]), {})
    return {
        **row,
        "signal_type": "buy",
        "postLaunchReturn": post_return,
        "benchmark": benchmark,
        "excess": post_return - benchmark
        if isinstance(post_return, (int, float)) and isinstance(benchmark, (int, float))
        else None,
        "holdingReturn": held.get("unrealized_pnl_pct"),
        "createdReturn": summary.get("created_return"),
        "days": summary.get("post_launch_days"),
        **{
            key: full_period.get(key)
            for key in ("annual_return", "sharpe", "win_rate", "payoff_ratio")
        },
    }


def _project_holding(
    h: Mapping[str, Any],
    summary: Mapping[str, Any],
    *,
    fresh: bool,
) -> dict[str, Any]:
    """组装持仓行并按新鲜度标记状态、映射未实现盈亏字段。"""

    holding = {**h, "status": "held"}
    # 没参与本批回放的版本，快照可能停在更早的交易日（停牌、数据延迟、
    # 当日失败）。直接丢弃会让模型组合在增量作业里几乎变空，所以保留但
    # 标出来：前端不该把「昨天已平仓」当成当日持仓。风险退出信号走的是
    # 另一条路（下面 ``if fresh``），两处口径至此一致。
    if not fresh:
        holding["status"] = "held_stale"
        holding["as_of_date"] = summary["as_of_date"]
    # account_summary 已补算 unrealized_pnl_pct，这里映射为前端读取的
    # holding_return_pct（与信号扫描路径 service._scan_signals 口径一致）
    pnl = h.get("unrealized_pnl_pct")
    if isinstance(pnl, (int, float)) and math.isfinite(pnl):
        holding["holding_return_pct"] = float(pnl)
    return holding


def project_tracking_result(
    result: dict[str, Any],
    v: Mapping[str, Any],
    summary: Mapping[str, Any],
    *,
    as_of_date: str | None,
    names: Mapping[tuple[str, str], str],
    benchmarks: Mapping[tuple[str, str], float | None],
    research_ends: Mapping[tuple[str, str], date | None],
    exclude_st: bool,
) -> None:
    result["as_of_date"] = as_of_date or summary["as_of_date"]
    row = dict(
        market=v["market"],
        code=v["code"],
        symbol=f"{v['market']}{v['code']}",
        name=names.get((v["market"], v["code"]), ""),
        candidate_id=v["candidate"].get("candidate_id"),
        tracking_version_id=v["version_id"],
        as_of_date=summary["as_of_date"],
        status="held" if summary["holding"] else "flat",
    )
    fresh = not as_of_date or as_of_date == summary["as_of_date"]
    # 买入信号有四层含义，这里取它们的交集：
    # 1. ``fresh``——快照停在最新交易日，不是停牌/失败留下的旧状态；
    # 2. ``signal_buy``——买入规则当日成立（规则事实）；
    # 3. 没有 ``buy_blocked_reason``——执行层没有否决它。风控冷却期内的标的
    #    规则可以成立，但选股与买入两层都会跳过，注定不成交，展示成买入信号
    #    会误导（2026-10-08 用户澄清）。已持仓标的没有阻断原因，因此「持仓中
    #    继续触发买入」照常显示。
    # 4. 策略质量过关（2026-10-09 用户决策）——全区间样本不足或跑输基准的
    #    策略，三个信号列表都不展示，状态退回 held/flat。判定用该版本自带
    #    候选指标（sync_entry 与条目保持同步）+ 条目级基准，与信号扫描路径
    #    （service._scan_signals）共用 quality 模块，口径必须一致。
    symbol_key = (str(v["market"]), str(v["code"]))
    weak_metrics, weak_benchmark = fresh_quality_inputs(
        summary,
        v["candidate"] if isinstance(v["candidate"], Mapping) else None,
        fallback_benchmark=benchmarks.get(symbol_key),
        research_end=research_ends.get(symbol_key),
    )
    weak_reasons = weak_strategy_reasons(weak_metrics, weak_benchmark)
    buy = _tracking_buy_allowed(
        row, summary, fresh=fresh, weak_reasons=weak_reasons, exclude_st=exclude_st
    )
    sell = fresh and summary["signal_sell"] and not weak_reasons
    # 状态列同样只认可执行的买入：被冷却期挡掉的行退回 held/flat，不再标 buy。
    # 持仓事实由另外两层表达：今日持仓中面板、条目表的「持仓中」徽章
    # （entryIsHeld，来自回放的日终持仓）；买入面板的行自带「当前持仓收益」，
    # 持仓上下文在信号行内即可见。状态列按规则事实取优先级，held/flat 只在
    # 没有规则触发时兜底。
    row["status"] = (
        "buy_sell" if buy and sell else "buy" if buy else "sell" if sell else row["status"]
    )
    result["states"].append(row)
    if buy:
        result["buy_signals"].append(_project_buy_signal(row, summary, v["candidate"]))
    if sell:
        result["sell_signals"].append({**row, "signal_type": "sell"})
    for h in summary["holding"]:
        if weak_reasons:
            # 弱策略的持仓行同样隐藏（三个列表口径一致，2026-10-09 用户决策）。
            continue
        result["model_portfolio"]["holdings"].append(_project_holding(h, summary, fresh=fresh))
    if fresh:
        result["model_portfolio"]["risk_exit_signals"].extend(
            t
            for t in summary.get("risk_exits", [])
            if t["date"] == summary["as_of_date"] and t.get("risk_trigger")
        )
