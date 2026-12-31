"""Signal ranking, archived-signal helpers and order execution for pool simulations."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from aquest.backtest.profiles import profile_from_config
from aquest.portfolio_backtest.models import PortfolioBacktestConfig

from .simulation_archive import SIGNAL_METRICS

DEFAULT_SLOTS = 5
#: 单只仓位权重偏离目标（1/持仓上限）多少个百分点时触发再平衡；0 表示不再平衡。
DEFAULT_REBALANCE_BAND_PCT = 5.0
#: 归档的当日持仓快照里已经没有这只票：多为换策后新版本已直接清仓，
#: 不会再为旧持仓补发卖出信号，模拟盘只能按快照消失离场。
STRATEGY_REPLACED_REASON = "策略已更换"
#: 可选的月份风控规则触发时的卖出来源标记。
MONTH_EMPTY_REASON = "月份空仓"
MONTH_REDUCED_REASON = "月份降仓"


def _month_values(raw: object) -> set[int]:
    """把配置里的月份列表收敛成 1–12 的集合，非法项直接忽略。"""

    if not isinstance(raw, (list, tuple, set)):
        return set()
    months: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= value <= 12:
            months.add(value)
    return months


def month_position_rule(
    config: Mapping[str, Any],
    trade_day: date | str,
) -> tuple[float, str | None]:
    """返回该交易日所在月份的仓位系数和触发原因。

    空仓月系数为 0；降仓月为 ``reduced_position_pct / 100``；其余月份为 1。
    月份按**成交日**判断，这样月末信号在次月开盘执行时已经按新月规则处理。
    """

    day = trade_day if isinstance(trade_day, date) else date.fromisoformat(str(trade_day)[:10])
    month = day.month
    if month in _month_values(config.get("empty_months")):
        return 0.0, MONTH_EMPTY_REASON
    if month in _month_values(config.get("reduced_months")):
        raw = config.get("reduced_position_pct", 50)
        try:
            scale = float(raw) / 100
        except (TypeError, ValueError):
            scale = 0.5
        return max(0.01, min(0.99, scale)), MONTH_REDUCED_REASON
    return 1.0, None


def month_reentry_pending(state: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
    """Recover the re-entry flag for accounts saved by the old empty-month rule."""
    if "month_reentry_pending" in state:
        return bool(state["month_reentry_pending"])
    empty_months = _month_values(config.get("empty_months"))
    if not empty_months or state["positions"]:
        return False
    trades = state.get("trades") or []
    if trades:
        last = trades[-1]
        return (
            last.get("reason") == MONTH_EMPTY_REASON
            or month_position_rule(config, last["date"])[0] == 0
        )
    return any(
        date.fromisoformat(row["date"]).month in empty_months for row in state.get("equity", [])
    )


def _symbol(row: dict[str, Any]) -> str:
    return f"{row['market']}{row['code']}"


def _symbol_parts(symbol: str) -> tuple[str, str]:
    """``SH600000`` → ``("SH", "600000")``：成交记录里只存了拼好的代码。"""

    return symbol[:2].upper(), symbol[2:]


def _pool_snapshot(data: dict[str, Any]) -> set[str] | None:
    """归档里的当日收盘持仓名单；旧归档没有该字段时返回 None（不判离场）。"""

    value = data.get("holdings")
    if not isinstance(value, list):
        return None
    return {
        f"{str(row.get('market', '')).upper()}{row.get('code')}"
        for row in value
        if isinstance(row, dict) and row.get("market") and row.get("code")
    }


def _archived_versions(data: dict[str, Any]) -> dict[str, str]:
    """归档里各标的当前绑定的策略版本：买入/卖出信号行都带 tracking_version_id。

    持仓快照只记名单、不带版本。池内账户到期卖出后重新触发买入（快照会暂时为空）
    并不等于换策，必须用版本对照才能区分；找不到版本信息的才按换策处理。
    """

    versions: dict[str, str] = {}
    for key in ("buys", "exits"):
        rows = data.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            version = row.get("tracking_version_id")
            market = str(row.get("market") or "").upper()
            code = row.get("code")
            if isinstance(version, str) and version and market and code:
                versions[f"{market}{code}"] = version
    return versions


def _strategy_replaced(
    symbol: str,
    position: Mapping[str, Any],
    snapshot: set[str] | None,
    archived_versions: Mapping[str, str],
    late_versions: set[str],
) -> bool:
    """持仓不在快照里时，判断是不是真的换了策略。

    归档里还能找到同一版本（池内只是清仓或重新触发买入），就继续按模拟盘自己的
    持有期/风控判定；新版本在执行时点之后才创建时也先不换（下一交易日才生效）。
    只有版本变了且已经生效、或归档完全不再提这只票，才算策略已更换。
    """

    if snapshot is None or symbol in snapshot:
        return False
    archived = archived_versions.get(symbol)
    if archived is not None and archived in late_versions:
        return False
    return archived is None or archived != position.get("tracking_version_id")


def _archived_exits(data: dict[str, Any]) -> dict[str, str]:
    """归档里的卖出信号：symbol -> 原因（规则卖出、止损、止盈、持有到期）。

    策略池逐股账户的持仓起点与模拟盘不同，持有到期这类结论它自己重算不出来；
    归档既然已经给了卖出信号，模拟盘就按同一信号在下一交易日开盘执行。
    """

    rows = data.get("exits")
    if not isinstance(rows, list):
        return {}
    result: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        market = str(row.get("market") or "").upper()
        code = row.get("code")
        reason = row.get("reason")
        if market and code and isinstance(reason, str) and reason:
            result[f"{market}{code}"] = reason
    return result


def _pool_held(row: dict[str, Any]) -> bool:
    """该买入信号是不是策略池已持仓的延续信号。

    池内已持仓的买入信号再买等于追已经走了一段的老信号，补位只认新开仓。
    归档带显式 ``held`` 标记时以它为准；旧归档回退看 ``holdingReturn``
    （只有持仓中的信号才有当前持仓收益）。
    """

    held = row.get("held")
    if isinstance(held, bool):
        return held
    return isinstance(row.get("holdingReturn"), (int, float))


def _fresh_buys(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if not _pool_held(row)]


def _score(row: dict[str, Any], field: str) -> float:
    value = row.get(field)
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else -math.inf


def rank_buys(rows: list[dict[str, Any]], config: dict[str, Any]) -> list[dict[str, Any]]:
    field = config["ranking"]
    if field == "default":
        return sorted(rows, key=lambda row: not row.get("followed"))
    if field in SIGNAL_METRICS:
        return sorted(rows, key=lambda row: (-_score(row, field), _symbol(row)))
    if field == "composite":
        complete = [
            row for row in rows if all(math.isfinite(_score(row, k)) for k in SIGNAL_METRICS)
        ]
        scores: dict[str, float] = {}
        for metric in SIGNAL_METRICS:
            ranks: dict[float, int] = {}
            for index, value in enumerate(sorted(_score(row, metric) for row in complete)):
                ranks.setdefault(value, index)
            for row in complete:
                key = _symbol(row)
                scores[key] = scores.get(key, 0) + ranks[_score(row, metric)]
        return sorted(rows, key=lambda row: (-scores.get(_symbol(row), -math.inf), _symbol(row)))
    direction = 1 if config["direction"] == "asc" else -1
    selected = [
        row
        for row in rows
        if isinstance(row.get(field), (int, float))
        and math.isfinite(row[field])
        and isinstance(row.get("postLaunchReturn"), (int, float))
        and (row.get("days") or 0) >= config["min_days"]
    ]
    return sorted(
        selected,
        key=lambda row: (direction * row[field], -(row.get("days") or 0), _symbol(row)),
    )


def _lot_size(config: PortfolioBacktestConfig) -> int:
    return profile_from_config(
        "stock",
        commission=config.commission,
        min_commission=config.min_commission,
        stamp_tax=config.stamp_tax,
    ).lot_size


def rebalance_targets(state: dict[str, Any], slots: int, band: float) -> dict[str, float]:
    """按信号日收盘权重挑出偏离目标超过阈值的仓位，返回统一的调仓目标市值。

    即将执行卖出的仓位（``pending``）不参与：它当天开盘就清仓，再平衡没有意义。
    目标很小、5 个百分点超过目标一半时（持仓上限较大），下限收到目标的一半。
    """

    if band <= 0 or slots <= 0:
        return {}
    eligible = {
        symbol: position
        for symbol, position in state["positions"].items()
        if symbol not in state["pending"]
    }
    if not eligible:
        return {}
    equity = state["cash"] + sum(
        position["size"] * position["mark"] for position in state["positions"].values()
    )
    if equity <= 0:
        return {}
    target = 1 / slots
    upper = target + band
    lower = max(target - min(band, target / 2), 0.0)
    per_position = equity * target
    return {
        symbol: per_position
        for symbol, position in eligible.items()
        if not lower <= position["size"] * position["mark"] / equity <= upper
    }


def _execute_pending_sells(
    state: dict[str, Any],
    positions: dict[str, Any],
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    trade_day: str,
    sold: set[str],
) -> None:
    """按开盘价执行前一日挂起的卖出委托，并登记冷却。"""

    for symbol, order in list(state["pending"].items()):
        position = positions[symbol]
        prices = quote(symbol)
        config = version_config(position)
        if prices is None or config is None:
            continue
        price = prices[0]
        size = position["size"]
        proceeds = price * size
        state["cash"] += proceeds
        state["trades"].append(
            {
                "symbol": symbol,
                "name": position.get("name"),
                "date": trade_day,
                "signal_date": order["signal_date"],
                "direction": "SELL",
                "price": price,
                "size": size,
                "reason": order["reason"],
                "pnl": proceeds - position["cost"],
                "version_id": position["tracking_version_id"],
            }
        )
        state["cooldown"][symbol] = order.get("cooldown", 0) + 1
        del positions[symbol], state["pending"][symbol]
        sold.add(symbol)


def _execute_rebalance_trims(
    state: dict[str, Any],
    positions: dict[str, Any],
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    signal_day: str,
    trade_day: str,
    rebalance: dict[str, float] | None,
    *,
    reason: str = "再平衡减仓",
) -> None:
    """再平衡减仓：与卖出同一次开盘成交；部分卖出后仓位保留，也不进冷却。"""

    for symbol, target in (rebalance or {}).items():
        position = positions.get(symbol)
        if position is None or symbol in state["pending"]:
            continue
        prices = quote(symbol)
        config = version_config(position)
        if prices is None or config is None:
            continue
        price = prices[0]
        size = position["size"]
        excess = size * price - target
        lot = _lot_size(config)
        trim = min(int(excess / price / lot) * lot, size) if excess > 0 else 0
        if not trim:
            continue
        proceeds = price * trim
        cost_part = position["cost"] * trim / size
        state["cash"] += proceeds
        position["size"] = size - trim
        position["cost"] -= cost_part
        state["trades"].append(
            {
                "symbol": symbol,
                "name": position.get("name"),
                "date": trade_day,
                "signal_date": signal_day,
                "direction": "SELL",
                "price": price,
                "size": trim,
                "reason": reason,
                "pnl": proceeds - cost_part,
                "version_id": position["tracking_version_id"],
            }
        )


def _open_new_positions(
    state: dict[str, Any],
    positions: dict[str, Any],
    buys: list[dict[str, Any]],
    signal_day: str,
    trade_day: str,
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    *,
    slots: int,
    entry_reason: str,
    sold: set[str],
    available: int,
    open_equity: float,
    budget_scale: float = 1.0,
) -> None:
    """按信号榜顺序用剩余名额建仓，每个名额最多用当前总权益的一个目标仓位额度。"""

    for rank, row in enumerate(buys, start=1):
        if available <= 0:
            break
        symbol = _symbol(row)
        if symbol in positions or symbol in sold or state["cooldown"].get(symbol, 0):
            continue
        prices = quote(symbol)
        config = version_config(row) if prices else None
        if prices is None or config is None:
            continue
        price, close = prices
        budget = min(state["cash"], open_equity / slots * budget_scale)
        lot = _lot_size(config)
        size = int(budget / price / lot) * lot
        if not size:
            continue
        cost = size * price
        state["cash"] -= cost
        positions[symbol] = {
            "market": row["market"],
            "code": row["code"],
            "name": row.get("name"),
            "tracking_version_id": row["tracking_version_id"],
            "size": size,
            "entry_price": price,
            "highest_price": price,
            "mark": close,
            "cost": cost,
            "entry_date": trade_day,
            "applied_corporate_actions": [],
        }
        state["trades"].append(
            {
                "symbol": symbol,
                "name": row.get("name"),
                "date": trade_day,
                "signal_date": signal_day,
                "direction": "BUY",
                "price": price,
                "size": size,
                "reason": entry_reason,
                "rank": rank,
                "version_id": row["tracking_version_id"],
            }
        )
        available -= 1


def _execute_rebalance_adds(
    state: dict[str, Any],
    positions: dict[str, Any],
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    signal_day: str,
    trade_day: str,
    rebalance: dict[str, float] | None,
) -> None:
    """再平衡补仓：新开仓先用钱，剩下的现金补低配；缺口大的先补。"""

    planned = [symbol for symbol in (rebalance or {}) if symbol in positions]
    for symbol in sorted(planned, key=lambda key: positions[key]["size"] * positions[key]["mark"]):
        position = positions[symbol]
        target = (rebalance or {})[symbol]
        prices = quote(symbol)
        config = version_config(position)
        if prices is None or config is None:
            continue
        price, _close = prices
        budget = min(state["cash"], target - position["size"] * price)
        if budget <= 0:
            continue
        lot = _lot_size(config)
        size = int(budget / price / lot) * lot
        if not size:
            continue
        cost = size * price
        state["cash"] -= cost
        position["size"] += size
        position["cost"] += cost
        position["highest_price"] = max(position["highest_price"], price)
        state["trades"].append(
            {
                "symbol": symbol,
                "name": position.get("name"),
                "date": trade_day,
                "signal_date": signal_day,
                "direction": "BUY",
                "price": price,
                "size": size,
                "reason": "再平衡补仓",
                "version_id": position["tracking_version_id"],
            }
        )


def _mark_positions(
    positions: Mapping[str, dict[str, Any]],
    quote: Callable[[str], tuple[float, float] | None],
) -> None:
    """收盘后按最新报价更新持仓市值标记。"""

    for symbol, position in positions.items():
        if prices := quote(symbol):
            position["mark"] = prices[1]


def _liquidate_all(
    state: dict[str, Any],
    positions: dict[str, Any],
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    signal_day: str,
    trade_day: str,
    reason: str,
    sold: set[str],
) -> None:
    """空仓月开盘清掉全部剩余持仓；缺报价或策略版本的仓位留待下一日再试。"""

    for symbol in list(positions):
        position = positions[symbol]
        if symbol in state["pending"]:
            continue
        prices = quote(symbol)
        config = version_config(position)
        if prices is None or config is None:
            continue
        price = prices[0]
        size = position["size"]
        proceeds = price * size
        state["cash"] += proceeds
        state["trades"].append(
            {
                "symbol": symbol,
                "name": position.get("name"),
                "date": trade_day,
                "signal_date": signal_day,
                "direction": "SELL",
                "price": price,
                "size": size,
                "reason": reason,
                "pnl": proceeds - position["cost"],
                "version_id": position["tracking_version_id"],
            }
        )
        del positions[symbol]
        sold.add(symbol)


def execute_orders(
    state: dict[str, Any],
    buys: list[dict[str, Any]],
    signal_day: str,
    trade_day: str,
    quote: Callable[[str], tuple[float, float] | None],
    version_config: Callable[[dict[str, Any]], PortfolioBacktestConfig | None],
    *,
    slots: int = DEFAULT_SLOTS,
    rebalance: dict[str, float] | None = None,
    exposure_scale: float = 1.0,
    exposure_reason: str | None = None,
    reentry_pending: bool = False,
) -> None:
    """先卖后买；没有卖出成交的仓位不会变成买入名额。再平衡与卖出同一次开盘成交。

    这是「信号榜最理想执行」的模拟盘：按开盘价成交，不计佣金、印花税与滑点。
    ``exposure_scale`` 是月份风控给出的仓位系数：0 表示空仓月清仓停买，
    (0,1) 表示降仓月把每只持仓压到权益的 ``exposure_scale / slots``。
    """

    positions = state["positions"]
    initial = not state["started"]
    sold: set[str] = set()
    _execute_pending_sells(state, positions, quote, version_config, trade_day, sold)
    if exposure_scale <= 0:
        _liquidate_all(
            state,
            positions,
            quote,
            version_config,
            signal_day,
            trade_day,
            exposure_reason or MONTH_EMPTY_REASON,
            sold,
        )
        state["started"] = True
        state["month_reentry_pending"] = True
        _mark_positions(positions, quote)
        state["cooldown"] = {
            symbol: days - 1 for symbol, days in state["cooldown"].items() if days > 1
        }
        return
    open_equity = state["cash"] + sum(
        position["size"] * (prices[0] if (prices := quote(symbol)) else position["mark"])
        for symbol, position in positions.items()
    )
    trim_reason = "再平衡减仓"
    if exposure_scale < 1:
        rebalance = {
            symbol: open_equity * exposure_scale / slots
            for symbol in positions
            if symbol not in state["pending"]
        }
        trim_reason = exposure_reason or MONTH_REDUCED_REASON
    _execute_rebalance_trims(
        state,
        positions,
        quote,
        version_config,
        signal_day,
        trade_day,
        rebalance,
        reason=trim_reason,
    )
    available = min(slots - len(positions), slots if initial or reentry_pending else len(sold))
    # 每个空位最多用当前总权益的一个目标仓位的额度，未成交资金继续留在现金中。
    trades_before_buy = len(state["trades"])
    _open_new_positions(
        state,
        positions,
        buys,
        signal_day,
        trade_day,
        quote,
        version_config,
        slots=slots,
        entry_reason="空仓月后恢复建仓"
        if reentry_pending
        else "成立建仓"
        if initial
        else "卖出后补仓",
        sold=sold,
        available=available,
        open_equity=open_equity,
        budget_scale=exposure_scale if exposure_scale < 1 else 1.0,
    )
    if reentry_pending:
        state["month_reentry_pending"] = len(state["trades"]) == trades_before_buy
    _execute_rebalance_adds(
        state, positions, quote, version_config, signal_day, trade_day, rebalance
    )
    state["started"] = True
    _mark_positions(positions, quote)
    state["cooldown"] = {symbol: days - 1 for symbol, days in state["cooldown"].items() if days > 1}
