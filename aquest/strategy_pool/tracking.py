"""Single-stock pool replay, inherited-position attribution and verified append-only resume."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from aquest.backtest.trades import count_closed_trades
from aquest.indicators.cache import frame_fingerprint, frame_prefix_fingerprints
from aquest.market_data.adjustment import mark_adjusted
from aquest.market_data.models import StockRef
from aquest.market_data.store_base import RESEARCH_START
from aquest.portfolio_backtest.checkpoint import SimulationCheckpoint
from aquest.portfolio_backtest.context import _StockSeries
from aquest.portfolio_backtest.models import HOLDING_RISK_FIELDS, PortfolioBacktestConfig
from aquest.portfolio_backtest.report import _portfolio_fingerprint
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.web.schemas import PortfolioBacktestRequest

from .quality import POST_LAUNCH_RECENT_WINDOW_DAYS
from .service import MIN_RESEARCH_BARS, RESEARCH_WARMUP_BARS
from .tracking_store import ENGINE_VERSION, dumps


def account_summary(
    checkpoint: Mapping[str, Any],
    launch_date: str | None,
    initial_cash: float,
    current_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    equity = checkpoint.get("equity", [])
    states = checkpoint.get("states", [])
    if not equity:
        raise ValueError("跟踪没有可用行情")
    boundary = launch_date or equity[-1]["date"]
    # 2016 年后上市的标的回放起点会让出预热段；老版本的上线日可能落在起点之前，
    # 这时账户没有那段净值，基线只能从回放首日算，不能拿初始资金冒充上线净值。
    first_equity = str(equity[0]["date"])
    if boundary < first_equity:
        boundary = first_equity
    prior = next((point for point in reversed(equity) if point["date"] <= boundary), None)
    launch_equity = float(prior["total"]) if prior is not None else initial_cash
    state: dict[str, Any] = next((row for row in reversed(states) if row["date"] <= boundary), {})
    holdings = state.get("holdings", [])
    baseline = launch_equity
    baseline_date = boundary
    inherited = bool(holdings)
    if inherited:
        entry = holdings[0]["entry_date"]
        trade = next(
            (
                row
                for row in reversed(checkpoint.get("trades", []))
                if row["date"] == entry and row["direction"] == "BUY" and not row.get("rejected")
            ),
            None,
        )
        if not trade or "equity_before" not in trade:
            raise ValueError("继承持仓缺少买入前账户净值，不能估算创建至今收益")
        baseline = float(trade["equity_before"])
        baseline_date = entry
    current = float(equity[-1]["total"])
    if baseline <= 0 or launch_equity <= 0:
        raise ValueError("跟踪收益基准无效")
    # 快照持仓只有 unrealized_pnl 金额，补算展示用的百分比字段（详情页浮动收益与
    # 跟踪投影的持仓收益都依赖它）。注意必须拷贝注入，不能原地改 checkpoint。
    # 三档风控线、风控挂单与持有到期只存在于 current_state（净值快照里没有这些，
    # 也不该塞进每个检查点 blob），这里按标的并进展示行；没传就留空。
    risk_lines = {
        f"{row.get('market')}{row.get('code')}": row
        for row in (current_state or {}).get("holdings", [])
        if isinstance(row, Mapping)
    }
    latest_holdings: list[dict[str, Any]] = []
    for h in states[-1].get("holdings", []) if states else []:
        row = dict(h)
        entry = row.get("entry_price")
        close = row.get("close")
        if isinstance(entry, (int, float)) and entry > 0 and isinstance(close, (int, float)):
            row["unrealized_pnl_pct"] = close / entry - 1.0
        line = risk_lines.get(f"{row.get('market')}{row.get('code')}")
        if line is not None:
            row.update({key: line.get(key) for key in HOLDING_RISK_FIELDS if key in line})
        latest_holdings.append(row)
    return dict(
        created_return=current / baseline - 1,
        post_launch_return=current / launch_equity - 1,
        baseline_equity=baseline,
        launch_equity=launch_equity,
        baseline_date=baseline_date,
        inherited_position=inherited,
        as_of_date=equity[-1]["date"],
        equity=current,
        holding=latest_holdings,
        has_post_launch_data=equity[-1]["date"] > boundary,
        # 上线后的交易日数（按回放净值行数），供「上线后衰减」判定做窗口门槛
        # （2026-10-09 用户决策：上线满 60 个交易日才参与衰减判定）。
        post_launch_days=sum(1 for row in equity if str(row.get("date", "")) > str(boundary)),
    )


def _context_prefix(context: _StockSeries, count: int, raw_fingerprint: str = "") -> str:
    digest = hashlib.sha256(ENGINE_VERSION.encode())

    def update(name: str, values: np.ndarray) -> None:
        prefix = np.ascontiguousarray(values[:count])
        digest.update(name.encode() + prefix.dtype.str.encode())
        digest.update(memoryview(prefix).cast("B"))

    for field in ("dates", "opens", "highs", "lows", "closes", "atrs", "buy_mask", "sell_mask"):
        update(field, getattr(context, field))
    for category in ("signals", "values"):
        for name, values in sorted(getattr(context, category).items()):
            update(category + name, values)
    if count:
        digest.update(raw_fingerprint.encode())
    return digest.hexdigest()


def _raw_prefix_fingerprints(raw: pd.DataFrame, end_dates: Sequence[int]) -> tuple[str, ...]:
    dates = pd.to_datetime(raw["date"])
    ends = [
        pd.Timestamp(year=day // 10000, month=day // 100 % 100, day=day % 100) for day in end_dates
    ]
    if dates.is_monotonic_increasing:
        return frame_prefix_fingerprints(
            raw, [int(dates.searchsorted(end, side="right")) for end in ends]
        )
    return tuple(frame_fingerprint(raw.loc[dates <= end]) for end in ends)


#: 跟踪回放给出的同窗口基准口径。与条目里研究时写下的 ``benchmark_json`` 分开标记，
#: 消费方据此知道这个数是从哪条路径、哪段窗口来的。
TRACKING_BENCHMARK_CALIBER = "tracking-window-buy-hold-v1"


def _full_period_projection(
    report: Mapping[str, object], trades: Sequence[object]
) -> tuple[dict[str, object], dict[str, object] | None]:
    """把这一轮回放的绩效与同窗口基准投影成摘要字段。

    回放窗口与研究对象一致（RESEARCH_START + 预热后移，见 ``replay_account``），
    所以报告里的 ``performance`` 就是「当前策略回放到最新收盘」的全区间指标，
    ``benchmark`` 就是同一窗口的买入持有——两者都不用再读库或重算。
    """

    performance = report.get("performance")
    if not isinstance(performance, Mapping):
        return {}, None
    closed = count_closed_trades(trades)
    full_period: dict[str, object] = {
        "as_of_date": str(report.get("end_date") or ""),
        "closed_trades": closed,
    }
    for key in (
        "total_return",
        "annual_return",
        "sharpe",
        "max_drawdown",
        "win_rate",
        "payoff_ratio",
        "profit_factor",
        "avg_holding_days",
        "total_trades",
        "win_trades",
        "lose_trades",
    ):
        full_period[key] = performance.get(key)
    benchmark_block = report.get("benchmark")
    if not isinstance(benchmark_block, Mapping):
        return full_period, None
    benchmark_performance = benchmark_block.get("performance")
    if not isinstance(benchmark_performance, Mapping):
        return full_period, None
    dates = benchmark_block.get("dates")
    bars = len(dates) if isinstance(dates, Sequence) and not isinstance(dates, str) else None
    return full_period, {
        "label": benchmark_block.get("label"),
        "method": "equal_weight_buy_hold",
        "caliber_version": TRACKING_BENCHMARK_CALIBER,
        "full_period": {
            "start_date": report.get("start_date"),
            "end_date": report.get("end_date"),
            "bars": bars,
            "total_return": benchmark_performance.get("total_return"),
            "annual_return": benchmark_performance.get("annual_return"),
            "sharpe": benchmark_performance.get("sharpe"),
            "max_drawdown": benchmark_performance.get("max_drawdown"),
        },
    }


@dataclass(frozen=True)
class _ReplayState:
    """单只标的跟踪回放过程中的输入、上下文与阶段产物。"""

    service: PortfolioBacktestService
    ref: StockRef
    version: Mapping[str, Any]
    raw: pd.DataFrame
    config: PortfolioBacktestConfig
    captured: SimulationCheckpoint
    packed: dict[str, Any]
    simulation: Mapping[str, Any]
    context: _StockSeries
    mode: str
    dates: list[int]
    checkpoint: SimulationCheckpoint | None
    fingerprint: str


def _replay_window_frame(source_frame: pd.DataFrame, version: Mapping[str, Any]) -> pd.DataFrame:
    """截取回放窗口：已完成 bar、目标数据日，以及与研究对象对齐的预热段。"""

    raw = source_frame
    if "bar_status" in raw:
        raw = raw.loc[raw["bar_status"].eq("completed")].reset_index(drop=True)
    if version.get("target_data_date"):
        raw = raw.loc[
            pd.to_datetime(raw["date"]).dt.date <= pd.Timestamp(version["target_data_date"]).date()
        ].reset_index(drop=True)
    if raw.empty:
        raise ValueError("该标的没有已完成行情")
    # 回放窗口与研究对象对齐（2026-10-09 用户确认）：从 RESEARCH_START（2016-01-01）
    # 起跑，之前的行情只作指标预热，不再产生「冷指标」交易记录。此前从本地首根日线
    # 起跑，2015 年的半成品信号被当成真实交易展示，与研究侧口径矛盾。
    replay_dates = pd.to_datetime(raw["date"])
    if replay_dates.iloc[-1].date() >= RESEARCH_START:
        # 回放窗口与研究对象对齐（2026-10-23 全市场统一）：每只标的都要先凑满
        # RESEARCH_WARMUP_BARS 根才算指标热透，而 2015 全年只有 244 个交易日，差额
        # 继续从 2016 年里让出去。研究侧用的是同一个口径（``_apply_warmup_window``），
        # 两边不一致的话回放会比研究窗口多出一截冷指标交易。让完剩不下研究样本
        # （MIN_RESEARCH_BARS）就保持原窗口——那是历史更短的旧版本，等重新研究后自
        # 然对齐，不能把回放窗口剪成空。
        in_window = replay_dates.dt.date >= RESEARCH_START
        window_rows = int(in_window.sum())
        shift = max(0, RESEARCH_WARMUP_BARS - int((~in_window).sum()))
        raw = raw.loc[in_window].reset_index(drop=True)
        if window_rows - shift >= MIN_RESEARCH_BARS:
            raw = raw.iloc[shift:].reset_index(drop=True)
    return raw


def _replay_config(
    service: PortfolioBacktestService,
    candidate: Mapping[str, Any],
    ref: StockRef,
    raw: pd.DataFrame,
) -> PortfolioBacktestConfig:
    """按版本候选与回放窗口组装并校验组合回测配置。"""

    config_payload = dict(candidate.get("config") or {})
    config_payload.update(
        vipdoc_path="",
        universe="codes",
        codes=[f"{ref.market}:{ref.code}"],
        instrument_types=["stock"],
        boards=[],
        selected_signals=[],
        single_security_mode=True,
        ranking_value=None,
        max_positions=1,
        date_mode="custom",
        start_date=str(raw["date"].iloc[0])[:10],
        end_date=str(raw["date"].iloc[-1])[:10],
        buy_rule=candidate.get("buy_rule") or config_payload.get("buy_rule"),
        sell_rule=candidate.get("sell_rule") or config_payload.get("sell_rule"),
    )
    # Search metadata is not a trading parameter.
    fields = PortfolioBacktestRequest.model_fields
    config = PortfolioBacktestRequest.model_validate(
        {key: value for key, value in config_payload.items() if key in fields}
    ).to_config()
    service._validate_outputs(config, None)
    return config


def _incremental_checkpoint(
    previous: Mapping[str, Any] | None,
    version: Mapping[str, Any],
    raw: pd.DataFrame,
    context: _StockSeries,
    dates: list[int],
    fingerprint: str,
) -> tuple[SimulationCheckpoint | None, str | None, str]:
    """校验上一份检查点能否续跑，返回（检查点, 最终 raw 指纹, 模式）。"""

    checkpoint = None
    final_raw_fingerprint: str | None = None
    mode = "initialized"
    if previous:
        mode = "rebuilt"
        try:
            saved = SimulationCheckpoint.from_dict(previous["checkpoint"])
            count = len(saved.processed_dates)
            if (
                previous.get("engine") == ENGINE_VERSION
                and previous.get("signature") == version["signature"]
                and count <= len(dates)
                and tuple(dates[:count]) == saved.processed_dates
            ):
                raw_fingerprint = ""
                if count:
                    raw_fingerprint, final_raw_fingerprint = _raw_prefix_fingerprints(
                        raw, (int(context.dates[count - 1]), int(context.dates[len(dates) - 1]))
                    )
                if previous.get("prefix_hash") == _context_prefix(context, count, raw_fingerprint):
                    # A verified prefix can be rebound to the appended dataset.
                    checkpoint = replace(saved, data_fingerprint=fingerprint)
                    mode = "incremental"
        except (KeyError, TypeError, ValueError):
            checkpoint = None
    return checkpoint, final_raw_fingerprint, mode


def _base_replay_summary(state: _ReplayState) -> dict[str, Any]:
    """生成账户摘要并写入检查点哈希。"""

    current_state = state.simulation.get("current_state")
    summary = account_summary(
        state.packed,
        state.version.get("launch_data_date"),
        state.config.initial_cash,
        current_state if isinstance(current_state, Mapping) else None,
    )
    summary["checkpoint_hash"] = hashlib.sha256(dumps(state.packed).encode()).hexdigest()
    return summary


def _close_on_or_before(
    close: pd.Series,
    bar_dates: pd.Series,
    day: date,
) -> float | None:
    values = close[bar_dates <= day].dropna()
    return float(values.iloc[-1]) if not values.empty else None


def _apply_post_launch_metrics(state: _ReplayState, summary: dict[str, Any]) -> None:
    """计算上线后累计基准与近期滚动窗口的超额指标。"""

    version = state.version
    # 上线后窗口的对照基准：同区间买入持有（复权收盘价口径），与 post_launch_return
    # 同一起点（上线日），供「上线后衰减」判定使用（2026-10-09 用户决策）。没有
    # 上线时间的老版本没有窗口，两个结论都无从谈起，置空即可。只算基准、不动
    # 回放用的 raw——prefix 校验指纹吃的是 raw，换复权价会让全部 checkpoint 失配。
    boundary = version.get("launch_data_date") or summary["as_of_date"]
    equity_rows = state.packed.get("equity")
    equity_list: list[Mapping[str, Any]] = [
        row
        for row in (equity_rows if isinstance(equity_rows, list) else [])
        if isinstance(row, Mapping)
    ]
    if equity_list:
        first_replay = str(equity_list[0].get("date", ""))
        if first_replay and boundary < first_replay:
            boundary = first_replay
    summary["post_launch_days"] = sum(
        1 for row in equity_list if str(row.get("date", "")) > str(boundary)
    )
    post_launch_benchmark = None
    recent_days = None
    recent_return = None
    recent_benchmark = None
    if version.get("launch_data_date") is not None:
        actions_reader = getattr(state.service._adapter, "read_corporate_actions", None)
        actions = actions_reader(state.ref) if callable(actions_reader) else ()
        adjusted = mark_adjusted(state.raw, actions if isinstance(actions, Sequence) else ())
        close = pd.to_numeric(adjusted["close"], errors="coerce")
        bar_dates = pd.to_datetime(adjusted["date"]).dt.date
        try:
            boundary_date = pd.Timestamp(str(boundary)).date()
        except ValueError:
            boundary_date = None
        prior_closes = (
            close[bar_dates <= boundary_date].dropna() if boundary_date else close.iloc[0:0]
        )
        last_close = close.dropna()
        if not prior_closes.empty and not last_close.empty and float(prior_closes.iloc[-1]) > 0:
            post_launch_benchmark = float(last_close.iloc[-1]) / float(prior_closes.iloc[-1]) - 1.0
        # 近期衰减的滚动窗口：只取上线后（含上线日基线）的净值行，最后 61 行正好
        # 覆盖 60 个交易日的涨跌。基准取同一组日期的复权收盘价——窗口起点那天停牌
        # 就沿用之前最近一个有效收盘，与累计基准的回填口径一致。
        post_rows = [row for row in equity_list if str(row.get("date", "")) >= str(boundary)]
        if len(post_rows) >= 2:
            recent_rows = post_rows[-(POST_LAUNCH_RECENT_WINDOW_DAYS + 1) :]
            try:
                start_day = pd.Timestamp(str(recent_rows[0].get("date"))).date()
                end_day = pd.Timestamp(str(recent_rows[-1].get("date"))).date()
            except ValueError:
                start_day = end_day = None
            start_equity = float(recent_rows[0].get("total") or 0.0)
            end_equity = float(recent_rows[-1].get("total") or 0.0)
            if start_day is not None and end_day is not None and start_equity > 0:
                recent_days = len(recent_rows) - 1
                recent_return = end_equity / start_equity - 1.0
                start_close = _close_on_or_before(close, bar_dates, start_day)
                end_close = _close_on_or_before(close, bar_dates, end_day)
                if start_close is not None and start_close > 0 and end_close is not None:
                    recent_benchmark = end_close / start_close - 1.0
    summary["post_launch_benchmark_return"] = post_launch_benchmark
    summary["recent_days"] = recent_days
    summary["recent_return"] = recent_return
    summary["recent_benchmark_return"] = recent_benchmark


def _append_replay_status(state: _ReplayState, summary: dict[str, Any]) -> None:
    """补充回放模式、当日信号、挂单与买入阻断原因。"""

    captured = state.captured
    context = state.context
    summary.update(
        processed_new_days=len(state.dates)
        - (len(state.checkpoint.processed_dates) if state.checkpoint else 0),
        mode=state.mode,
        recomputed_at=(datetime.now(timezone.utc).isoformat() if state.mode == "rebuilt" else None),
        signal_buy=bool(context.buy_mask[-1]),
        signal_sell=bool(context.sell_mask[-1]),
        pending_buys=len(captured.pending_buys),
        pending_sells=[
            dict(
                symbol=key,
                reason=value.reason,
                signal_date=value.signal_date,
                risk_trigger=value.risk_trigger,
                cooldown_days=value.cooldown_days,
            )
            for key, value in captured.pending_sells.items()
        ],
    )
    summary["risk_exits"] = [
        dict(t)
        for t in captured.trades
        if t["date"] == summary["as_of_date"] and t.get("risk_trigger")
    ]
    # 「规则成立但当日注定不成交」的阻断原因。风控冷却期内，选股与执行两层都会跳过
    # 该标的（simulation._select_candidates / _execute_buys），但 buy_mask 仍然是
    # True，于是信号面板会把它显示成一条可执行买入——实际既没有挂单也不会建仓
    # （2026-10-08 用户澄清：冷却期内不该触发买入信号）。已持仓的标的**不算**阻断：
    # 那只是不加仓，规则事实依然有效，信号要照常显示。
    last_index = len(captured.processed_dates) - 1
    cooldown_until = int(captured.cooldown_until.get(context.symbol, -1))
    summary["buy_blocked_reason"] = (
        "cooldown"
        if context.symbol not in captured.positions and cooldown_until > last_index
        else None
    )


def _build_replay_report(state: _ReplayState, summary: dict[str, Any]) -> dict[str, Any]:
    """构建并裁剪跟踪报告，同时把全区间口径投影回摘要。"""

    # The checkpoint already stores the full series used by the curve and trade APIs.
    report = state.service._build_report(
        state.config,
        state.dates,
        1,
        1,
        0,
        {},
        state.simulation,
        state.fingerprint,
        None,
        [state.context],
        include_history=False,
    )
    detail = report.to_dict()
    # 绩效与同窗口基准就地从报告投影：这是「当前策略回放到最新收盘」的口径，
    # 每天跟着信号扫描刷新，不再等于研究那一刻冻结的数字。
    full_period, benchmark = _full_period_projection(detail, state.captured.trades)
    if full_period:
        summary["full_period"] = full_period
    if benchmark is not None:
        summary["benchmark"] = benchmark
    for key in ("equity_curve", "trades", "states", "ranking_events"):
        detail.pop(key, None)
    return detail


def _finalize_replay_prefix(
    raw: pd.DataFrame,
    context: _StockSeries,
    dates: list[int],
    final_raw_fingerprint: str | None,
) -> str:
    """返回最终前缀哈希；老格式缺少 raw 指纹时按完整窗口补算。"""

    # Keep the existing fingerprint format so pre-upgrade checkpoints still resume.
    if final_raw_fingerprint is None:
        (final_raw_fingerprint,) = _raw_prefix_fingerprints(
            raw, (int(context.dates[len(dates) - 1]),)
        )
    return _context_prefix(context, len(dates), final_raw_fingerprint)


def replay_account(
    service: PortfolioBacktestService,
    ref: StockRef,
    version: Mapping[str, Any],
    previous: Mapping[str, Any] | None = None,
    timings: dict[str, float] | None = None,
) -> dict[str, Any]:
    # 阶段归因计时：每天全市场重放只多处理一个交易日，但单只耗时是按历史长度付的，
    # 只有一个总时长就分不清该动「读行情+建上下文」「前缀校验」「全历史报告」哪一段。
    # 只在调用方传字典时记账，其它调用方（研究、复核）行为不变。
    phase_started = time.perf_counter()

    def mark(key: str) -> None:
        nonlocal phase_started
        now = time.perf_counter()
        if timings is not None:
            timings[key] = timings.get(key, 0.0) + now - phase_started
        phase_started = now

    service._refresh_corporate_action_cache()
    candidate = version["candidate"]
    source_frame = service._adapter.read_stock(ref)
    raw = _replay_window_frame(source_frame, version)
    mark("bars_s")
    config = _replay_config(service, candidate, ref, raw)
    # Use this replay's full input, including warmup, even on a reused service.
    context = service._build_context(ref, config, None, frame=source_frame)
    if context is None:
        raise ValueError("股票没有可用于跟踪的行情")
    dates = service._global_dates([context])
    fingerprint = _portfolio_fingerprint([context])
    mark("context_s")
    checkpoint, final_raw_fingerprint, mode = _incremental_checkpoint(
        previous, version, raw, context, dates, fingerprint
    )
    mark("prefix_s")
    simulation = service._simulate(
        [context],
        dates,
        config,
        include_details=True,
        checkpoint=checkpoint,
        data_fingerprint=fingerprint,
    )
    captured = simulation["checkpoint"]
    if not isinstance(captured, SimulationCheckpoint):
        raise ValueError("跟踪没有生成可恢复账户状态")
    mark("simulate_s")
    packed = captured.to_dict()
    state = _ReplayState(
        service=service,
        ref=ref,
        version=version,
        raw=raw,
        config=config,
        captured=captured,
        packed=packed,
        simulation=simulation,
        context=context,
        mode=mode,
        dates=dates,
        checkpoint=checkpoint,
        fingerprint=fingerprint,
    )
    summary = _base_replay_summary(state)
    _apply_post_launch_metrics(state, summary)
    _append_replay_status(state, summary)
    detail = _build_replay_report(state, summary)
    mark("summary_s")
    prefix_hash = _finalize_replay_prefix(raw, context, dates, final_raw_fingerprint)
    mark("finalize_s")
    return dict(
        engine=ENGINE_VERSION,
        signature=version["signature"],
        checkpoint=packed,
        prefix_hash=prefix_hash,
        summary=summary,
        report=detail,
    )
