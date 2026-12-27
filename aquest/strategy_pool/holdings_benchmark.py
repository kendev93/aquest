"""榜单模拟盘的第二条参考线：策略池「持仓中」全集的等权净值。

成员口径：与模拟盘同一 objective 的持仓中名单，按**当日快照**变化，不用最新
名单回填历史。新归档随信号一起存了当日收盘持仓，直接按日取用；早于该字段的
旧归档用每日买入 / 离场名单逐日反推：成员变化只发生在买卖次日开盘，
所以 当日收盘持仓 = 次日收盘持仓 − 次日买入 + 次日离场。

收益按复权开盘和收盘价计算：昨收持仓承担隔夜涨跌，开盘后按当日持仓名单
重新等权，不计费用。它回答「榜单前几相对系统平均持仓有没有超额」，不是
跑赢大盘的证明。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, cast

import numpy as np
import pandas as pd

from aquest.market_data.models import InstrumentRef, MarketCode
from aquest.market_data.store import MarketDataStore
from aquest.stock_groups.performance import (
    actions_by_key,
    adjust_closes_for_dividends,
    pivot_closes,
)

#: 日再平衡的等权持仓线；图例与悬浮说明都用这一句。
HOLDINGS_BENCHMARK_LABEL = "持仓等权 · 开盘再平衡"


def _benchmark_days(
    equity_dates: Sequence[str],
    start_date: str | None,
) -> tuple[list[date], date | None] | None:
    """归一化净值日期并在需要时补上信号日期初点。"""

    days = [date.fromisoformat(text) for text in equity_dates]
    if not days:
        return None
    base = date.fromisoformat(start_date) if start_date else None
    if base is not None and base < days[0]:
        days.insert(0, base)
    if len(days) < 2:
        return None
    return days, base


def _benchmark_instrument_refs(
    history: Mapping[str, set[str]],
) -> list[InstrumentRef] | None:
    """按成员历史汇总需要读取行情的标的引用。"""

    instruments = sorted({key for holding in history.values() for key in holding})
    if not instruments:
        return None
    return [
        InstrumentRef(
            market=cast(MarketCode, key.split(":", 1)[0]),
            code=key.split(":", 1)[1],
            instrument_type="stock",
        )
        for key in instruments
    ]


def _benchmark_series(
    days: list[date],
    history: Mapping[str, set[str]],
    closes: pd.DataFrame,
    opens: pd.DataFrame,
) -> tuple[list[date], list[float]] | None:
    """按日推进持仓等权净值，返回日期与净值序列。"""

    totals = [1.0]
    series = [days[0]]
    value = 1.0
    weights: pd.Series[float] | None = None
    for previous, current in zip(days, days[1:], strict=False):
        before, after = _day_key(previous), _day_key(current)
        holding = history.get(previous.isoformat())
        if holding is None or before not in closes.index or after not in closes.index:
            break
        if weights is None:
            weights = _equal_weights(holding)
        overnight = _price_ratios(closes.loc[before], opens.loc[after], weights.index)
        at_open = 1.0 + float(((overnight - 1.0) * weights).sum())

        # 完整快照表示开盘换仓后的成员。末端尚无快照时沿用上次成员。
        members_at_open = history.get(current.isoformat(), holding)
        open_weights = _equal_weights(members_at_open)
        intraday = _price_ratios(opens.loc[after], closes.loc[after], open_weights.index)
        closing_weights = open_weights * intraday
        at_close = 1.0 + float((closing_weights - open_weights).sum())
        value *= at_open * at_close
        weights = closing_weights / at_close
        series.append(current)
        totals.append(value)
    if len(series) < 2:
        return None
    return series, totals


def holdings_benchmark(
    store: MarketDataStore,
    *,
    objective: str,
    equity_dates: Sequence[str],
    start_date: str | None = None,
) -> dict[str, object] | None:
    """按模拟盘的净值日期返回持仓等权曲线；推不出成员时返回 None。

    ``start_date`` 是首批信号日：给曲线补一个信号日收盘的期初点，
    首个交易日的收益才能和模拟盘按同一窗口比较。
    """

    normalized = _benchmark_days(equity_dates, start_date)
    if normalized is None:
        return None
    days, base = normalized
    anchor = _latest_holdings(store, objective)
    if anchor is None:
        return None
    anchor_day, members = anchor
    history = _membership_history(store, objective, anchor_day, members, earliest=days[0])
    history.setdefault(anchor_day.isoformat(), members)
    if base is not None and days[0] == base and base.isoformat() not in history:
        # 期初那天没有归档就退回从第一个净值日起算，别整条基准一起丢掉。
        days = days[1:]
        if len(days) < 2:
            return None
    refs = _benchmark_instrument_refs(history)
    if refs is None:
        return None
    bars = store.read_close_matrix(refs, start_date=days[0], end_date=days[-1], include_open=True)
    if bars.empty:
        return None
    adjusted = adjust_closes_for_dividends(bars, actions_by_key(store, bars))
    closes = pivot_closes(adjusted).ffill()
    opens = pivot_closes(adjusted.drop(columns="close").rename(columns={"open": "close"}))
    # 停牌时以前收盘估值。没有任何历史价的标的暂留在现金中。
    opens = opens.where(np.isfinite(opens) & (opens > 0)).combine_first(closes.shift())
    computed = _benchmark_series(days, history, closes, opens)
    if computed is None:
        return None
    series, totals = computed
    return {
        "label": HOLDINGS_BENCHMARK_LABEL,
        "dates": [day.isoformat() for day in series],
        "totals": totals,
    }


def _latest_holdings(
    store: MarketDataStore,
    objective: str,
) -> tuple[date, set[str]] | None:
    """最近一日的持仓快照：优先用归档里随信号一起存下的名单。

    早期归档没有 ``holdings`` 字段，才退回最近一次完整扫描的
    ``model_portfolio``；扫描结果有几 MB，放在列表读取路径上太慢。
    """

    with store.state_read_session() as connection:
        row = connection.execute(
            """
            SELECT trade_date, entries_json, source_job FROM pool_simulation_signals
            WHERE objective = ?
            ORDER BY trade_date DESC LIMIT 1
            """,
            [objective],
        ).fetchone()
    if row is not None:
        try:
            day = row[0] if isinstance(row[0], date) else date.fromisoformat(str(row[0])[:10])
            entries = json.loads(row[1]) if row[1] else None
        except (TypeError, ValueError):
            day, entries = None, None
        members = _stored_members(entries) if isinstance(entries, Mapping) else None
        if members is not None and day is not None:
            return day, members
        if isinstance(row[2], str):
            # 旧归档没有持仓字段，但记着产生它的任务：按主键取结果，别再扫全表。
            found = _holdings_from_job(store, row[2], objective)
            if found is not None:
                return found
    return _latest_job_holdings(store, objective)


def _holdings_from_job(
    store: MarketDataStore,
    job_id: str,
    objective: str,
) -> tuple[date, set[str]] | None:
    with store.state_read_session() as connection:
        row = connection.execute(
            "SELECT result_json FROM strategy_jobs WHERE job_id = ?", [job_id]
        ).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        result = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return _holdings_from_result(result, objective)


def _latest_job_holdings(
    store: MarketDataStore,
    objective: str,
) -> tuple[date, set[str]] | None:
    """旧口径兜底：最近一次完整信号扫描里的持仓中名单。"""

    with store.state_read_session() as connection:
        found = connection.execute(
            """
            SELECT job_id FROM strategy_jobs
            WHERE operation = 'market_strategy_pool_tracking'
              AND status = 'completed' AND result_json IS NOT NULL
              AND json_extract_string(request_json, '$.payload.mode') = 'signals'
              AND json_extract_string(request_json, '$.payload.market') IS NULL
            ORDER BY updated_at DESC LIMIT 1
            """
        ).fetchone()
        if found is None:
            return None
        row = connection.execute(
            "SELECT result_json FROM strategy_jobs WHERE job_id = ?", [found[0]]
        ).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        result = json.loads(row[0])
    except (TypeError, ValueError):
        return None
    return _holdings_from_result(result, objective)


def _holdings_from_result(
    result: object,
    objective: str,
) -> tuple[date, set[str]] | None:
    if not isinstance(result, Mapping):
        return None
    boards = result.get("results_by_objective")
    board = boards.get(objective) if isinstance(boards, Mapping) else None
    if not isinstance(board, Mapping):
        return None
    model = board.get("model_portfolio")
    if not isinstance(model, Mapping) or model.get("available") is False:
        return None
    holdings = model.get("holdings")
    as_of = board.get("as_of_date") or result.get("as_of_date")
    if not isinstance(holdings, list) or not isinstance(as_of, str):
        return None
    try:
        anchor_day = date.fromisoformat(as_of)
    except ValueError:
        return None
    members = {key for row in holdings if isinstance(row, Mapping) and (key := _member_key(row))}
    return anchor_day, members


def _membership_history(
    store: MarketDataStore,
    objective: str,
    anchor_day: date,
    anchor_members: set[str],
    *,
    earliest: date,
) -> dict[str, set[str]]:
    """从锚点持仓逐日反推每日收盘成员；缺归档的那几天按成员不变处理。"""

    with store.state_read_session() as connection:
        rows = connection.execute(
            """
            SELECT trade_date, entries_json FROM pool_simulation_signals
            WHERE objective = ? AND trade_date <= ? AND trade_date >= ?
            ORDER BY trade_date DESC
            """,
            [objective, anchor_day, earliest],
        ).fetchall()
    history: dict[str, set[str]] = {}
    current = set(anchor_members)
    anchored = False
    for raw_day, entries_json in rows:
        day = raw_day if isinstance(raw_day, date) else date.fromisoformat(str(raw_day)[:10])
        try:
            data = json.loads(entries_json) if entries_json else None
        except (TypeError, ValueError):
            data = None
        stored = _stored_members(data) if isinstance(data, Mapping) else None
        if stored is not None:
            # 归档自带当日收盘名单时直接用，反推只在补旧数据时才需要。
            current = stored
            anchored = True
        elif not anchored:
            # 锚点日（或锚点之前最近一份归档）的收盘成员就是当前持仓快照；
            # 中间缺归档的交易无法反推，按没有变化处理。
            anchored = True
        elif data is not None:
            buys = {key for row in _rows(data.get("buys")) if (key := _member_key(row))}
            exits = {key for row in _rows(data.get("exits")) if (key := _member_key(row))}
            current = (current - buys) | exits
        history[day.isoformat()] = set(current)
    return history


def _rows(value: object) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _stored_members(entries: Mapping[str, Any]) -> set[str] | None:
    value = entries.get("holdings")
    if not isinstance(value, list):
        return None
    return {key for row in _rows(value) if (key := _member_key(row))}


def _member_key(row: Mapping[str, Any]) -> str | None:
    market = row.get("market")
    code = row.get("code")
    if not isinstance(market, str) or not isinstance(code, str) or not market or not code:
        return None
    return f"{market.upper()}:{code}"


def _day_key(day: date) -> int:
    return int(day.strftime("%Y%m%d"))


def _equal_weights(members: set[str]) -> pd.Series[float]:
    return pd.Series(1.0 / len(members) if members else 0.0, index=sorted(members), dtype=float)


def _price_ratios(
    before: pd.Series[float], after: pd.Series[float], members: pd.Index
) -> pd.Series[float]:
    first, last = before.reindex(members), after.reindex(members)
    ratios = last / first
    return ratios.where(np.isfinite(ratios) & (first > 0) & (last > 0), 1.0)
