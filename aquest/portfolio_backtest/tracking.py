"""策略追踪：把「上线前的研究段」和「上线后的观察段」摆在一起。

我们所有其它能力回答的都是"历史上这套东西好不好"，只有它回答**"从今天起
还灵不灵"**。置换门槛、BH-FDR、因果无前视适配全是为了提高"结论在未来也成立"
的概率，但如果没有人去记录实际发生了什么，那些功夫就永远只是自我声明。

核心看点只有两个，都是可证伪的：

1. **衰减比** = 观察段指标 / 研究段指标。
2. **观察段相对基准** = 观察段策略收益 − 同期标的池等权买入持有。

追踪账户在上线日以策略原设初始资金、空仓开始。上线前的历史回测只冻结为研究参考，
不把历史仓位和盈亏带入观察段。每日更新仍是全量重跑：保留上线前的指标预热行情，
但模拟交易只从上线日开始，确保每日补跑与当日重算一致。
"""

from __future__ import annotations

import logging
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd

from aquest.backtest.performance import PerformanceAnalyzer
from aquest.coercion import as_finite_float as _finite_or_none
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_history import (
    STRATEGY_TRACKING_ACTIVE,
    TRACKING_PHASE_POST,
    TRACKING_PHASE_PRE,
)
from aquest.portfolio_backtest.models import (
    PortfolioBacktestConfig,
    PortfolioBacktestReport,
)
from aquest.portfolio_backtest.service import PortfolioBacktestProgressCallback
from aquest.statistics.deflated import daily_returns, min_track_record_length
from aquest.web.schemas import PortfolioBacktestRequest

logger = logging.getLogger(__name__)

#: 观察段不到这么多交易日，连描述性指标都不可靠——页面要标注而不是当成结论。
#:
#: 注意它管的是「数据太少，描述都做不了」，和 MinTRL（``min_track_record_length``）
#: 管的是两件事：后者回答「够不够谈显著」，答案经常是「还要好几年」，那不是错误
#: 而是进度。样本少于这个数时连偏度峰度都估不出来，MinTRL 一律不给。
MIN_OBSERVATION_BARS = 20

#: 分段成交明细一次最多返回多少笔。一年几百笔成交是常态，全量塞进接口里既慢
#: 又没人看；超出就如实给出总数和"还有 N 笔"，不装作这就是全部。
MAX_TRADES_PER_SEGMENT = 200

_SEGMENT_PERFORMANCE_KEYS = (
    "total_return",
    "annual_return",
    "max_drawdown",
    "sharpe",
    "volatility",
    "calmar",
    "start_cash",
    "end_value",
)
#: 算衰减比的指标。回撤是"越小越好"，比值会反过来误导（0.5 倍回撤看起来像
#: 变差其实是变好），所以不进这个列表，页面上单独给绝对值。
_DECAY_KEYS = ("annual_return", "sharpe")
_TRACKING_RESEARCH_KEY = "tracking_research"
_TRACKING_ACCOUNT_MODE_KEY = "account_mode"
_FLAT_TRACKING_ACCOUNT_MODE = "flat_from_launch"

_EMPTY_TRADES = pd.DataFrame(
    columns=[
        "datetime",
        "direction",
        "size",
        "price",
        "commission",
        "slippage",
        "pnl",
        "cost_basis",
        "rejected",
    ]
)


class TrackingRunner(Protocol):
    """The slice of the portfolio service tracking needs."""

    def run(
        self,
        config: PortfolioBacktestConfig,
        progress_callback: PortfolioBacktestProgressCallback | None = None,
    ) -> PortfolioBacktestReport | dict[str, object]: ...


@dataclass(frozen=True)
class TrackedSegment:
    """一段窗口（研究段或观察段）的绩效摘要。"""

    start_date: str
    end_date: str
    bars: int
    performance: Mapping[str, float | None]

    def to_dict(self) -> dict[str, object]:
        return {
            "start_date": self.start_date,
            "end_date": self.end_date,
            "bars": self.bars,
            "performance": dict(self.performance),
        }


@dataclass(frozen=True)
class TrackedObservation:
    """One trading day of the observation window."""

    trade_date: int
    equity: float
    cash: float
    positions_count: int
    benchmark_value: float | None
    drawdown: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "trade_date": self.trade_date,
            "equity": self.equity,
            "cash": self.cash,
            "positions_count": self.positions_count,
            "benchmark_value": self.benchmark_value,
            "drawdown": self.drawdown,
        }


@dataclass(frozen=True)
class TrackingSnapshot:
    """Everything one strategy's tracking page needs."""

    strategy_id: str
    tracking_status: str
    launched_at: int | None
    last_tracked_date: int | None
    last_error: str
    observations: tuple[TrackedObservation, ...]
    research: TrackedSegment | None
    observation: TrackedSegment | None
    decay: Mapping[str, float | None]
    benchmark_performance: Mapping[str, float | None] | None
    excess_annual_return: float | None
    #: 分段成交明细。``before`` 是上线前（研究段）的成交，``after`` 是上线后
    #: 真正样本外发生的成交——后者才是"它上线之后到底干了什么"的证据，所以
    #: 页面上把它放在前面、默认展开。
    trades: Mapping[str, object]
    #: 下一交易日计划。下线后是 None：过期的单子挂在页面上比没有更糟。
    next_plan: Mapping[str, object] | None
    #: 观察段够不够长到可以谈"衰减"。前端必须据此标注，不能装作是结论。
    observation_is_short: bool
    #: 最小跟踪记录长度（MinTRL）：按观察段目前的表现，还要多少个交易日才能在
    #: 95% 下说"它显著为正"。``None`` 是算不出来（观察段太短、零波动、或者平均
    #: 收益不为正），不是"不需要"。它通常远大于观察段长度——那不是错误，是进度。
    min_track_record_length: float | None
    #: 最近一次成功重算时的账户与持仓指标快照。旧追踪没有快照时为 None。
    current_state: Mapping[str, object] | None
    #: 最近行情日的信息型候选扫描，与 next_plan 分开保存。
    today_candidates: Mapping[str, object] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "strategy_id": self.strategy_id,
            "tracking_status": self.tracking_status,
            "launched_at": self.launched_at,
            "last_tracked_date": self.last_tracked_date,
            "last_error": self.last_error,
            "observations": [row.to_dict() for row in self.observations],
            "research": self.research.to_dict() if self.research else None,
            "observation": self.observation.to_dict() if self.observation else None,
            "decay": dict(self.decay),
            "benchmark_performance": (
                dict(self.benchmark_performance) if self.benchmark_performance else None
            ),
            "excess_annual_return": self.excess_annual_return,
            "trades": dict(self.trades),
            "next_plan": dict(self.next_plan) if self.next_plan is not None else None,
            "observation_is_short": self.observation_is_short,
            "min_track_record_length": self.min_track_record_length,
            "current_state": dict(self.current_state) if self.current_state is not None else None,
            "today_candidates": (
                dict(self.today_candidates) if self.today_candidates is not None else None
            ),
        }


def _date_key(value: object) -> int:
    """``"2026-09-01"`` or ``20260901`` -> ``20260901``."""

    text = str(value).strip()
    if len(text) == 8 and text.isdigit():
        return int(text)
    return int(text.replace("-", ""))


def _date_text(trade_date: int) -> str:
    text = str(int(trade_date))
    return f"{text[:4]}-{text[4:6]}-{text[6:]}"


def _number(value: object) -> float:
    """Coerce one decoded row field to a finite float, defaulting to zero.

    这些值来自我们自己刚写进库的行，理论上都干净。但一个 NaN 混进曲线就会一路
    画到页面上，而持久化的东西事后很难挽回，所以还是逐个兜住。
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    number = float(value)
    return number if np.isfinite(number) else 0.0


def _equity_rows(
    report: Mapping[str, object],
) -> tuple[tuple[int, float, float, int], ...]:
    """``(date, total, cash, positions_count)`` per row, oldest first."""

    curve = report.get("equity_curve")
    if not isinstance(curve, (list, tuple)):
        return ()
    rows: list[tuple[int, float, float, int]] = []
    for row in curve:
        if not isinstance(row, Mapping):
            continue
        try:
            trade_date = _date_key(row.get("date"))
        except (TypeError, ValueError):
            continue
        rows.append(
            (
                trade_date,
                _finite_or_none(row.get("total")) or 0.0,
                _finite_or_none(row.get("cash")) or 0.0,
                int(_finite_or_none(row.get("positions_count")) or 0),
            )
        )
    return tuple(rows)


def _benchmark_ratio(report: Mapping[str, object], launched_at: int) -> dict[int, float]:
    """把基准归一到上线日，得到从该日开始的同期买入持有曲线。"""

    benchmark = report.get("benchmark")
    if not isinstance(benchmark, Mapping):
        return {}
    dates_raw = benchmark.get("dates")
    totals_raw = benchmark.get("totals")
    if not isinstance(dates_raw, (list, tuple)) or not isinstance(totals_raw, (list, tuple)):
        return {}
    try:
        dates = [int(value) for value in dates_raw]
        totals = [float(value) for value in totals_raw]
    except (TypeError, ValueError):
        return {}
    if len(dates) != len(totals) or not dates:
        return {}
    index = bisect_left(dates, launched_at)
    if index >= len(dates):
        return {}
    base = totals[index]
    if not np.isfinite(base) or base <= 0:
        return {}
    return {dates[i]: totals[i] / base for i in range(index, len(dates))}


def _trades_frame(
    report: Mapping[str, object],
    *,
    since: int,
) -> pd.DataFrame:
    """Trades inside one window, shaped for ``PerformanceAnalyzer``."""

    trades = report.get("trades")
    if not isinstance(trades, (list, tuple)):
        return _EMPTY_TRADES
    rows: list[dict[str, object]] = []
    for trade in trades:
        if not isinstance(trade, Mapping):
            continue
        try:
            trade_date = _date_key(trade.get("date"))
        except (TypeError, ValueError):
            continue
        if trade_date < since:
            continue
        rows.append(
            {
                "datetime": trade_date,
                "direction": str(trade.get("direction") or ""),
                "size": _finite_or_none(trade.get("size")) or 0.0,
                "price": _finite_or_none(trade.get("price")) or 0.0,
                "commission": (
                    (_finite_or_none(trade.get("commission")) or 0.0)
                    + (_finite_or_none(trade.get("stamp_tax")) or 0.0)
                ),
                "slippage": _finite_or_none(trade.get("slippage")) or 0.0,
                "pnl": _finite_or_none(trade.get("pnl")) or 0.0,
                "cost_basis": _finite_or_none(trade.get("cost_basis")) or 0.0,
                "rejected": bool(trade.get("rejected", False)),
            }
        )
    if not rows:
        return _EMPTY_TRADES
    return pd.DataFrame(rows)


def _performance(totals: Sequence[float], trades: pd.DataFrame) -> Mapping[str, float | None]:
    if len(totals) < 2:
        return {key: None for key in _SEGMENT_PERFORMANCE_KEYS}
    frame = pd.DataFrame({"total": np.asarray(totals, dtype=float)})
    computed = PerformanceAnalyzer(frame, trades).compute()
    return {key: _finite_or_none(computed.get(key)) for key in _SEGMENT_PERFORMANCE_KEYS}


def _decay(
    research: TrackedSegment | None,
    observation: TrackedSegment | None,
) -> Mapping[str, float | None]:
    """观察段 / 研究段。只在这个比值真能说明问题时才给数。

    分母为 0 不用说了。分母为**负**同样不能除：研究段年化 -35%、观察段
    -1.8%，相除得到 +0.05 倍，页面上会读成"只剩 5%，彻底失效"，而事实是
    亏损大幅收窄、变好了。一个会让人得出相反结论的数字比不给更糟，所以
    分母 ≤ 0 时一律给 None（前端显示"—"，两段数值并列摆着，自己看）。
    """

    ratios: dict[str, float | None] = {}
    for key in _DECAY_KEYS:
        base = research.performance.get(key) if research else None
        current = observation.performance.get(key) if observation else None
        if base is None or current is None or base <= 1e-12:
            ratios[key] = None
        else:
            ratios[key] = float(current) / float(base)
    return ratios


def build_observations(
    report: Mapping[str, object],
    *,
    launched_at: int,
) -> tuple[TrackedObservation, ...]:
    """Cut a report down to its launch-day seed and subsequent observations."""

    rows = [row for row in _equity_rows(report) if row[0] >= launched_at]
    if not rows:
        return ()
    benchmark = _benchmark_ratio(report, launched_at)
    base_equity = rows[0][1]
    observations: list[TrackedObservation] = []
    peak = rows[0][1]
    for trade_date, total, cash, count in rows:
        peak = max(peak, total)
        ratio = benchmark.get(trade_date)
        benchmark_value = None if ratio is None else base_equity * ratio
        drawdown = (peak - total) / peak if peak > 0 else 0.0
        observations.append(
            TrackedObservation(
                trade_date=trade_date,
                equity=total,
                cash=cash,
                positions_count=count,
                benchmark_value=benchmark_value,
                drawdown=drawdown,
            )
        )
    return tuple(observations)


def build_segments(
    report: Mapping[str, object],
    *,
    launched_at: int,
) -> tuple[TrackedSegment | None, TrackedSegment | None]:
    """Split one report at the launch date; the date row belongs to both windows."""

    before = [row for row in _equity_rows(report) if row[0] <= launched_at]
    after = [row for row in _equity_rows(report) if row[0] >= launched_at]
    research = _segment(before, report, since=min(before[0][0], launched_at)) if before else None
    observation = _segment(after, report, since=launched_at) if after else None
    return research, observation


def _segment(
    rows: list[tuple[int, float, float, int]],
    report: Mapping[str, object],
    *,
    since: int,
) -> TrackedSegment | None:
    if len(rows) < 2:
        return None
    trades = _trades_frame(report, since=since)
    return TrackedSegment(
        start_date=_date_text(rows[0][0]),
        end_date=_date_text(rows[-1][0]),
        bars=len(rows),
        performance=_performance([row[1] for row in rows], trades),
    )


def _trade_rows(
    report: Mapping[str, object],
    *,
    launched_at: int,
    include_launch_day: bool = True,
    force_phase: str | None = None,
) -> list[dict[str, object]]:
    """把成交记录摊平成待落库的行，并按上线日判定归属哪一段。

    默认沿用旧追踪口径（成交日 >= 上线日）。从空仓上线的新追踪在上线日收盘建点，
    所以当日成交不能算成上线后的交易；研究回放的历史成交则可强制归入研究段。
    """

    trades = report.get("trades")
    if not isinstance(trades, (list, tuple)):
        return []
    rows: list[dict[str, object]] = []
    for trade in trades:
        if not isinstance(trade, Mapping):
            continue
        try:
            trade_date = _date_key(trade.get("date"))
        except (TypeError, ValueError):
            continue
        is_after_launch = (
            trade_date >= launched_at if include_launch_day else trade_date > launched_at
        )
        phase = force_phase or (TRACKING_PHASE_POST if is_after_launch else TRACKING_PHASE_PRE)
        rows.append(
            {
                "trade_date": trade_date,
                "phase": phase,
                "direction": str(trade.get("direction") or ""),
                "market": str(trade.get("market") or ""),
                "code": str(trade.get("code") or ""),
                "name": str(trade.get("name") or ""),
                "size": _finite_or_none(trade.get("size")) or 0.0,
                "price": _finite_or_none(trade.get("price")) or 0.0,
                "pnl": _finite_or_none(trade.get("pnl")) or 0.0,
                "signal_date": trade.get("signal_date"),
                "commission": _finite_or_none(trade.get("commission")),
                "stamp_tax": _finite_or_none(trade.get("stamp_tax")),
                "slippage": _finite_or_none(trade.get("slippage")),
                "cost_basis": _finite_or_none(trade.get("cost_basis")),
                "reason": str(trade.get("reason") or ""),
            }
        )
    return rows


def _uses_flat_tracking_account(record: Mapping[str, object]) -> bool:
    summary = record.get("summary")
    research = summary.get(_TRACKING_RESEARCH_KEY) if isinstance(summary, Mapping) else None
    return (
        isinstance(research, Mapping)
        and research.get(_TRACKING_ACCOUNT_MODE_KEY) == _FLAT_TRACKING_ACCOUNT_MODE
    )


def _classify_trades_from_launch(
    rows: Sequence[Mapping[str, object]], launched_at: int
) -> list[dict[str, object]]:
    """Reclassify retained trade rows when a flat tracking session is restarted."""

    classified: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        try:
            trade_date = _date_key(item.get("trade_date"))
        except (TypeError, ValueError):
            continue
        item["phase"] = TRACKING_PHASE_POST if trade_date > launched_at else TRACKING_PHASE_PRE
        classified.append(item)
    return classified


def _split_trades(
    rows: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """按段切开，每段只留最近若干笔并如实给出总数。

    倒序（最近在前）：明细是给"它最近做了什么"看的，不是给"从头复盘"看的——
    真要复盘去看导出。
    """

    def pack(phase: str) -> dict[str, object]:
        picked = [row for row in rows if row.get("phase") == phase]
        newest_first = list(reversed(picked))
        return {
            "rows": [dict(row) for row in newest_first[:MAX_TRADES_PER_SEGMENT]],
            "total": len(newest_first),
            "truncated": len(newest_first) > MAX_TRADES_PER_SEGMENT,
        }

    return {
        "before": pack(TRACKING_PHASE_PRE),
        "after": pack(TRACKING_PHASE_POST),
        "limit": MAX_TRADES_PER_SEGMENT,
    }


def _report_payload(result: PortfolioBacktestReport | Mapping[str, object]) -> Mapping[str, object]:
    if isinstance(result, PortfolioBacktestReport):
        return result.to_dict()
    return dict(result)


def _tracking_state(report: Mapping[str, object]) -> dict[str, object]:
    """Persist the two latest detail blocks without duplicating the full report."""

    current = report.get("current_state")
    candidates = report.get("today_candidates")
    return {
        "current_state": dict(current) if isinstance(current, Mapping) else None,
        "today_candidates": dict(candidates) if isinstance(candidates, Mapping) else None,
    }


def _stored_tracking_state(record: Mapping[str, object], key: str) -> Mapping[str, object] | None:
    state = record.get("tracking_state")
    value = state.get(key) if isinstance(state, Mapping) else None
    return value if isinstance(value, Mapping) else None


class StrategyTrackingService:
    """Put strategies online and replay them against newer market data.

    ``launch`` 用策略固化的历史区间冻结研究参考，再从最新行情日以初始资金、空仓
    启动观察账户。新模式下，``refresh`` 每次从上线日全量重跑；上线前行情只用于
    指标预热。没有新模式标记的既有追踪继续使用旧口径，避免静默改写已有观察记录。
    """

    def __init__(
        self,
        *,
        store: MarketDataStore,
        runner: TrackingRunner,
        available_until: Callable[[], str | None] | None = None,
    ) -> None:
        self._store = store
        self._runner = runner
        # 默认问行情库，但允许注入：调度器要能先确认"今天的数据到了没"，
        # 测试也不该被迫造一个有几千万行日线的库。
        self._available_until = available_until or (lambda: self._store.status().data_end)

    def launch(self, strategy_id: str) -> TrackingSnapshot:
        """Freeze the saved backtest as reference and start a flat account today."""

        record = self._read(strategy_id)
        request = self._request(record)
        latest_raw = self._available_until()
        if not latest_raw:
            raise ValueError("行情库里没有可用于启动策略追踪的交易日")
        launched_at = _date_key(latest_raw)
        research_end = _date_key(request["end_date"])
        if launched_at < research_end:
            raise ValueError("最新行情早于策略回测结束日，请先同步行情再启动追踪")

        # 历史回测只作为研究参考，按保存时固化的区间重放并冻结。
        research_report = _report_payload(self._run(request, _date_text(research_end)))
        research, _ = build_segments(research_report, launched_at=research_end)
        summary = self._research_summary(record, research)
        summary_payload: dict[str, object] = {}
        if summary is not None:
            summary_payload = dict(summary)
        else:
            existing_summary = record.get("summary")
            if isinstance(existing_summary, Mapping):
                summary_payload = dict(existing_summary)
        research_payload = summary_payload.get(_TRACKING_RESEARCH_KEY)
        research_payload = dict(research_payload) if isinstance(research_payload, Mapping) else {}
        research_payload[_TRACKING_ACCOUNT_MODE_KEY] = _FLAT_TRACKING_ACCOUNT_MODE
        summary_payload[_TRACKING_RESEARCH_KEY] = research_payload

        # start_date 会触发回测引擎读取预热 K 线，但模拟器只在上线日建立账户，
        # 初始状态自然是 initial_cash + 空仓。
        tracking_request = self._tracking_request(request, launched_at)
        tracking_report = _report_payload(self._run(tracking_request, _date_text(launched_at)))
        observations = build_observations(tracking_report, launched_at=launched_at)
        if not observations or observations[0].trade_date != launched_at:
            raise ValueError("上线日没有可用于启动追踪的行情")

        started = self._store.start_strategy_tracking(
            strategy_id,
            launched_at=launched_at,
            seed_points=[row.to_dict() for row in observations[:1]],  # 空仓账户的上线日初始点
        )
        if started is not None:
            plan = tracking_report.get("next_plan")
            saved = self._store.save_tracking_points(
                strategy_id,
                points=[row.to_dict() for row in observations[:1]],
                trades=[
                    *_trade_rows(
                        research_report,
                        launched_at=launched_at,
                        force_phase=TRACKING_PHASE_PRE,
                    ),
                    *_trade_rows(
                        tracking_report,
                        launched_at=launched_at,
                        include_launch_day=False,
                    ),
                ],
                plan=plan if isinstance(plan, Mapping) and plan else None,
                last_tracked_date=launched_at,
                summary=summary_payload,
                tracking_state=_tracking_state(tracking_report),
            )
            if saved == 0:
                return self.snapshot(strategy_id)
        return self.snapshot(strategy_id)

    def stop(self, strategy_id: str) -> TrackingSnapshot:
        """Go offline. Observations already made are kept."""

        self._store.stop_strategy_tracking(strategy_id)
        return self.snapshot(strategy_id)

    def refresh(self, strategy_id: str) -> TrackingSnapshot:
        """Replay up to the newest market day and append whatever is missing.

        幂等：同一天跑几次结果都一样。可补跑：机器关机漏了几天，开机后跑一次
        就把整段补齐——因为每次都是从头跑到最新。
        """

        record = self._read(strategy_id)
        if record.get("tracking_status") != STRATEGY_TRACKING_ACTIVE:
            raise ValueError("策略尚未上线")
        launched_at = _read_launched_at(record)
        if launched_at is None:
            raise ValueError("策略尚未上线")
        latest_raw = self._available_until()
        if not latest_raw:
            return self._failed(strategy_id, "行情库里没有可用于追踪的行情")
        latest = _date_key(latest_raw)
        if launched_at >= latest:
            # 上线日之后还没有新的交易日。这不是失败，也不需要重跑。
            return self.snapshot(strategy_id)
        try:
            flat_account = _uses_flat_tracking_account(record)
            request = self._request(record)
            if flat_account:
                request = self._tracking_request(request, launched_at)
            report = self._run(request, _date_text(latest))
        except Exception as exc:  # noqa: BLE001 - 追踪失败不能把整个后台带走
            logger.exception("策略追踪重算失败: %s", strategy_id)
            self._store.finish_strategy_tracking(strategy_id, error=str(exc)[:500])
            return self.snapshot(strategy_id)

        report_payload = _report_payload(report)
        observations = build_observations(report_payload, launched_at=launched_at)
        research, observation = build_segments(report_payload, launched_at=launched_at)
        if not observations:
            return self._failed(strategy_id, "重算结果里没有上线日之后的交易日")
        try:
            summary = None if flat_account else self._research_summary(record, research)
            plan = report_payload.get("next_plan")
            trade_rows = _trade_rows(
                report_payload,
                launched_at=launched_at,
                include_launch_day=not flat_account,
            )
            if flat_account:
                prior_trades = _classify_trades_from_launch(
                    self._store.list_tracking_trades(strategy_id), launched_at
                )
                trade_rows = [
                    *(row for row in prior_trades if row.get("phase") == TRACKING_PHASE_PRE),
                    *trade_rows,
                ]
            saved = self._store.save_tracking_points(
                strategy_id,
                points=[row.to_dict() for row in observations],
                trades=trade_rows,
                plan=plan if isinstance(plan, Mapping) and plan else None,
                last_tracked_date=observations[-1].trade_date,
                summary=summary if research is not None else None,
                tracking_state=_tracking_state(report_payload),
            )
            if saved == 0:
                return self.snapshot(strategy_id)
        except Exception as exc:  # noqa: BLE001 - 写失败必须在库里留痕再上抛
            # 只上抛的话库里 `last_error` 仍是空的、`last_tracked_date` 停在旧值，
            # 界面上是「一切正常、只是没更新」——日志里的原因没人会去看。
            logger.exception("策略追踪写入失败: %s", strategy_id)
            self._store.finish_strategy_tracking(strategy_id, error=str(exc)[:500])
            raise
        return self.snapshot(strategy_id)

    def snapshot(self, strategy_id: str, *, include_trades: bool = True) -> TrackingSnapshot:
        """Read the last computed state without spending any CPU."""

        return self._snapshot_from_record(
            strategy_id,
            self._read(strategy_id),
            include_trades=include_trades,
            include_details=True,
        )

    def summary_snapshot(self, record: Mapping[str, object]) -> TrackingSnapshot:
        """Reuse the listed strategy metadata and skip details served by separate endpoints."""
        return self._snapshot_from_record(
            str(record["strategy_id"]), record, include_trades=False, include_details=False
        )

    def _snapshot_from_record(
        self,
        strategy_id: str,
        record: Mapping[str, object],
        *,
        include_trades: bool,
        include_details: bool,
    ) -> TrackingSnapshot:
        launched_at = _read_launched_at(record)
        flat_account = _uses_flat_tracking_account(record)
        rows = (
            self._store.list_tracking_points(
                strategy_id,
                since=launched_at if flat_account else None,
            )
            if launched_at
            else []
        )
        observations = tuple(
            TrackedObservation(
                trade_date=int(_number(row["trade_date"])),
                equity=_number(row["equity"]),
                cash=_number(row["cash"]),
                positions_count=int(_number(row["positions_count"])),
                benchmark_value=(
                    None if row["benchmark_value"] is None else _number(row["benchmark_value"])
                ),
                drawdown=None if row["drawdown"] is None else _number(row["drawdown"]),
            )
            for row in rows
        )
        research = _research_from_summary(record.get("summary"))
        observation = self._observation_segment(observations)
        benchmark = self._benchmark_performance(observations)
        stored_trades = (
            self._store.list_tracking_trades(strategy_id) if launched_at and include_trades else []
        )
        if launched_at and flat_account:
            stored_trades = _classify_trades_from_launch(stored_trades, launched_at)
        return TrackingSnapshot(
            strategy_id=str(strategy_id),
            tracking_status=str(record.get("tracking_status") or "off"),
            launched_at=launched_at,
            last_tracked_date=_optional_int(record.get("last_tracked_date")),
            last_error=str(record.get("last_error") or ""),
            observations=observations,
            research=research,
            observation=observation,
            trades=_split_trades(stored_trades),
            next_plan=self._store.read_tracking_plan(strategy_id),
            decay=_decay(research, observation),
            benchmark_performance=benchmark,
            excess_annual_return=_excess(observation, benchmark),
            # 上线日是账户初始资金基点，不是收益观察日，所以阈值要 +1。
            observation_is_short=len(observations) < MIN_OBSERVATION_BARS + 1,
            min_track_record_length=_min_track_record_length(observations),
            current_state=_stored_tracking_state(record, "current_state")
            if include_details
            else None,
            today_candidates=_stored_tracking_state(record, "today_candidates")
            if include_details
            else None,
        )

    # ------------------------------------------------------------------

    def _read(self, strategy_id: str) -> Mapping[str, object]:
        record = self._store.read_strategy(strategy_id)
        if record is None:
            raise ValueError("策略不存在")
        request = record.get("request")
        if not isinstance(request, Mapping) or not request.get("end_date"):
            raise ValueError("策略缺少可追踪的回测配置")
        return record

    @staticmethod
    def _request(record: Mapping[str, object]) -> Mapping[str, object]:
        request = record.get("request")
        return request if isinstance(request, Mapping) else {}

    @staticmethod
    def _tracking_request(request: Mapping[str, object], launched_at: int) -> Mapping[str, object]:
        payload = dict(request)
        payload["start_date"] = _date_text(launched_at)
        return payload

    def _run(self, request: Mapping[str, object], end_date: str) -> Mapping[str, object]:
        payload = dict(request)
        payload["date_mode"] = "custom"
        payload["end_date"] = end_date
        config = PortfolioBacktestRequest.model_validate(payload).to_config()
        return _report_payload(self._runner.run(config))

    def _research_summary(
        self,
        record: Mapping[str, object],
        research: TrackedSegment | None,
    ) -> Mapping[str, object] | None:
        """Research performance is stored once and never recomputed again."""

        if research is None:
            return None
        existing = record.get("summary")
        summary = dict(existing) if isinstance(existing, Mapping) else {}
        summary[_TRACKING_RESEARCH_KEY] = research.to_dict()
        return summary

    def _failed(self, strategy_id: str, message: str) -> TrackingSnapshot:
        self._store.finish_strategy_tracking(strategy_id, error=message)
        return self.snapshot(strategy_id)

    @staticmethod
    def _observation_segment(
        observations: Sequence[TrackedObservation],
    ) -> TrackedSegment | None:
        if len(observations) < 2:
            return None
        return TrackedSegment(
            start_date=_date_text(observations[0].trade_date),
            end_date=_date_text(observations[-1].trade_date),
            bars=len(observations),
            performance=_performance([row.equity for row in observations], _EMPTY_TRADES),
        )

    @staticmethod
    def _benchmark_performance(
        observations: Sequence[TrackedObservation],
    ) -> Mapping[str, float | None] | None:
        """同期基准的绩效：用来回答"这几个月它跑赢躺平了吗"。"""

        values = [row.benchmark_value for row in observations if row.benchmark_value is not None]
        if len(values) < 2:
            return None
        return _performance(values, _EMPTY_TRADES)


def _min_track_record_length(
    observations: Sequence[TrackedObservation],
) -> float | None:
    """观察段还要多久才谈得上显著。

    样本少于 ``MIN_OBSERVATION_BARS`` 时直接不给：偏度和峰度是三四阶矩，二十来个
    点估出来的值能把 MinTRL 从几百翻到几千，给一个数只会让人以为它算准了。
    """

    returns = daily_returns([row.equity for row in observations])
    if len(returns) < MIN_OBSERVATION_BARS:
        return None
    return min_track_record_length(returns)


def _read_launched_at(record: Mapping[str, object]) -> int | None:
    raw = record.get("launched_at")
    if not raw:
        return None
    try:
        return _date_key(raw)
    except (TypeError, ValueError):
        return None


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _research_from_summary(summary: object) -> TrackedSegment | None:
    """研究段从上线的摘要里读回来——它冻结过，不需要重算。"""

    if not isinstance(summary, Mapping):
        return None
    payload = summary.get(_TRACKING_RESEARCH_KEY)
    if not isinstance(payload, Mapping):
        return None
    performance = payload.get("performance")
    if not isinstance(performance, Mapping):
        return None
    return TrackedSegment(
        start_date=str(payload.get("start_date") or ""),
        end_date=str(payload.get("end_date") or ""),
        bars=int(_optional_int(payload.get("bars")) or 0),
        performance={
            key: _finite_or_none(value)
            for key, value in performance.items()
            if isinstance(key, str)
        },
    )


def _excess(
    observation: TrackedSegment | None,
    benchmark: Mapping[str, float | None] | None,
) -> float | None:
    if observation is None or benchmark is None:
        return None
    strategy = observation.performance.get("annual_return")
    baseline = benchmark.get("annual_return")
    if strategy is None or baseline is None:
        return None
    return float(strategy) - float(baseline)


__all__ = [
    "MIN_OBSERVATION_BARS",
    "StrategyTrackingService",
    "TrackingRunner",
    "TrackedObservation",
    "TrackedSegment",
    "TrackingSnapshot",
    "build_observations",
    "build_segments",
]
