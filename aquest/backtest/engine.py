"""Deterministic daily-bar transaction simulator owned by the application."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal

import numpy as np
import pandas as pd

from aquest.formulas.common import validate_market_data
from aquest.market_data.models import InstrumentType

from .performance import PerformanceAnalyzer
from .profiles import TradeProfile, profile_from_config

ExecutionMode = Literal["next_open", "next_close"]
PositionMode = Literal["full", "fixed"]


@dataclass(frozen=True)
class SignalBacktestConfig:
    initial_cash: float = 100_000.0
    commission: float = 0.0001
    min_commission: float = 0.1
    stamp_tax: float = 0.001
    slippage: float = 0.0
    execution: ExecutionMode = "next_open"
    position_mode: PositionMode = "full"
    fixed_size: int | None = None
    lot_size: int = 100
    start_date: date | None = None
    end_date: date | None = None
    instrument_type: InstrumentType = "stock"
    # 收官时把还没卖掉的仓位按最后一根收盘价平掉。只有「不设卖出规则」的场景需要它，
    # 默认关闭以免改变既有回测的交易笔数。
    close_at_end: bool = False

    def __post_init__(self) -> None:
        if not math.isfinite(self.initial_cash) or self.initial_cash <= 0:
            raise ValueError("初始资金必须是大于 0 的有限数字")
        for name, value in {
            "commission": self.commission,
            "min_commission": self.min_commission,
            "stamp_tax": self.stamp_tax,
            "slippage": self.slippage,
        }.items():
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} 必须是大于等于 0 的有限数字")
        if self.execution not in {"next_open", "next_close"}:
            raise ValueError("不支持的成交方式")
        if self.position_mode not in {"full", "fixed"}:
            raise ValueError("不支持的仓位方式")
        if isinstance(self.lot_size, bool) or self.lot_size <= 0:
            raise ValueError("成交单位必须是正整数")
        if self.position_mode == "fixed":
            if (
                self.fixed_size is None
                or isinstance(self.fixed_size, bool)
                or self.fixed_size < self.lot_size
                or self.fixed_size % self.lot_size != 0
            ):
                raise ValueError("固定数量必须是成交单位的整数倍")
        elif self.fixed_size is not None:
            raise ValueError("全仓模式不应设置固定数量")


@dataclass(frozen=True)
class SignalBacktestResult:
    performance: dict[str, float | None]
    equity_curve: pd.DataFrame
    trades: pd.DataFrame
    positions: pd.DataFrame
    diagnostic: str | None = None


_TRADE_COLUMNS = [
    "datetime",
    "market",
    "code",
    "name",
    "direction",
    "size",
    "price",
    "commission",
    "stamp_tax",
    "slippage",
    "pnl",
    "cost_basis",
    "rejected",
    # 买卖条件研究按信号日的可见特征抽取样本；缺这一列会让样本恒为空，
    # 因此 _trade 写入的 signal_date 必须保留在这个投影里。
    "signal_date",
]
_POSITION_COLUMNS = [
    "datetime",
    "size",
    "avg_price",
    "market_value",
    "unrealized_pnl",
]


@dataclass
class _BacktestLoopState:
    """信号回测循环的可变记账状态。"""

    cash: float
    position: float = 0.0
    average_cost: float = 0.0
    pending: tuple[str, int] | None = None
    trades: list[dict[str, object]] = field(default_factory=list)
    equity: list[dict[str, object]] = field(default_factory=list)
    positions: list[dict[str, object]] = field(default_factory=list)
    totals: list[float] = field(default_factory=list)


def _empty_signal_backtest_result() -> SignalBacktestResult:
    """行情为空时返回带列的空结果与零绩效。"""

    empty_equity = pd.DataFrame(
        columns=["date", "cash", "position_value", "total", "drawdown", "drawdown_pct"]
    )
    empty_trades = pd.DataFrame(columns=_TRADE_COLUMNS)
    empty_positions = pd.DataFrame(columns=_POSITION_COLUMNS)
    analyzer = PerformanceAnalyzer(empty_equity, empty_trades)
    return SignalBacktestResult(
        analyzer.compute(), empty_equity, empty_trades, empty_positions, analyzer.diagnostic
    )


def _prepare_signal_backtest_inputs(
    prepared: pd.DataFrame,
    buy_mask: np.ndarray,
    sell_mask: np.ndarray,
    config: SignalBacktestConfig,
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """校验行情与信号长度，并按配置日期窗口裁剪。"""

    validate_market_data(prepared)
    prepared["date"] = pd.to_datetime(prepared["date"], errors="coerce")
    prepared = prepared.sort_values("date", kind="stable").reset_index(drop=True)
    buys = np.asarray(buy_mask, dtype=bool)
    sells = np.asarray(sell_mask, dtype=bool)
    if len(buys) != len(prepared) or len(sells) != len(prepared):
        raise ValueError("交易信号长度必须与行情数据一致")
    # The service normally slices signals before calling us. This second guard
    # keeps the standalone engine safe when callers provide a date window.
    if config.start_date is not None or config.end_date is not None:
        dates = prepared["date"].dt.date
        selected = np.ones(len(prepared), dtype=bool)
        if config.start_date is not None:
            selected &= dates.to_numpy() >= config.start_date
        if config.end_date is not None:
            selected &= dates.to_numpy() <= config.end_date
        prepared = prepared.loc[selected].reset_index(drop=True)
        buys = buys[selected]
        sells = sells[selected]
    return prepared, buys, sells


def _fast_signal_loop_outputs(
    opens: np.ndarray,
    closes: np.ndarray,
    buys: np.ndarray,
    sells: np.ndarray,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    dates: np.ndarray,
    *,
    market: str,
    code: str,
    name: str | None,
    summary_only: bool,
) -> (
    tuple[
        float,
        float,
        float,
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[float],
    ]
    | None
):
    """尝试 numba 快速内核；禁用或不可用时返回 None 走原循环。"""

    # numba 内核路径：与下面的原循环逐行等价（同运算顺序），由差分测试保证；
    # AQUEST_FAST_SIM=0 或 numba 缺失时走原循环。
    if os.environ.get("AQUEST_FAST_SIM", "1") == "0":
        return None
    from aquest.backtest.fast_engine import fast_signal_loop_outputs

    return fast_signal_loop_outputs(
        opens,
        closes,
        buys,
        sells,
        config,
        profile,
        dates,
        market=market,
        code=code,
        name=name,
        summary_only=summary_only,
    )


def _execute_buy_order(
    state: _BacktestLoopState,
    *,
    price: float,
    current_date: pd.Timestamp,
    dates: np.ndarray,
    signal_index: int,
    direction: str,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    market: str,
    code: str,
    name: str | None,
) -> None:
    """按价格买入最大可负担数量并更新现金、成本与成交记录。"""

    size = _buy_size(state.cash, price, config, profile)
    if size <= 0:
        return
    commission = max(size * price * profile.commission, profile.min_commission)
    slippage = size * config.slippage
    state.cash -= size * price + commission + slippage
    state.average_cost = (
        (state.position * state.average_cost + size * price + commission + slippage)
        / (state.position + size)
        if state.position + size > 0
        else 0.0
    )
    state.position += size
    state.trades.append(
        _trade(
            current_date,
            direction,
            size,
            price,
            commission,
            0.0,
            slippage,
            0.0,
            0.0,
            False,
            market,
            code,
            name,
            signal_index,
            dates[signal_index],
        )
    )


def _execute_sell_order(
    state: _BacktestLoopState,
    *,
    price: float,
    current_date: pd.Timestamp,
    dates: np.ndarray,
    signal_index: int,
    direction: str,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    market: str,
    code: str,
    name: str | None,
) -> None:
    """清仓卖出并结算成本、税费与成交记录。"""

    size = state.position
    if size <= 0:
        return
    commission = max(size * price * profile.commission, profile.min_commission)
    stamp_tax = size * price * profile.stamp_tax
    slippage = size * config.slippage
    cost_basis = state.average_cost * size
    pnl = size * price - commission - stamp_tax - slippage - cost_basis
    state.cash += size * price - commission - stamp_tax - slippage
    state.trades.append(
        _trade(
            current_date,
            direction,
            size,
            price,
            commission,
            stamp_tax,
            slippage,
            pnl,
            cost_basis,
            False,
            market,
            code,
            name,
            signal_index,
            dates[signal_index],
        )
    )
    state.position = 0.0
    state.average_cost = 0.0


def _fill_pending_order(
    state: _BacktestLoopState,
    index: int,
    dates: np.ndarray,
    opens: np.ndarray,
    closes: np.ndarray,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    *,
    market: str,
    code: str,
    name: str | None,
) -> None:
    """按次日开盘/收盘价成交挂起委托并更新现金与持仓。"""

    if state.pending is None:
        return
    direction, signal_index = state.pending
    price = float(opens[index] if config.execution == "next_open" else closes[index])
    handler = _execute_buy_order if direction == "BUY" else _execute_sell_order
    handler(
        state,
        price=price,
        current_date=pd.Timestamp(dates[index]),
        dates=dates,
        signal_index=signal_index,
        direction=direction,
        config=config,
        profile=profile,
        market=market,
        code=code,
        name=name,
    )
    state.pending = None


def _record_loop_bar(
    state: _BacktestLoopState,
    index: int,
    dates: np.ndarray,
    closes: np.ndarray,
    *,
    summary_only: bool,
) -> None:
    """记录当日收盘净值（或仅累计总权益）。"""

    current_date = pd.Timestamp(dates[index])
    close = float(closes[index])
    position_value = state.position * close
    total = state.cash + position_value
    if summary_only:
        state.totals.append(total)
        return
    state.equity.append(
        {
            "date": current_date.strftime("%Y-%m-%d"),
            "datetime": current_date,
            "cash": state.cash,
            "position_value": position_value,
            "total": total,
        }
    )
    state.positions.append(
        {
            "datetime": current_date,
            "size": state.position,
            "avg_price": state.average_cost,
            "market_value": position_value,
            "unrealized_pnl": (close - state.average_cost) * state.position,
        }
    )


def _step_signal_loop(
    state: _BacktestLoopState,
    index: int,
    total_bars: int,
    dates: np.ndarray,
    opens: np.ndarray,
    closes: np.ndarray,
    buys: np.ndarray,
    sells: np.ndarray,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    *,
    market: str,
    code: str,
    name: str | None,
    summary_only: bool,
) -> None:
    """推进一个交易日：成交挂单、记录净值并挂出新委托。"""

    _fill_pending_order(
        state, index, dates, opens, closes, config, profile, market=market, code=code, name=name
    )
    _record_loop_bar(state, index, dates, closes, summary_only=summary_only)
    if index < total_bars - 1:
        if state.position > 0 and sells[index]:
            state.pending = ("SELL", index)
        elif state.position <= 0 and buys[index]:
            state.pending = ("BUY", index)


def _close_position_at_end(
    state: _BacktestLoopState,
    dates: np.ndarray,
    closes: np.ndarray,
    config: SignalBacktestConfig,
    profile: TradeProfile,
    *,
    market: str,
    code: str,
    name: str | None,
    summary_only: bool,
) -> None:
    """收盘时按最后一根收盘价平掉剩余持仓并修正最后一帧净值。"""

    # 没有卖出规则时的收官平仓：按最后一根收盘价成交，signal 与成交同日。
    last_index = len(dates) - 1
    current_date = pd.Timestamp(dates[last_index])
    price = float(closes[last_index])
    size = state.position
    commission = max(size * price * profile.commission, profile.min_commission)
    stamp_tax = size * price * profile.stamp_tax
    slippage = size * config.slippage
    cost_basis = state.average_cost * size
    pnl = size * price - commission - stamp_tax - slippage - cost_basis
    state.cash += size * price - commission - stamp_tax - slippage
    state.trades.append(
        _trade(
            current_date,
            "SELL",
            size,
            price,
            commission,
            stamp_tax,
            slippage,
            pnl,
            cost_basis,
            False,
            market,
            code,
            name,
            last_index,
            dates[last_index],
        )
    )
    state.position = 0.0
    state.average_cost = 0.0
    # 收官平仓按收盘价成交，市值那部分权益曲线已经计过；但手续费是真金白银
    # 的支出，成交记录扣了、净值不扣就会让同一份结果内部口径不一致。这里让
    # 最后一帧回到「已平仓」的真实状态：市值归零、现金是扣费后的现金。
    if summary_only:
        if state.totals:
            state.totals[-1] = state.cash
    elif state.equity:
        state.equity[-1]["cash"] = state.cash
        state.equity[-1]["position_value"] = 0.0
        state.equity[-1]["total"] = state.cash


def _build_signal_backtest_result(
    state: _BacktestLoopState,
    *,
    summary_only: bool,
) -> SignalBacktestResult:
    """把记账状态整理成 DataFrame 并计算绩效指标。"""

    # 显式给列：日期窗口把行情过滤空时 equity 是 []，无列 DataFrame 会让下面取
    # "total" 直接 KeyError。
    if summary_only:
        equity_frame = pd.DataFrame({"total": state.totals})
    else:
        equity_frame = pd.DataFrame(
            state.equity, columns=["date", "cash", "position_value", "total"]
        )
    if not summary_only:
        peak = equity_frame["total"].cummax()
        equity_frame["drawdown"] = peak - equity_frame["total"]
        equity_frame["drawdown_pct"] = np.divide(
            equity_frame["drawdown"],
            peak,
            out=np.zeros(len(equity_frame), dtype=float),
            where=peak.to_numpy() != 0,
        )
    trade_frame = pd.DataFrame(state.trades, columns=_TRADE_COLUMNS)
    position_frame = pd.DataFrame(state.positions, columns=_POSITION_COLUMNS)
    analyzer = PerformanceAnalyzer(equity_frame, trade_frame)
    return SignalBacktestResult(
        performance=analyzer.compute(),
        equity_curve=equity_frame,
        trades=trade_frame,
        positions=position_frame,
        diagnostic=analyzer.diagnostic,
    )


def _signal_backtest_profile(config: SignalBacktestConfig) -> TradeProfile:
    """按配置生成交易费用与成交单位档案。"""

    return replace(
        profile_from_config(
            config.instrument_type,
            commission=config.commission,
            min_commission=config.min_commission,
            stamp_tax=config.stamp_tax,
        ),
        lot_size=config.lot_size,
    )


def run_signal_backtest(
    frame: pd.DataFrame,
    buy_mask: np.ndarray,
    sell_mask: np.ndarray,
    config: SignalBacktestConfig,
    *,
    market: str = "",
    code: str = "",
    name: str | None = None,
    summary_only: bool = False,
) -> SignalBacktestResult:
    """Run one long-only signal stream with next-bar execution semantics."""

    prepared = frame.copy(deep=True)
    if prepared.empty:
        return _empty_signal_backtest_result()
    prepared, buys, sells = _prepare_signal_backtest_inputs(prepared, buy_mask, sell_mask, config)
    profile = _signal_backtest_profile(config)
    dates = prepared["date"].to_numpy()
    opens = prepared["open"].to_numpy(dtype=float, copy=False)
    closes = prepared["close"].to_numpy(dtype=float, copy=False)
    state = _BacktestLoopState(cash=float(config.initial_cash))
    fast_outputs = _fast_signal_loop_outputs(
        opens,
        closes,
        buys,
        sells,
        config,
        profile,
        dates,
        market=market,
        code=code,
        name=name,
        summary_only=summary_only,
    )
    if fast_outputs is not None:
        (
            state.cash,
            state.position,
            state.average_cost,
            state.trades,
            state.equity,
            state.positions,
            state.totals,
        ) = fast_outputs
    # fast 路径的输出就是完整记账；原循环只在回退时执行（range(0) 直接跳过），
    # 保持原实现逐行不动，作为对拍的真值来源。
    loop_range = range(len(prepared)) if fast_outputs is None else range(0)
    for index in loop_range:
        _step_signal_loop(
            state,
            index,
            len(prepared),
            dates,
            opens,
            closes,
            buys,
            sells,
            config,
            profile,
            market=market,
            code=code,
            name=name,
            summary_only=summary_only,
        )
    if config.close_at_end and state.position > 0:
        _close_position_at_end(
            state,
            dates,
            closes,
            config,
            profile,
            market=market,
            code=code,
            name=name,
            summary_only=summary_only,
        )
    return _build_signal_backtest_result(state, summary_only=summary_only)


def _buy_size(
    cash: float,
    price: float,
    config: SignalBacktestConfig,
    profile: TradeProfile,
) -> float:
    if config.position_mode == "fixed":
        requested = config.fixed_size or 0
        return float(
            requested
            if _total_cost(requested, price, profile, config.slippage) <= cash
            else _affordable_size(cash, price, profile, config.slippage)
        )
    return float(_affordable_size(cash, price, profile, config.slippage))


def _total_cost(size: float, price: float, profile: TradeProfile, slippage: float) -> float:
    commission = max(size * price * profile.commission, profile.min_commission)
    return size * price + commission + size * slippage


def _affordable_size(
    cash: float,
    price: float,
    profile: TradeProfile,
    slippage: float,
) -> int:
    size = int(max(cash, 0) / max(price, 1e-12) / profile.lot_size) * profile.lot_size
    while size >= profile.lot_size and _total_cost(size, price, profile, slippage) > cash:
        size -= profile.lot_size
    return size


def _trade(
    execution_date: pd.Timestamp,
    direction: str,
    size: float,
    price: float,
    commission: float,
    stamp_tax: float,
    slippage: float,
    pnl: float,
    cost_basis: float,
    rejected: bool,
    market: str,
    code: str,
    name: str | None,
    signal_index: int,
    signal_date: object,
) -> dict[str, object]:
    return {
        "datetime": execution_date,
        "date": execution_date.strftime("%Y-%m-%d"),
        "signal_date": pd.Timestamp(signal_date).strftime("%Y-%m-%d"),
        "signal_index": signal_index,
        "market": market,
        "code": code,
        "name": name,
        "direction": direction,
        "size": float(size),
        "price": float(price),
        "commission": float(commission),
        "stamp_tax": float(stamp_tax),
        "slippage": float(slippage),
        "pnl": float(pnl),
        "cost_basis": float(cost_basis),
        "rejected": rejected,
    }
