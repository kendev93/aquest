"""Incremental full-universe research using the existing individual-stock pipeline."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from bisect import bisect_left
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Lock, local
from typing import Literal, NamedTuple, cast

import numpy as np
import pandas as pd

from aquest.backtest.models import BacktestConfig
from aquest.backtest.service import BacktestService
from aquest.backtest.trades import count_closed_trades
from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.concurrency import visible_cpu_count
from aquest.errors import error_reason
from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.indicators.cache import frame_fingerprint
from aquest.individual_research.metrics import MIN_HOLDOUT_TRADES, MIN_VALIDATION_TRADES
from aquest.individual_research.models import IndividualResearchConfig
from aquest.individual_research.search_policy import CANDIDATE_LIMIT
from aquest.individual_research.service import (
    IndividualStockResearchService,
    InsufficientResearchHistoryError,
)
from aquest.market_data.adapter import BatchMarketDataAdapter
from aquest.market_data.adjustment import CorporateAction, mark_adjusted
from aquest.market_data.dates import parse_iso_date
from aquest.market_data.models import StockRef
from aquest.market_data.risk_warning import is_risk_warning_symbol
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import RESEARCH_START, MarketDataStoreError
from aquest.market_data.sync_session import shanghai_now
from aquest.portfolio_backtest.benchmark import curve_performance
from aquest.portfolio_backtest.models import HOLDING_RISK_FIELDS, PortfolioBacktestConfig
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.runtime_settings import int_setting
from aquest.screening.engine import evaluate_rule_group
from aquest.screening.jobs import TaskCancelledError
from aquest.screening.rules import RuleGroup
from aquest.strategy_discovery.candidates import DEFAULT_MAX_HOLD_DAYS
from aquest.strategy_discovery.catalog import IndicatorCatalog, default_indicator_catalog
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget
from aquest.strategy_pool.phase_timing import PhaseTimings
from aquest.web.schemas.screening import RuleGroupRequest

from .quality import (
    DEGRADATION_RECHECK_DAYS,
    WEAK_STRATEGY_CONFIRM_DAYS,
    benchmark_full_return,
    fresh_quality_inputs,
    post_launch_degraded,
    recent_degraded,
    research_end_from_entry,
    strategy_is_weak,
    weak_confirmation_days,
    weak_strategy_reasons,
    weak_strategy_recheck_days,
)
from .resources import (
    EVALUATION_WORKER_MEMORY_BYTES,
    POOL_RAMP_INTERVAL_SECONDS,
    PoolConcurrencyRamp,
    cpu_bounded_worker_count,
    estimate_ticker_working_set_bytes,
    get_cpu_load_average_1m,
    memory_bounded_worker_count,
    memory_status,
    pool_evaluation_budget_capacity,
    pool_evaluation_worker_count,
    pool_worker_cap,
)
from .selection import common_calendar_windows, summarize_objective_winners
from .signal_session import resolve_signal_session
from .store import StrategyPoolStore
from .tracking_store import PoolTrackingStore

PoolObjective = Literal["annual_return", "sharpe"]
PoolProgressCallback = Callable[[int, int, str, Mapping[str, object] | None], None]
PoolEntryWriter = Callable[[Mapping[str, object]], None]
#: backend 落库与跟踪快照都要独占整个行情库，研究进程这时连只读句柄都拿不到。等到预算
#: 用尽（worker 侧默认 25 秒）就抛错——以前这会把这只标的几十到几百秒的已完成研究直接
#: 扔掉：2026-10-19 一轮里 16 只全是这么失败的。所以先退避重跑，重跑用尽才记失败。
_TRANSIENT_DB_RETRIES = 2
_TRANSIENT_DB_RETRY_SECONDS = (30.0, 90.0)
# v6：选优加了两道硬门槛（样本不足直接出局、平均持仓超上限出局，见
# strategy_pool.selection）；增量复用判定不再看行情指纹（每天同步都会新增
# 日线，指纹一变全部作废，增量永远等不到复用——2026-10-07 实测每天点增量都
# 从第一只重新跑），改为按「上次结论是什么、多久之前下的」跳过：ready/partial
# 直接复用，no_strategy 在 NO_STRATEGY_RECHECK_DAYS 天内复用、到期才重查一次，
# insufficient_history/failed 每次重查（理由见 _can_reuse）；ready 条目另有两种
# 重新寻优触发（2026-10-09 用户决策，见 _research_recheck_due）：自动候选
# 「样本不足 / 跑输基准」超 21 天、上线后衰减（满 60 个交易日且上线后跑输
# 同窗口基准 10%+）；策略年龄本身不再触发重研（2026-11-09 用户决策）；
# 研究窗口起点从 2015-01-05 裁到 RESEARCH_START（2016-01-01），2015 全年只作
# 指标预热。门槛与研究窗口都会改变存量条目的有效性，v5 语义下的条目在
# 下一次全市场重选时逐股重研究。复用节奏不影响研究结论本身，不参与指纹。
# 风控退出改到次日开盘成交、组合回放按标的执行最长持有天数、ATR 线改用 Wilder 平滑
# 且每标的 atr_period 真正生效：三者都会改变存量条目的绩效与排名，旧结果不可复用。
# v8：退出风控寻优的复杂度上限改为「继承的规则项数 + 三组风控参数」。之前沿用条件挖掘
# 那档 3，规则稍微复杂一点的标的永远没有候选能过约束，整只被记成「无可用策略」——存量
# no_strategy 条目里混着这类假阴性，必须重研究才能洗掉。
# v9：预热口径全市场统一。以前只有 2016 年后上市的标的让出自己的前 268 根做指标预热，
# 老票直接用 2015 全年——而 2015 只有 244 个交易日，实测没有一只标的能凑满 268（最多
# 244、中位 226），研究窗口开头那几十根是「冷指标」。现在所有标的都按「自身 268 根预热
# + 244 根样本 = 512 根」准入，老票的研究起点随之后移（约到 2016-02 下旬），全部存量
# 条目的绩效与排名都要重算一次才可比（2026-10-23 用户决策）。
MARKET_POOL_ALGORITHM_VERSION = "market-pool-v9"

#: 指标完全预热所需的最长 K 线根数（当前是 RSRS：18 根回归 + 250 根标准化）。
RESEARCH_WARMUP_BARS = FORMULA_REGISTRY.max_recommended_bars()
#: 预热之后至少保留一个完整交易年的研究样本。全市场统一按「自身 268 根预热 + 244 根
#: 样本 = 512 根」准入：老票在 2016-01-01 之前最多只有 244 根（2015 全年），补不满
#: 268，研究起点同样后移（2026-10-23 用户决策）。
MIN_RESEARCH_BARS = 244


def _mark_full_period_error(candidate: dict[str, object], code: str) -> None:
    """全区间回放失败时留下可判定的原因，不把「没算出来」伪装成 0 收益。

    只写稳定错误码；异常原文进日志，避免把内部路径/SQL 带进浏览器响应。
    """

    metrics = dict(_mapping(candidate.get("metrics")))
    candidate["metrics"] = {
        **metrics,
        "full_period": None,
        "full_period_error": code,
    }


def _entry_research_start(entry: Mapping[str, object] | None) -> date | None:
    """条目里自动候选实际使用的研究起点；老条目没有窗口信息时返回 None。"""

    if not entry:
        return None
    automatic = _mapping(entry.get("automatic_candidates"))
    for objective in ("annual_return", "sharpe"):
        candidate = _mapping(automatic.get(objective))
        split = _mapping(candidate.get("split_metadata"))
        observed = _mapping(split.get("observed_windows"))
        train = _mapping(observed.get("train")) or _mapping(split.get("train"))
        text = train.get("start_date") or train.get("start")
        if not isinstance(text, str):
            continue
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            continue
    return None


def _research_calendar_date(timestamp: datetime) -> date:
    # 策略池落库的无时区时间戳表示 UTC。
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return shanghai_now(timestamp).date()


#: 「没有策略」条目的重查节奏（自然日），可在设置页或通过
#: ``AQUEST_POOL_NO_STRATEGY_RECHECK_DAYS`` 调整。默认 7 天。


def no_strategy_recheck_days() -> int:
    """无策略标的的重查周期（自然日），每次判定时读取当前设置。"""

    return int_setting("pool_no_strategy_recheck_days")


#: 综合排行靠后的策略也定期重研：按每个目标内四项名次平均排名，取各自后
#: ``bottom_recheck_percent()``% 的并集（2026-11-18 用户决策）。绝对门槛（弱策略/
#: 上线后衰减）只能抓「水平差」，抓不到「横向垫底但绝对数还过得去」的那批。
def bottom_recheck_percent() -> int:
    """综合排行靠后策略纳入定期重研的比例。"""

    return min(100, int_setting("pool_bottom_recheck_percent"))


def bottom_recheck_days() -> int:
    """综合排行靠后策略的重研周期（自然日，从上次研究完成时间起算）。"""

    return int_setting("pool_bottom_recheck_days")


#: 参与排名的条目少于该数时不取后分位：几十只里的后 10% 只是一两只的噪声。
MIN_BOTTOM_RANK_ENTRIES = 20
#: 综合排行的四项，与信号面板「综合（年化·夏普·胜率·盈亏比 名次平均）」同一套。
COMPOSITE_METRICS = ("annual_return", "sharpe", "win_rate", "payoff_ratio")
_MIN_REPLACEMENT_REFERENCE_SIZE = 20
_MIN_COMPOSITE_REPLACEMENT_GAIN = 0.01

#: 「历史样本不足」中算不出确切日期的那一类（上市跨度已经够两年、但自己的 K 线
#: 仍凑不满 512 根——长期停牌或数据有洞）的重查节奏（自然日）。它跟 no_strategy
#: 一样依赖数据在长，但每天重查只会每天以同样的「不足」收场。2026-10-19 用户要求：
#: 能准确排期就排期，否则按 30 天重跑；排得出日期的用「首日 + 730 天」。
INSUFFICIENT_RECHECK_DAYS = 30

#: 重研不降级：新候选的验证段分数比旧候选低超过这些幅度时，保留旧候选。
#: 年化按 5 个百分点、夏普按 0.2；留出段总收益再差 10 个百分点也算明显变差。
#: 重研是为了替换走弱的结论，不是为了每天把仍在有效的策略换一遍；没有明显
#: 变差就沿用旧策略，避免刷新后反而丢了一个可用策略。
_CANDIDATE_VALIDATION_DOWNGRADE_MARGIN = {"annual_return": 0.05, "sharpe": 0.20}
_CANDIDATE_HOLDOUT_DOWNGRADE_MARGIN = 0.10

#: 全段复核的否决阈值：全段（训练 + 验证 + 留出）里 60% 是训练样本，新研究在
#: 训练段上的样本内拟合优势会系统性抬高分数，所以阈值放到验证段的两倍——只拦
#: 「差距大到不可能是噪声」的重研结果，避免验证段没差多少、全段明显走弱的新
#: 策略顶掉仍可用的旧策略（2026-11-26 用户要求）。
_CANDIDATE_FULL_PERIOD_DOWNGRADE_MARGIN = {"annual_return": 0.10, "sharpe": 0.40}

#: 研究准入的最低上市历史（自然日，按「首根已入库日线 → 研究终点」的跨度计），
#: 是 512 根 K 线的自然日近似：268 根预热约 13 个月 + 244 根研究样本约 12 个月。
#: 不满的标的：年线级指标整段是 NaN 或半值，训练/验证/留出三段加起来覆盖不了一个
#: 完整的市场周期，机械通过样本门槛选出的策略统计上不可信（2026-10-08 用户决策，
#: 两年口径 2026-10-23）。命中后按「历史样本不足」落库，并排期到「首日 + 730 天」
#: 自动回到增量队列（2026-10-19 用户要求）。真正决定够不够的是每只标的自己的 K 线
#: 根数（不足 512 根会在研究阶段被判不足），这道天数闸只用来提前拒绝与排期。
#: 手动单股研究不走此闸：那是显式指名的研究请求，用户自担其结论质量。
MIN_LISTING_HISTORY_DAYS = 730
POOL_PROGRESS_EMIT_INTERVAL_SECONDS = 1.5
STRATEGY_HOLDING_BATCH_SIZE = 100
STRATEGY_HOLDING_VIRTUAL_CASH = 1_000_000_000_000.0
logger = logging.getLogger(__name__)


class _TickerProgress:
    def __init__(
        self,
        *,
        index: int,
        total: int,
        symbol: str,
        name: str = "",
        callback: PoolProgressCallback | None,
        coordinator: _PoolProgressCoordinator | None = None,
    ) -> None:
        self._index = index
        self._total = total
        self._symbol = symbol
        self._name = name
        self._callback = callback
        self._coordinator = coordinator
        self._phase = "研究单只股票"
        self._phase_label = "准备开始"
        self._started_at: float | None = None
        self._work_details: dict[str, object] = {}

    def start(self) -> None:
        """Start the ticker clock when its worker begins, rather than while queued."""

        if self._started_at is not None:
            return
        self._started_at = time.time()
        self(0, 100)

    def __call__(self, current: int, total: int) -> None:
        if self._started_at is None:
            self._started_at = time.time()
        fraction = min(1.0, max(0.0, current / total if total else 1.0))
        if self._coordinator is not None:
            if fraction == 1.0:
                fraction = 0.99
                self._phase = "研究收尾"
                self._phase_label = "计算全区间指标"
            self._coordinator.ticker_progress(
                self._index,
                self._symbol,
                fraction,
                self._phase,
                self._phase_label,
                name=self._name,
                started_at=self._started_at,
                work_details=self._work_details,
            )
            return
        overall = (self._index - 1 + fraction) / max(1, self._total)
        if self._callback is not None:
            self._callback(
                min(self._total, self._index - 1 + (1 if fraction >= 1 else 0)),
                self._total,
                self._phase,
                {
                    "overall_progress": overall,
                    "symbol": self._symbol,
                    "ticker_progress": fraction,
                    "ticker_started_at": self._started_at,
                    "ticker_name": self._name,
                    "phase_label": self._phase_label,
                    "work_details": self._work_details,
                },
            )

    def report_detail(self, details: Mapping[str, object]) -> None:
        work = details.get("work_details")
        self._work_details = dict(work) if isinstance(work, Mapping) else {}
        phase = details.get("phase")
        label = details.get("phase_label")
        if isinstance(phase, str):
            self._phase = phase
        if isinstance(label, str):
            self._phase_label = label


class _PoolProgressCoordinator:
    """Serialize worker progress and aggregate independent ticker fractions."""

    def __init__(
        self,
        *,
        total_symbols: int,
        total_work: int,
        callback: PoolProgressCallback | None,
        maximum_workers: int,
        reused_symbols: int = 0,
        deferred_symbols: int = 0,
        next_eligible_date: str | None = None,
        timings: PhaseTimings | None = None,
    ) -> None:
        self._timings = timings
        self._total_symbols = total_symbols
        # 本轮被"还没够格"挡在队列外的标的：不占进度也不占预计时间，但要说清哪天回来。
        self._deferred_symbols = deferred_symbols
        self._next_eligible_date = next_eligible_date
        self._total_work = total_work
        self._callback = callback
        self._maximum_workers = maximum_workers
        self._memory_worker_limit = maximum_workers
        self._available_memory_mb: int | None = None
        self._cpu_worker_limit = maximum_workers
        self._cpu_load_average_1m: float | None = None
        self._visible_cpus = maximum_workers
        self._target_workers = 1
        self._estimated_worker_bytes = 0
        # 预扫描剔除的纯复用标的直接计入完成与跳过：前端「已完成」按
        # completed - skipped 计算，两个计数同起点才不会出现负数。
        self._completed = reused_symbols
        self._finished = 0
        self._skipped = reused_symbols
        self._failed = 0
        # 历史样本不足（多数是上市历史不够长）本轮不产出结果，也不该被算进"还要跑多久"。
        self._insufficient = 0
        self._fractions: dict[int, float] = {}
        self._active_symbols: dict[int, dict[str, object]] = {}
        self._last_emit_at = 0.0
        self._lock = Lock()

    def set_resource_budget(
        self,
        *,
        memory_worker_limit: int,
        available_bytes: int | None,
        cpu_worker_limit: int,
        cpu_load_average_1m: float | None,
        visible_cpus: int,
        target_workers: int = 1,
        estimated_worker_bytes: int = 0,
    ) -> None:
        with self._lock:
            self._memory_worker_limit = memory_worker_limit
            self._available_memory_mb = (
                max(0, available_bytes // (1024**2)) if available_bytes is not None else None
            )
            self._cpu_worker_limit = cpu_worker_limit
            self._cpu_load_average_1m = cpu_load_average_1m
            self._visible_cpus = visible_cpus
            self._target_workers = target_workers
            self._estimated_worker_bytes = estimated_worker_bytes

    def ticker_progress(
        self,
        index: int,
        symbol: str,
        fraction: float,
        phase: str,
        phase_label: str,
        *,
        name: str = "",
        started_at: float | None = None,
        work_details: Mapping[str, object] | None = None,
    ) -> None:
        with self._lock:
            if started_at is None:
                previous = self._active_symbols.get(index, {})
                started_at = cast(float, previous.get("started_at") or time.time())
            self._fractions[index] = fraction
            self._active_symbols[index] = {
                "symbol": symbol,
                "name": name,
                "started_at": started_at,
                "progress": fraction,
                "phase": phase,
                "phase_label": phase_label,
                "work_details": dict(work_details or {}),
            }
            now = time.monotonic()
            if now - self._last_emit_at < POOL_PROGRESS_EMIT_INTERVAL_SECONDS:
                return
            fractional_work = min(
                self._total_symbols,
                self._finished + sum(self._fractions.values()),
            )
            self._emit(
                int(fractional_work),
                phase,
                {
                    "overall_progress": fractional_work / max(1, self._total_work),
                    "current_symbol": symbol,
                    "phase_label": phase_label,
                    "completed_symbols": self._completed,
                    "failed_symbols": self._failed,
                    "insufficient_symbols": self._insufficient,
                    "deferred_insufficient_symbols": self._deferred_symbols,
                    "next_eligible_date": self._next_eligible_date,
                    "skipped_symbols": self._skipped,
                    "finished_symbols": self._finished,
                    "total_symbols": self._total_symbols,
                    "current_parallelism": len(self._fractions),
                    "active_symbols": [
                        dict(progress) for _, progress in sorted(self._active_symbols.items())
                    ],
                    "maximum_parallelism": self._maximum_workers,
                    "memory_worker_limit": self._memory_worker_limit,
                    "available_memory_mb": self._available_memory_mb,
                    "cpu_worker_limit": self._cpu_worker_limit,
                    "cpu_load_average_1m": self._cpu_load_average_1m,
                    "visible_cpus": self._visible_cpus,
                    "target_parallelism": self._target_workers,
                    "estimated_ticker_memory_mb": self._estimated_worker_bytes // (1024**2),
                    "ramp_interval_seconds": POOL_RAMP_INTERVAL_SECONDS,
                },
            )
            self._last_emit_at = now

    def finish(
        self,
        index: int,
        symbol: str,
        phase: str,
        *,
        skipped: bool = False,
        failed: bool = False,
        insufficient: bool = False,
    ) -> None:
        with self._lock:
            self._fractions.pop(index, None)
            self._active_symbols.pop(index, None)
            self._finished += 1
            if failed:
                self._failed += 1
            else:
                self._completed += 1
                if skipped:
                    self._skipped += 1
                if insufficient:
                    self._insufficient += 1
            self._emit(
                self._finished,
                phase,
                {
                    "overall_progress": self._finished / max(1, self._total_work),
                    "current_symbol": symbol,
                    "completed_symbols": self._completed,
                    "total_symbols": self._total_symbols,
                    "skipped_symbols": self._skipped,
                    "failed_symbols": self._failed,
                    "insufficient_symbols": self._insufficient,
                    "deferred_insufficient_symbols": self._deferred_symbols,
                    "next_eligible_date": self._next_eligible_date,
                    "finished_symbols": self._finished,
                    "current_parallelism": len(self._fractions),
                    "active_symbols": [
                        dict(progress) for _, progress in sorted(self._active_symbols.items())
                    ],
                    "maximum_parallelism": self._maximum_workers,
                    "memory_worker_limit": self._memory_worker_limit,
                    "available_memory_mb": self._available_memory_mb,
                    "cpu_worker_limit": self._cpu_worker_limit,
                    "cpu_load_average_1m": self._cpu_load_average_1m,
                    "visible_cpus": self._visible_cpus,
                    "target_parallelism": self._target_workers,
                    "estimated_ticker_memory_mb": self._estimated_worker_bytes // (1024**2),
                    "ramp_interval_seconds": POOL_RAMP_INTERVAL_SECONDS,
                },
            )
            self._last_emit_at = time.monotonic()

    def _emit(self, current: int, phase: str, metadata: Mapping[str, object]) -> None:
        if self._callback is None:
            return
        payload = dict(metadata)
        if self._timings is not None:
            snapshot = self._timings.snapshot()
            if snapshot:
                payload["phase_durations_ms"] = snapshot
        measurement = (
            self._timings.measure("progress_report_ms")
            if self._timings is not None
            else nullcontext()
        )
        with measurement:
            self._callback(current, self._total_work, phase, payload)


class MarketStrategyPoolService:
    """Research local A shares with memory-bounded concurrency and checkpoints."""

    def __init__(
        self,
        *,
        store: MarketDataStore,
        adapter: BatchMarketDataAdapter,
        individual_service: IndividualStockResearchService | None = None,
        backtest_service: BacktestService | None = None,
        pool_store: StrategyPoolStore | None = None,
        portfolio_service: PortfolioBacktestService | None = None,
        individual_service_factory: Callable[[], IndividualStockResearchService] | None = None,
        max_pool_workers: int | None = None,
        evaluation_worker_budget: EvaluationWorkerBudget | None = None,
    ) -> None:
        self._store = store
        self._adapter = adapter
        self._individual_service = individual_service
        self._backtest_service = backtest_service
        self._pool_store = pool_store
        self._portfolio_service = portfolio_service
        self._individual_service_factory = individual_service_factory
        self._research_local = local()
        self._evaluation_worker_budget = evaluation_worker_budget
        requested_pool_workers = (
            1
            if individual_service_factory is None
            else pool_worker_cap()
            if max_pool_workers is None
            else max_pool_workers
        )
        self._max_pool_workers = requested_pool_workers
        if self._max_pool_workers < 1:
            raise ValueError("全市场策略池最大并发数必须大于 0")

    def _individual_service_for_thread(self) -> IndividualStockResearchService:
        if self._individual_service_factory is None:
            if self._individual_service is None:
                raise ValueError("全市场策略池研究引擎未配置：这个实例只用于预扫描统计")
            return self._individual_service
        service = getattr(self._research_local, "service", None)
        if service is None:
            service = self._individual_service_factory()
            self._research_local.service = service
        return cast(IndividualStockResearchService, service)

    def _research_symbol(
        self,
        ref: StockRef,
        config: IndividualResearchConfig,
        *,
        job_id: str,
        mode: Literal["full", "single"],
        config_fingerprint: str,
        previous_market_fingerprint: str,
        progress: _TickerProgress,
        abort_check: Callable[[], bool] | None,
        timings: PhaseTimings,
    ) -> tuple[dict[str, object], dict[str, object] | None]:
        registration = (
            self._evaluation_worker_budget.stock()
            if self._evaluation_worker_budget is not None
            else nullcontext()
        )
        with registration:
            progress.start()
            if ref.first_date is not None and config.end_date is not None:
                observed_days = (config.end_date - ref.first_date).days
                policy_days = MIN_LISTING_HISTORY_DAYS
                if observed_days < policy_days:
                    # 准入统一看「自身 268 根预热 + 244 根研究样本 = 512 根」，
                    # 自然日近似两年。命中后由预扫描按首日 + 730 排期，到期自动
                    # 回到增量队列；自己的 K 线到底够不够，由研究阶段按根数判定。
                    eligible_date = ref.first_date + timedelta(days=policy_days)
                    raise InsufficientResearchHistoryError(
                        "",
                        {
                            "reason": "listing_history",
                            "policy_days": policy_days,
                            "warmup_bars": config.warmup_bars,
                            "min_research_bars": config.min_research_bars,
                            "first_date": ref.first_date.isoformat(),
                            "end_date": config.end_date.isoformat(),
                            "observed_days": observed_days,
                            "eligible_date": eligible_date.isoformat(),
                        },
                        message=(
                            f"上市历史不足（{ref.first_date.isoformat()} 起，观察期 "
                            f"{observed_days} 天 < {policy_days} 天）："
                            f"需要 {config.warmup_bars or RESEARCH_WARMUP_BARS} 根预热"
                            f" + {config.min_research_bars or MIN_RESEARCH_BARS} 根研究样本，"
                            f"{eligible_date.isoformat()} 起自动重算"
                        ),
                    )
            clear_stock_cache = getattr(self._adapter, "clear_thread_stock_cache", None)
            if callable(clear_stock_cache):
                clear_stock_cache()
            individual_service = self._individual_service_for_thread()
            if mode == "full":
                config = replace(config, pool_replay_only=True)
            retries_left = _TRANSIENT_DB_RETRIES
            retried = 0
            while True:
                try:
                    result = individual_service.run(config, progress, abort_check)
                except MarketDataStoreError as exc:
                    # backend 每落一只标的、每写一次跟踪快照都要独占整个行情库，这时研究
                    # 进程连只读句柄都拿不到，等满预算（worker 侧默认 25 秒）就抛到这里。
                    # 一次 unlucky 的等待不该把这只标的几十到几百秒的已完成研究扔掉，
                    # 所以先退避重跑；重跑次数用尽（或任务已取消）才认输。
                    if retries_left <= 0 or (abort_check is not None and abort_check()):
                        raise MarketDataStoreError(
                            f"行情库被占用（backend 正在独占写状态表），退避重跑 {retried} 次"
                            f"后仍拿不到只读句柄：稍后点「增量更新策略池」会只重算这一只"
                        ) from exc
                    pause = _TRANSIENT_DB_RETRY_SECONDS[
                        min(retried, len(_TRANSIENT_DB_RETRY_SECONDS) - 1)
                    ]
                    retries_left -= 1
                    retried += 1
                    logger.warning(
                        "全市场策略池拿不到行情库只读句柄，%s：%s；%.0f 秒后重跑这一只（第 %d 次）",
                        f"{ref.market}:{ref.code}",
                        exc,
                        pause,
                        retried,
                    )
                    time.sleep(pause)
                    continue
                break
            result_market_fingerprint = result.get("market_fingerprint")
            if not isinstance(result_market_fingerprint, str) or not result_market_fingerprint:
                result_market_fingerprint = previous_market_fingerprint or _market_fingerprint(
                    self._adapter, ref
                )
            if (
                previous_market_fingerprint
                and result_market_fingerprint != previous_market_fingerprint
            ):
                raise ValueError("研究期间本地行情发生变化，请重新运行该股票")
            # 研究结果里现成的阶段耗时此前没有任何落出口，全市场跑起来后时间去向
            # 无从回答。逐股一行 INFO：量小、可 grep，是后续优化取舍的依据。
            stage_durations = result.get("stage_durations_seconds")
            if isinstance(stage_durations, Mapping):
                risk_seconds = stage_durations.get("risk_search")
                if isinstance(risk_seconds, (int, float)):
                    timings.record("risk_search_ms", float(risk_seconds) * 1000)
                logger.info(
                    "个股研究阶段耗时（秒）%s:%s %s: %s",
                    ref.market,
                    ref.code,
                    ref.name or "",
                    json.dumps(
                        {
                            str(key): round(float(value), 2)
                            for key, value in stage_durations.items()
                            if isinstance(value, (int, float))
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
            # 研究服务会把起点后移到该标的自己的预热段之后（老票也一样，它的
            # 2015 段最多只有 244 根）；全区间回测与基准必须用同一个有效起点，
            # 否则会把预热段又算回来。
            effective_start = config.start_date
            result_start = result.get("start_date")
            if isinstance(result_start, str):
                try:
                    effective_start = date.fromisoformat(result_start[:10])
                except ValueError:
                    pass
            benchmark = _symbol_benchmark(
                self._adapter,
                ref,
                replace(config, start_date=effective_start),
                _mapping(result.get("split_metadata")),
            )
            winners = summarize_objective_winners(result, max_hold_days=config.max_hold_days)
            annual_candidate = winners["annual_return"]
            sharpe_candidate = winners["sharpe"]
            split_metadata = result.get("split_metadata")
            if isinstance(split_metadata, Mapping):
                for candidate in (annual_candidate, sharpe_candidate):
                    if isinstance(candidate, dict):
                        candidate["split_metadata"] = dict(split_metadata)
            if mode == "full" and _same_candidate(annual_candidate, sharpe_candidate):
                sharpe_candidate = {
                    "candidate_ref": "annual_return",
                    "candidate_id": annual_candidate.get("candidate_id")
                    if annual_candidate is not None
                    else None,
                }
            full_period_failures: list[str] = []
            full_period_metrics = getattr(individual_service, "full_period_metrics", None)
            if callable(full_period_metrics):
                calculated: set[str] = set()
                for candidate in (annual_candidate, sharpe_candidate):
                    if candidate is None or isinstance(candidate.get("candidate_ref"), str):
                        continue
                    candidate_key = str(
                        candidate.get("candidate_id")
                        or candidate.get("candidate_hash")
                        or id(candidate)
                    )
                    if candidate_key in calculated:
                        continue
                    calculated.add(candidate_key)
                    try:
                        full_metrics = full_period_metrics(
                            candidate,
                            effective_start,
                            config.end_date,
                        )
                    except Exception:  # noqa: BLE001 - full-period display metrics do not discard a valid strategy
                        logger.exception("全区间策略收益回测失败: %s", ref.symbol)
                        _mark_full_period_error(candidate, "replay_failed")
                        full_period_failures.append(candidate_key)
                        continue
                    current_metrics = _mapping(candidate.get("metrics"))
                    candidate["metrics"] = {**current_metrics, "full_period": full_metrics}
            record: dict[str, object] = {
                "market": ref.market,
                "code": ref.code,
                "name": ref.name or "",
                "annual_candidate": annual_candidate,
                "sharpe_candidate": sharpe_candidate,
                "benchmark": benchmark,
                "data_fingerprint": str(result.get("data_fingerprint") or ""),
                "market_fingerprint": result_market_fingerprint,
                "config_fingerprint": config_fingerprint,
                "source_job_id": job_id,
                "full_period_errors": full_period_failures,
                "split_metadata": dict(split_metadata)
                if isinstance(split_metadata, Mapping)
                else None,
            }
            single_result = None
            if mode == "single":
                single_result = {
                    **record,
                    "split_metadata": result.get("split_metadata"),
                    "date_range": result.get("date_range"),
                    "condition_candidates": result.get("condition_candidates"),
                    "risk_trials_per_rule_set": result.get("risk_trials_per_rule_set"),
                    "risk_search_runs": result.get("risk_search_runs"),
                }
            return record, single_result

    def _filter_reusable(
        self,
        refs: list[StockRef],
        prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
        config_fingerprint: str,
        post_launch_summaries: (Mapping[tuple[str, str, str], Mapping[str, object]] | None) = None,
        entries: Mapping[tuple[str, str], Mapping[str, object]] | None = None,
        data_end: date | None = None,
        bottom_symbols: set[tuple[str, str]] | None = None,
    ) -> tuple[list[StockRef], int, list[date]]:
        """把本次增量无需触碰的标的预先剔除，让任务总数只反映真实工作量。

        之前复用判定发生在提交循环里，被跳过的标的仍计入 ``total_symbols``：
        5224 只全市场里哪怕 5100 只可复用，页面也显示「0 / 5224」，用户无从
        分辨增量是否在工作（2026-10-08 用户报告「已处理 0 / 5224 不对，已经有
        策略的不应该在里面」）。预先剔除后，总数就是真正要研究或补算的标的数。

        有欠账的条目不能纯跳过——缺全区间指标或基准缺失/口径过期的，补算本身
        就是真实工作量，留在队列里由提交循环的复用分支处理（``skipped`` 计数
        会在补算完成后才 +1，这是刻意的：补算期间任务确实没闲着）。

        重新寻优判定也在这里过一遍（``_research_recheck_due``）：弱策略到期、
        上线后衰减的 ready 条目必须留在队列里，否则预扫描会把它们
        当成纯复用剔掉，提交循环里的重查分支永远轮不到——判定两处口径必须一致，
        都走同一个函数（2026-10-13 修复）。
        """

        pending: list[StockRef] = []
        reused = 0
        deferred: list[date] = []
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        post_launch = post_launch_summaries or {}
        for ref in refs:
            prior = prior_entries.get((ref.market, ref.code))
            until = self._insufficient_deferral(ref, prior, data_end=data_end, now=now)
            if until is not None:
                deferred.append(until)
                continue
            if not self._can_reuse(
                prior,
                config_fingerprint,
                now=now,
            ):
                pending.append(ref)
                continue
            if prior is not None and prior[2] in {"ready", "partial"}:
                entry = (
                    entries.get((ref.market, ref.code))
                    if entries is not None
                    else (
                        self._pool_store.get(ref.market, ref.code)
                        if self._pool_store is not None
                        else None
                    )
                )
                if not prior[3] or (entry is not None and self._needs_full_period_backfill(entry)):
                    pending.append(ref)
                    continue
                # 与提交循环同款判定：命中重查的条目留在队列里重新寻优。
                stock_post_launch = {
                    objective: post_launch.get((ref.market, ref.code, objective), {})
                    for objective in ("annual_return", "sharpe")
                }
                if self._research_recheck_due(
                    entry,
                    prior,
                    stock_post_launch,
                    now=now,
                    symbol=(ref.market, ref.code),
                    bottom_symbols=bottom_symbols,
                ):
                    pending.append(ref)
                    continue
            reused += 1
        return pending, reused, deferred

    def _run_full_research(
        self,
        refs: list[StockRef],
        *,
        calendar: Sequence[date],
        settings: Mapping[str, object],
        value_ids: Sequence[str],
        signal_ids: Sequence[str],
        config_fingerprint: str,
        prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
        post_launch_summaries: (Mapping[tuple[str, str, str], Mapping[str, object]] | None) = None,
        previous_entries: (Mapping[tuple[str, str], Mapping[str, object]] | None) = None,
        bottom_symbols: set[tuple[str, str]] | None = None,
        job_id: str,
        total_work: int,
        reused_symbols: int = 0,
        deferred: Sequence[date] = (),
        progress_callback: PoolProgressCallback | None,
        abort_check: Callable[[], bool] | None,
        entry_writer: PoolEntryWriter | None,
        timings: PhaseTimings,
    ) -> tuple[int, int, int, list[dict[str, str]], int]:
        total = len(refs)
        post_launch = post_launch_summaries or {}
        coordinator = _PoolProgressCoordinator(
            total_symbols=total,
            total_work=total_work,
            # 预扫描剔除的纯复用标的直接计入跳过数：进度行把它们显示为「复用」，
            # 真实研究工作量只看 total_symbols（预扫描后的队列长度）。
            reused_symbols=reused_symbols,
            deferred_symbols=len(deferred),
            next_eligible_date=min(deferred).isoformat() if deferred else None,
            callback=progress_callback,
            maximum_workers=self._max_pool_workers,
            timings=timings,
        )
        errors: list[dict[str, str]] = []
        completed = 0
        skipped = 0
        failed = 0
        metrics_failed = 0
        next_index = 0
        ramp = PoolConcurrencyRamp(interval_seconds=POOL_RAMP_INTERVAL_SECONDS)

        composite_reference = _replacement_reference(previous_entries or {})

        def research_and_review(
            ref: StockRef, config: IndividualResearchConfig, progress: _TickerProgress
        ) -> tuple[dict[str, object], dict[str, object]]:
            record, _ = self._research_symbol(
                ref,
                config,
                job_id=job_id,
                mode="full",
                config_fingerprint=config_fingerprint,
                previous_market_fingerprint="",
                progress=progress,
                abort_check=abort_check,
                timings=timings,
            )
            prior = prior_entries.get((ref.market, ref.code))
            previous = (previous_entries or {}).get((ref.market, ref.code))
            comparisons: dict[str, dict[str, float]] = {}
            replayed: dict[tuple[str, date, date], Mapping[str, object]] = {}

            def replay(
                candidate: Mapping[str, object], start: date, end: date
            ) -> Mapping[str, object]:
                key = (json.dumps(dict(candidate), sort_keys=True, default=str), start, end)
                if key not in replayed:
                    replayed[key] = self._individual_service_for_thread().full_period_metrics(
                        candidate, start, end
                    )
                return replayed[key]

            if abort_check is not None and abort_check():
                raise TaskCancelledError("全市场策略池研究已取消")
            with timings.measure("replacement_review_ms"):
                if prior and prior[1] == config_fingerprint and prior[2] in {"ready", "partial"}:
                    progress.report_detail(
                        {"phase": "复核新旧策略", "phase_label": "同窗口复核新旧策略"}
                    )
                    progress(99, 100)
                    record = _keep_better_automatic_candidates(
                        record,
                        previous,
                        is_worse=lambda new, old, objective: self._replacement_is_worse(
                            new,
                            old,
                            objective,
                            comparisons,
                            replay=replay,
                            composite_reference=composite_reference,
                        ),
                    )
            return record, _research_change(record, previous, comparisons)

        active: dict[Future[tuple[dict[str, object], dict[str, object]]], tuple[int, StockRef]] = {}
        with ThreadPoolExecutor(
            max_workers=self._max_pool_workers,
            thread_name_prefix="strategy-pool-symbol",
        ) as executor:
            while next_index < total or active:
                if self._evaluation_worker_budget is not None:
                    self._evaluation_worker_budget.set_capacity(
                        pool_evaluation_budget_capacity(
                            in_use_workers=self._evaluation_worker_budget.in_use_workers
                        )
                    )
                if abort_check is not None and abort_check():
                    for future in active:
                        future.cancel()
                    raise TaskCancelledError("全市场策略池研究已取消")

                while next_index < total:
                    ref = refs[next_index]
                    index = next_index + 1
                    symbol = f"{ref.market}:{ref.code}"
                    prior = prior_entries.get((ref.market, ref.code))
                    reused_entry = (
                        previous_entries.get((ref.market, ref.code))
                        if previous_entries is not None
                        and self._can_reuse(prior, config_fingerprint)
                        else None
                    )
                    # 重新寻优判定（2026-10-09 用户决策）：弱策略 21 天、上线后衰减
                    # （满 60 个交易日且跑输同窗口基准 10%+），详见
                    # _research_recheck_due。判定只看自动候选——手工覆盖是用户自己
                    # 的决定，重新寻优不会替换它。
                    stock_post_launch = {
                        objective: post_launch.get((ref.market, ref.code, objective), {})
                        for objective in ("annual_return", "sharpe")
                    }
                    can_reuse = self._can_reuse(prior, config_fingerprint)
                    recheck_due = can_reuse and self._research_recheck_due(
                        reused_entry,
                        prior,
                        stock_post_launch,
                        symbol=(ref.market, ref.code),
                        bottom_symbols=bottom_symbols,
                    )
                    if can_reuse and not recheck_due:
                        metrics_backfilled = False
                        if reused_entry is not None and self._needs_full_period_backfill(
                            reused_entry
                        ):
                            if active:
                                break
                            _report(
                                progress_callback,
                                completed,
                                total_work,
                                "补算全区间策略收益",
                                symbol,
                                reused_symbols + skipped,
                            )
                            updated = self._backfill_full_period_metrics(
                                ref,
                                reused_entry,
                                start_date=_entry_research_start(reused_entry) or calendar[0],
                                end_date=calendar[-1],
                                source_job_id=job_id,
                            )
                            if updated is not None:
                                updated_errors = updated.get("full_period_errors")
                                if isinstance(updated_errors, (list, tuple)):
                                    metrics_failed += len(updated_errors)
                                if entry_writer is not None:
                                    entry_writer(updated)
                                elif self._pool_store is not None:
                                    with timings.measure("persist_wait_ms"):
                                        self._pool_store.upsert_automatic(
                                            market=ref.market,
                                            code=ref.code,
                                            name=str(updated["name"]),
                                            annual_candidate=cast(
                                                dict[str, object] | None,
                                                updated["annual_candidate"],
                                            ),
                                            sharpe_candidate=cast(
                                                dict[str, object] | None,
                                                updated["sharpe_candidate"],
                                            ),
                                            data_fingerprint=str(updated["data_fingerprint"]),
                                            market_fingerprint=str(updated["market_fingerprint"]),
                                            config_fingerprint=str(updated["config_fingerprint"]),
                                            source_job_id=job_id,
                                            benchmark=cast(
                                                Mapping[str, object] | None,
                                                updated.get("benchmark"),
                                            ),
                                        )
                                metrics_backfilled = True
                        if (
                            prior is not None
                            and prior[2] != "insufficient_history"
                            and not prior[3]
                            and self._pool_store is not None
                            and reused_entry is not None
                        ):
                            try:
                                automatic = _mapping(reused_entry.get("automatic_candidates"))
                                reference_candidate = _mapping(
                                    automatic.get("annual_return") or automatic.get("sharpe")
                                )
                                benchmark = _symbol_benchmark(
                                    self._adapter,
                                    ref,
                                    _individual_config(
                                        ref,
                                        _entry_research_start(reused_entry) or calendar[0],
                                        calendar[-1],
                                        value_ids,
                                        signal_ids,
                                        settings,
                                    ),
                                    _mapping(reference_candidate.get("split_metadata")),
                                )
                                if benchmark is not None:
                                    checkpoint = {
                                        "market": ref.market,
                                        "code": ref.code,
                                        "name": ref.name or "",
                                        "benchmark": benchmark,
                                        "benchmark_only": True,
                                    }
                                    if entry_writer is not None:
                                        entry_writer(checkpoint)
                                    else:
                                        self._pool_store.update_benchmark(
                                            ref.market,
                                            ref.code,
                                            benchmark,
                                        )
                            except Exception:  # noqa: BLE001 - benchmark backfill must not fail strategy reuse
                                logger.exception("全市场策略池基准回填失败: %s", symbol)
                        skipped += 1
                        completed += 1
                        coordinator.finish(
                            index,
                            symbol,
                            "补算全区间策略收益" if metrics_backfilled else "复用已完成标的",
                            skipped=True,
                        )
                        next_index += 1
                        continue

                    lookahead = refs[next_index : next_index + self._max_pool_workers]
                    estimated_bytes = max(
                        estimate_ticker_working_set_bytes(
                            max(0, int(candidate.bar_count or len(calendar))),
                            value_count=len(value_ids),
                            signal_count=len(signal_ids),
                        )
                        for candidate in lookahead
                    )
                    memory = memory_status()
                    ramp.observe_memory(
                        memory,
                        len(active),
                        shared_worker_bytes=(
                            self._evaluation_worker_budget.in_use_workers
                            * EVALUATION_WORKER_MEMORY_BYTES
                            if self._evaluation_worker_budget is not None
                            else 0
                        ),
                    )
                    estimated_bytes = max(estimated_bytes, ramp.observed_worker_bytes)
                    reserved_bytes = (
                        max(
                            0,
                            min(
                                self._evaluation_worker_budget.capacity,
                                (len(active) + 1) * pool_evaluation_worker_count(),
                            )
                            - self._evaluation_worker_budget.in_use_workers,
                        )
                        * EVALUATION_WORKER_MEMORY_BYTES
                        if self._evaluation_worker_budget is not None
                        else 0
                    )
                    memory_worker_limit = memory_bounded_worker_count(
                        status=memory,
                        estimated_worker_bytes=estimated_bytes,
                        reserved_bytes=reserved_bytes,
                        maximum_workers=self._max_pool_workers,
                        active_workers=len(active),
                    )
                    visible_cpus = visible_cpu_count()
                    cpu_load_average = get_cpu_load_average_1m()
                    cpu_worker_limit = cpu_bounded_worker_count(
                        load_average_1m=cpu_load_average,
                        visible_cpus=visible_cpus,
                        maximum_workers=self._max_pool_workers,
                        active_workers=len(active),
                    )
                    target_workers = ramp.target(
                        resource_limit=min(memory_worker_limit, cpu_worker_limit),
                        active_workers=len(active),
                        now=time.monotonic(),
                    )
                    coordinator.set_resource_budget(
                        memory_worker_limit=memory_worker_limit,
                        available_bytes=memory.available_bytes,
                        cpu_worker_limit=cpu_worker_limit,
                        cpu_load_average_1m=cpu_load_average,
                        visible_cpus=visible_cpus,
                        target_workers=target_workers,
                        estimated_worker_bytes=estimated_bytes,
                    )
                    if len(active) >= target_workers:
                        break

                    config = _individual_config(
                        ref,
                        calendar[0],
                        calendar[-1],
                        value_ids,
                        signal_ids,
                        settings,
                    )
                    ticker_progress = _TickerProgress(
                        index=index,
                        total=total_work,
                        symbol=symbol,
                        name=ref.name or "",
                        callback=None,
                        coordinator=coordinator,
                    )
                    # previous_market_fingerprint 刻意传空：守卫要求"提交时的指纹"
                    # 与"研究加载的指纹"同口径，而研究内部的指纹是**复权指标口径**
                    # （backtest/service._metric_frame，随事件补录自动失效），提交时
                    # 复算原始价口径必然对不上——有分红送转历史的股票会全部误报
                    # 「研究期间行情变化」（2026-10-07 实测）。研究加载的数据自身
                    # 就是一份一致快照，指纹随结果落库即可；中途同步的影响由跟踪
                    # 持续检验兜底。
                    future = executor.submit(research_and_review, ref, config, ticker_progress)
                    active[future] = (index, ref)
                    next_index += 1

                if not active:
                    continue
                finished, _pending = wait(
                    active,
                    timeout=0.5,
                    return_when=FIRST_COMPLETED,
                )
                for future in finished:
                    index, ref = active.pop(future)
                    symbol = f"{ref.market}:{ref.code}"
                    try:
                        record, change = future.result()
                        record_errors = record.get("full_period_errors")
                        if isinstance(record_errors, (list, tuple)):
                            metrics_failed += len(record_errors)
                        if entry_writer is not None:
                            entry_writer({**record, "_research_change": change})
                    except TaskCancelledError:
                        raise
                    except InsufficientResearchHistoryError as exc:
                        try:
                            market_fingerprint = _market_fingerprint(self._adapter, ref)
                        except Exception:  # noqa: BLE001 - do not cache without a stable fingerprint
                            logger.exception("读取历史样本不足标的指纹失败: %s", symbol)
                            market_fingerprint = ""
                        if market_fingerprint:
                            message = f"历史样本不足：{exc}"
                            checkpoint = {
                                "market": ref.market,
                                "code": ref.code,
                                "name": ref.name or "",
                                "error": message,
                                "status": "insufficient_history",
                                "data_fingerprint": exc.data_fingerprint,
                                "market_fingerprint": market_fingerprint,
                                "config_fingerprint": config_fingerprint,
                                "source_job_id": job_id,
                            }
                            if entry_writer is not None:
                                entry_writer(checkpoint)
                            elif self._pool_store is not None:
                                self._pool_store.persist_worker_entry(
                                    checkpoint,
                                    source_job_id=job_id,
                                )
                            skipped += 1
                            completed += 1
                            coordinator.finish(
                                index,
                                symbol,
                                "历史样本不足，已记录",
                                skipped=True,
                                insufficient=True,
                            )
                        else:
                            failed += 1
                            errors.append({"symbol": symbol, "error": str(exc)[:500]})
                            checkpoint = {
                                "market": ref.market,
                                "code": ref.code,
                                "name": ref.name or "",
                                "error": str(exc)[:500],
                                "config_fingerprint": config_fingerprint,
                                "source_job_id": job_id,
                            }
                            if entry_writer is not None:
                                entry_writer(checkpoint)
                            elif self._pool_store is not None:
                                self._pool_store.persist_worker_entry(
                                    checkpoint,
                                    source_job_id=job_id,
                                )
                            coordinator.finish(index, symbol, "读取行情指纹失败", failed=True)
                        continue
                    except Exception as exc:  # noqa: BLE001 - isolate stock failures
                        failed += 1
                        message = error_reason(exc, limit=500)
                        if exc.__cause__ is not None:
                            cause = str(exc.__cause__).strip()
                            if cause and cause not in message:
                                message = f"{message}；底层错误：{cause}"[:500]
                        logger.exception("全市场策略池单只股票研究失败: %s", symbol)
                        errors.append({"symbol": symbol, "error": message})
                        if entry_writer is not None:
                            entry_writer(
                                {
                                    "market": ref.market,
                                    "code": ref.code,
                                    "name": ref.name or "",
                                    "error": message,
                                    "config_fingerprint": config_fingerprint,
                                    "source_job_id": job_id,
                                }
                            )
                        coordinator.finish(index, symbol, "单只股票失败，继续", failed=True)
                    else:
                        completed += 1
                        coordinator.finish(index, symbol, "保存标的策略")
        return completed, skipped, failed, errors, metrics_failed

    def run(
        self,
        payload: Mapping[str, object],
        *,
        job_id: str,
        progress_callback: PoolProgressCallback | None = None,
        abort_check: Callable[[], bool] | None = None,
        entry_writer: PoolEntryWriter | None = None,
        research_snapshot_reader: Callable[[], Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        timings = PhaseTimings()
        timed_writer: PoolEntryWriter | None = None
        if entry_writer is not None:
            original_writer = entry_writer

            def _timed_writer(item: Mapping[str, object]) -> None:
                with timings.measure("persist_wait_ms"):
                    original_writer(item)

            timed_writer = _timed_writer
        mode = str(payload.get("mode") or "full")
        if mode not in {"full", "single", "signals", "portfolio"}:
            raise ValueError("策略池任务范围无效")
        if mode == "signals":
            signal_symbol = (
                _symbol_from_payload(payload)
                if payload.get("market") is not None or payload.get("code") is not None
                else None
            )
            return self._scan_signals(
                payload,
                job_id=job_id,
                single_symbol=signal_symbol,
                progress_callback=progress_callback,
                abort_check=abort_check,
            )
        single_symbol = _symbol_from_payload(payload) if mode == "single" else None
        risk_trials = _trial_count(payload.get("risk_trials", 3_000))
        snapshot = research_snapshot_reader() if research_snapshot_reader else None
        research_boards, exclude_st = self._research_universe(
            payload,
            single_symbol,
            saved_settings=snapshot.get("settings") if snapshot else None,
            settings_supplied=snapshot is not None,
        )
        refs = self._list_refs(single_symbol, boards=research_boards, exclude_st=exclude_st)
        if not refs:
            if single_symbol is None and (research_boards is not None or exclude_st):
                raise ValueError("研究范围过滤后没有可研究的标的，请放宽板块勾选或 ST 过滤")
            raise ValueError("本地行情没有可研究的 A 股日线")
        calendar = self._common_calendar()
        if not calendar:
            raise ValueError("本地行情没有已完成的 A 股日线")
        # 2015 全年只作指标预热（引擎读取 start_date 之前的 warmup_bars 覆盖它），
        # 研究与回测窗口从 RESEARCH_START 起跑；基准与全区间展示窗口随之对齐。
        calendar = [day for day in calendar if day >= RESEARCH_START]
        if not calendar:
            raise ValueError("本地行情没有研究窗口内（2016 年起）的已完成日线")
        horizon = _positive_int(payload.get("horizon"), 10, "波段预测窗口")
        if mode == "portfolio":
            windows = common_calendar_windows(calendar, purge_days=horizon)
            metadata = _calendar_metadata(calendar, windows, horizon)
            objective = str(payload.get("objective") or "")
            if objective not in {"annual_return", "sharpe"}:
                raise ValueError("组合回测必须选择年化收益或夏普目标")
            summary = self._portfolio_summary(
                cast(PoolObjective, objective),
                windows,
                calendar[-1],
                progress_callback=progress_callback,
                progress_index=0,
                progress_total=1,
                abort_check=abort_check,
            )
            return {"mode": "portfolio", "common_calendar": metadata, "portfolio": summary}
        settings, catalog, config_fingerprint = _research_config(payload, risk_trials)
        rebuild = payload.get("rebuild") is True
        if rebuild:
            if mode != "full":
                raise ValueError("只有全市场任务支持清空重建")
            if abort_check is not None and abort_check():
                raise TaskCancelledError("全市场策略池研究已取消")
            if timed_writer is not None:
                timed_writer({"reset": True})
            elif self._pool_store is not None:
                self._pool_store.persist_worker_entry({"reset": True}, source_job_id=job_id)
            else:
                raise ValueError("清空重建需要可写策略池")
        if snapshot is not None and not rebuild:
            prior_entries = {
                (str(row[0]), str(row[1])): (
                    str(row[2] or ""),
                    str(row[3] or ""),
                    str(row[4] or ""),
                    bool(row[5]),
                    datetime.fromisoformat(str(row[6])) if row[6] else None,
                )
                for row in cast(list[list[object]], snapshot["prior"])
            }
        else:
            prior_entries = (
                self._prior_entries() if not rebuild and mode in {"full", "single"} else {}
            )
        # 只取自动版本的跟踪摘要：手工覆盖生效时，手工账户的表现不能拿来决定
        # 自动候选要不要重研；老快照缺字段时衰减判定不生效，跟踪刷新一轮后补齐。
        post_launch_summaries = (
            (
                {
                    (str(row[0]), str(row[1]), str(row[2])): cast(Mapping[str, object], row[3])
                    for row in cast(list[list[object]], snapshot["summaries"])
                }
                if snapshot is not None
                else PoolTrackingStore(self._store).automatic_summaries()
            )
            if not rebuild and mode in {"full", "single"} and self._store is not None
            else {}
        )
        started = date.today()
        if mode == "single" and self._pool_store is not None:
            ref = refs[0]
            prior = prior_entries.get((ref.market, ref.code))
            if (
                prior is not None
                and prior[1] == config_fingerprint
                and prior[2] == "insufficient_history"
            ):
                try:
                    market_fingerprint = _market_fingerprint(self._adapter, ref)
                except Exception:  # noqa: BLE001 - fingerprint errors should allow a fresh attempt
                    logger.exception("读取单股历史样本不足指纹失败: %s", ref.symbol)
                    market_fingerprint = ""
                else:
                    # 显式单股重跑与全市场增量的语义不同：这只股票上次连研究都没法
                    # 开始（历史不足），行情没变时重试注定以同样失败收场，跳过省
                    # 一次必败寻优；数据长了的当天指纹就不同，自然落到重新研究。
                    if market_fingerprint and market_fingerprint == prior[0]:
                        saved_entry = (
                            next(
                                (
                                    item
                                    for item in cast(list[dict[str, object]], snapshot["entries"])
                                    if item.get("market") == ref.market
                                    and item.get("code") == ref.code
                                ),
                                {},
                            )
                            if snapshot is not None
                            else self._pool_store.get(ref.market, ref.code) or {}
                        )
                        _report(
                            progress_callback,
                            1,
                            1,
                            "复用历史样本不足记录",
                            ref.symbol,
                            1,
                        )
                        return {
                            "mode": "single",
                            "total_symbols": 1,
                            "completed_symbols": 1,
                            "skipped_symbols": 1,
                            "failed_symbols": 0,
                            "errors": [],
                            "split_policy": {
                                "method": "按每只股票自身的已完成交易日顺序切分训练、验证、留出",
                                "train_ratio": 0.6,
                                "validation_ratio": 0.2,
                                "holdout_ratio": 0.2,
                                "purge_trading_days": horizon,
                            },
                            "single_candidate": {
                                "market": ref.market,
                                "code": ref.code,
                                "name": ref.name or "",
                                "status": "insufficient_history",
                                "error": saved_entry.get("last_error")
                                or "历史样本不足：当前数据和研究配置未变化",
                                "annual_candidate": None,
                                "sharpe_candidate": None,
                                "saved_to_pool": True,
                            },
                            "risk_trials_per_rule_set": risk_trials,
                            "started_date": started.isoformat(),
                        }
        single_result: dict[str, object] | None = None
        completed = 0
        skipped = 0
        failed = 0
        deferred: list[date] = []
        errors: list[dict[str, str]] = []
        total = len(refs)
        total_work = total
        if mode == "full":
            # 清空重建不使用旧候选做降级保护；增量研究读一次全表，既给预扫描复用，
            # 也给逐股重研时的「不降级」比较用。
            entries_index = (
                {}
                if rebuild
                else {
                    (str(item["market"]), str(item["code"])): item
                    for item in cast(list[dict[str, object]], snapshot["entries"])
                }
                if snapshot is not None
                else self._pool_entries_index()
            )
            bottom_symbols = _bottom_ranked_symbols(
                entries_index, post_launch_summaries, bottom_recheck_percent()
            )
            refs, reused_count, deferred = self._filter_reusable(
                refs,
                prior_entries,
                config_fingerprint,
                post_launch_summaries=post_launch_summaries,
                entries=entries_index,
                data_end=calendar[-1] if calendar else None,
                bottom_symbols=bottom_symbols,
            )
            # 一天只跑有限时长时，按代码顺序会反复从头部开始：短期重查周期下头部标的
            # 天天到期、尾部迟迟轮不到。按上次研究时间升序排队，欠账最久的先补齐。
            refs = _sort_pending_oldest_first(refs, prior_entries)
            total = len(refs)
            total_work = total
            completed, skipped, failed, errors, metrics_failed = self._run_full_research(
                refs,
                calendar=calendar,
                settings=settings,
                value_ids=catalog.value_ids,
                signal_ids=catalog.signal_ids,
                config_fingerprint=config_fingerprint,
                prior_entries=prior_entries,
                post_launch_summaries=post_launch_summaries,
                previous_entries=entries_index,
                bottom_symbols=bottom_symbols,
                job_id=job_id,
                total_work=total_work,
                reused_symbols=reused_count,
                deferred=deferred,
                progress_callback=progress_callback,
                abort_check=abort_check,
                entry_writer=timed_writer,
                timings=timings,
            )
            skipped += reused_count
        else:
            metrics_failed = 0
            ref = refs[0]
            symbol = f"{ref.market}:{ref.code}"
            config = _individual_config(
                ref,
                calendar[0],
                calendar[-1],
                catalog.value_ids,
                catalog.signal_ids,
                settings,
            )
            ticker_progress = _TickerProgress(
                index=1,
                total=total_work,
                symbol=symbol,
                name=ref.name or "",
                callback=progress_callback,
            )
            try:
                _record, single_result = self._research_symbol(
                    ref,
                    config,
                    job_id=job_id,
                    mode="single",
                    config_fingerprint=config_fingerprint,
                    previous_market_fingerprint="",
                    progress=ticker_progress,
                    abort_check=abort_check,
                    timings=timings,
                )
                saved_to_pool = False
                if timed_writer is not None:
                    timed_writer(_record)
                    saved_to_pool = True
                elif self._pool_store is not None:
                    annual_candidate = _record.get("annual_candidate")
                    sharpe_candidate = _record.get("sharpe_candidate")
                    benchmark = _record.get("benchmark")
                    self._pool_store.upsert_automatic(
                        market=ref.market,
                        code=ref.code,
                        name=ref.name or "",
                        annual_candidate=(
                            dict(annual_candidate)
                            if isinstance(annual_candidate, Mapping)
                            else None
                        ),
                        sharpe_candidate=(
                            dict(sharpe_candidate)
                            if isinstance(sharpe_candidate, Mapping)
                            else None
                        ),
                        data_fingerprint=str(_record.get("data_fingerprint") or ""),
                        market_fingerprint=str(_record.get("market_fingerprint") or ""),
                        config_fingerprint=str(_record.get("config_fingerprint") or ""),
                        source_job_id=job_id,
                        benchmark=(dict(benchmark) if isinstance(benchmark, Mapping) else None),
                    )
                    saved_to_pool = True
                if single_result is not None:
                    single_result["saved_to_pool"] = saved_to_pool
                completed = 1
                _report(progress_callback, completed, total_work, "保存标的候选", symbol, 0)
            except TaskCancelledError:
                raise
            except InsufficientResearchHistoryError as exc:
                try:
                    market_fingerprint = _market_fingerprint(self._adapter, ref)
                except Exception as fingerprint_error:  # noqa: BLE001 - missing fingerprint retries
                    message = f"{symbol} 研究样本不足，且无法记录行情指纹"
                    raise ValueError(message) from fingerprint_error
                message = f"历史样本不足：{exc}"
                checkpoint = {
                    "market": ref.market,
                    "code": ref.code,
                    "name": ref.name or "",
                    "error": message,
                    "status": "insufficient_history",
                    "data_fingerprint": exc.data_fingerprint,
                    "market_fingerprint": market_fingerprint,
                    "config_fingerprint": config_fingerprint,
                    "source_job_id": job_id,
                }
                if timed_writer is not None:
                    timed_writer(checkpoint)
                    saved_to_pool = True
                elif self._pool_store is not None:
                    self._pool_store.persist_worker_entry(checkpoint, source_job_id=job_id)
                    saved_to_pool = True
                else:
                    saved_to_pool = False
                single_result = {
                    "market": ref.market,
                    "code": ref.code,
                    "name": ref.name or "",
                    "status": "insufficient_history",
                    "error": message,
                    "split_metadata": exc.split_metadata,
                    "annual_candidate": None,
                    "sharpe_candidate": None,
                    "saved_to_pool": saved_to_pool,
                }
                skipped = 1
                completed = 1
                _report(progress_callback, completed, total_work, "历史样本不足", symbol, skipped)
            except Exception as exc:  # noqa: BLE001 - expose a safe single-symbol failure
                raise ValueError(f"{symbol} 个股研究失败：{str(exc)[:500]}") from exc

        return {
            "mode": mode,
            "total_symbols": total,
            "completed_symbols": completed,
            "skipped_symbols": skipped,
            "failed_symbols": failed,
            "full_period_failures": metrics_failed,
            "phase_durations_ms": timings.snapshot(),
            # 排期出去的历史样本不足标的：本轮不占队列，但用户得知道它们哪天回来，
            # 否则「需重算 0 只」看着像任务什么都不用做（2026-10-19 用户要求）。
            "deferred_symbols": len(deferred),
            "next_eligible_date": min(deferred).isoformat() if deferred else None,
            "errors": errors[:200],
            "split_policy": {
                "method": "按每只股票自身的已完成交易日顺序切分训练、验证、留出",
                "train_ratio": 0.6,
                "validation_ratio": 0.2,
                "holdout_ratio": 0.2,
                "purge_trading_days": horizon,
            },
            "single_candidate": single_result,
            "risk_trials_per_rule_set": risk_trials,
            "started_date": started.isoformat(),
        }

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

    def _list_refs(
        self,
        single_symbol: tuple[str, str] | None,
        *,
        boards: Sequence[str] | None = None,
        exclude_st: bool = False,
    ) -> list[StockRef]:
        refs = self._adapter.list_stock_refs(
            "",
            "all",
            instrument_types=("stock",),
        )
        completed_reader = getattr(self._store, "read_completed_symbols", None)
        if callable(completed_reader):
            completed_symbols = set(completed_reader())
        else:
            with self._store.read_session() as connection:
                completed_symbols = {
                    (str(row[0]), str(row[1]))
                    for row in connection.execute(
                        """
                        SELECT DISTINCT market, code
                        FROM daily_bars
                        WHERE instrument_type = 'stock' AND bar_status = 'completed'
                        """
                    ).fetchall()
                }
        refs = [ref for ref in refs if (ref.market, ref.code) in completed_symbols]
        # 板块与 ST 过滤只决定"谁参与全市场研究"，不改变单票的研究口径，所以
        # 这两个参数刻意不进入 config_fingerprint——否则用户改一次勾选，全部
        # 已完成标的都会被判定为口径变化而重跑。
        if boards is not None:
            allowed = {str(board) for board in boards}
            refs = [ref for ref in refs if _symbol_board(ref.market, ref.code) in allowed]
        if exclude_st:
            refs = [ref for ref in refs if not is_risk_warning_symbol(ref)]
        if single_symbol is not None:
            refs = [ref for ref in refs if (ref.market, ref.code) == single_symbol]
            if not refs:
                raise ValueError("本地行情找不到这只 A 股")
        return sorted(refs, key=lambda ref: (ref.market, ref.code))

    def _research_universe(
        self,
        payload: Mapping[str, object],
        single_symbol: tuple[str, str] | None,
        *,
        saved_settings: object = None,
        settings_supplied: bool = False,
    ) -> tuple[Sequence[str] | None, bool]:
        """解析任务里的研究范围（板块 + ST 过滤）。

        保存的研究设置是**上限**：任务可以在它基础上收窄（少选板块、排除 ST），
        但不能放宽。否则外部调用漏传字段或显式传 ``exclude_st=False`` 就能把用户
        明确排除的 ST/板块重新带进研究。没有保存设置时才沿用 payload 的默认。

        - 单股重跑是用户指名的请求，板块/ST 过滤不套在它头上；
        - 非法板块值直接报错，避免拼错 silently 扩大研究范围。
        """

        if single_symbol is not None:
            return None, False
        payload_boards = _boards_from_payload(payload)
        payload_exclude_st = payload.get("exclude_st") is True
        pool_store = self._pool_store
        if pool_store is None:
            return payload_boards, payload_exclude_st
        saved = saved_settings if settings_supplied else pool_store.read_research_settings()
        if saved is None:
            return payload_boards, payload_exclude_st
        if not isinstance(saved, Mapping):
            raise ValueError("研究范围设置格式无效")
        saved_boards = _boards_from_payload(saved)
        saved_exclude_st = saved.get("exclude_st") is True
        if payload_boards is None:
            boards: Sequence[str] | None = saved_boards
        else:
            allowed = {str(board) for board in saved_boards or ()}
            boards = [board for board in payload_boards if str(board) in allowed]
            if not boards:
                raise ValueError("研究范围与保存的设置没有交集；先在研究设置里放开对应板块")
        return boards, payload_exclude_st or saved_exclude_st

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

    def _common_calendar(self) -> list[date]:
        calendar_reader = getattr(self._store, "read_completed_trading_dates", None)
        if callable(calendar_reader):
            try:
                return list(calendar_reader(instrument_type="stock"))
            except TypeError:
                pass
        with self._store.read_session() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                WHERE instrument_type = 'stock' AND bar_status = 'completed'
                ORDER BY trade_date
                """
            ).fetchall()
        return [row[0] for row in rows if row and isinstance(row[0], date)]

    def _pool_entries_index(self) -> dict[tuple[str, str], Mapping[str, object]]:
        """一次读全表建索引。

        预扫描以前对每只可复用标的单开一条连接去 `get()`，4300 只就是几十秒白等，
        而且每开一次都要在行情库上举一次读锁——正好是研究读最容易被饿死的时刻。
        """

        if self._pool_store is None:
            return {}
        return {
            (str(entry["market"]), str(entry["code"])): entry
            for entry in self._pool_store.list_entries()
        }

    def estimate_incremental(self, payload: Mapping[str, object]) -> dict[str, object]:
        """点「增量更新策略池」之前的工作量预估。

        与任务预扫描同源：同一份研究口径指纹、同一批跟踪摘要、同一个
        `_filter_reusable`（含弱策略到期与上线后衰减那两道判定），所以这里的
        「待重算」就是点下去之后进度条上「需重算 N 只」的那个数。
        """

        research_boards, exclude_st = self._research_universe(payload, None)
        refs = self._list_refs(None, boards=research_boards, exclude_st=exclude_st)
        with self._store.read_session() as connection:
            latest = connection.execute(
                """
                SELECT MAX(trade_date) FROM daily_bars
                WHERE instrument_type = 'stock' AND bar_status = 'completed' AND trade_date >= ?
                """,
                [RESEARCH_START],
            ).fetchone()
        data_end = latest[0] if latest and isinstance(latest[0], date) else None
        risk_trials = _trial_count(payload.get("risk_trials", 3_000))
        _, _, config_fingerprint = _research_config(payload, risk_trials)
        rebuild = payload.get("rebuild") is True
        if rebuild or not refs:
            # 清空重建不复用任何东西；范围过滤到没有标的时没什么可跑。
            return {
                "universe_symbols": len(refs),
                "pending_symbols": len(refs),
                "reusable_symbols": 0,
                "deferred_symbols": 0,
                "next_eligible_date": None,
                "rebuild": rebuild,
                "risk_trials": risk_trials,
                "boards": sorted(research_boards) if research_boards is not None else None,
                "exclude_st": exclude_st,
                "data_end": data_end.isoformat() if data_end is not None else None,
            }
        prior_entries = self._prior_entries()
        needs_candidate_data = any(
            self._can_reuse(prior_entries[key], config_fingerprint)
            and prior_entries[key][2] in {"ready", "partial"}
            and prior_entries[key][3]
            for ref in refs
            if (key := (ref.market, ref.code)) in prior_entries
        )
        entries = self._pool_entries_index() if needs_candidate_data else {}
        summaries = PoolTrackingStore(self._store).automatic_summaries() if entries else {}
        pending, reused, deferred = self._filter_reusable(
            refs,
            prior_entries,
            config_fingerprint,
            post_launch_summaries=summaries,
            entries=entries,
            data_end=data_end,
            bottom_symbols=_bottom_ranked_symbols(entries, summaries, bottom_recheck_percent()),
        )
        return {
            "universe_symbols": len(refs),
            "pending_symbols": len(pending),
            "reusable_symbols": reused,
            "deferred_symbols": len(deferred),
            "next_eligible_date": min(deferred).isoformat() if deferred else None,
            "rebuild": False,
            "risk_trials": risk_trials,
            "boards": sorted(research_boards) if research_boards is not None else None,
            "exclude_st": exclude_st,
            "data_end": data_end.isoformat() if data_end is not None else None,
        }

    def _prior_entries(
        self,
    ) -> dict[tuple[str, str], tuple[str, str, str, bool, datetime | None]]:
        with self._store.state_read_session() as connection:
            # 「已有基准」的要求版本也得对得上：口径改过之后（例如从不复权换成
            # 分红再投资），老行必须重新补算，否则页面上会一直是改口径前的数字。
            rows = connection.execute(
                """
                SELECT market, code, market_fingerprint, config_fingerprint, status,
                       benchmark_json IS NOT NULL AND benchmark_json LIKE ?,
                       updated_at
                FROM strategy_pool_entries
                """,
                [_BENCHMARK_VERSION_LIKE],
            ).fetchall()
        return {
            (str(row[0]), str(row[1])): (
                str(row[2] or ""),
                str(row[3] or ""),
                str(row[4] or ""),
                bool(row[5]),
                row[6],
            )
            for row in rows
        }

    @staticmethod
    def _insufficient_deferral(
        ref: StockRef,
        prior: tuple[str, str, str, bool, datetime | None] | None,
        *,
        data_end: date | None,
        now: datetime | None = None,
    ) -> date | None:
        """历史样本不足的标的什么时候才够格重新排队；返回 None 表示现在就该研究。

        2016 年后上市的能算出确切日子：``首日 + 730 天``（268 根预热 + 一年研究
        样本，见 ``_research_symbol`` 里的准入闸）。在那之前每天重查都只会以同样的
        "不足"收场，所以直接排期到那一天。老票沿用 ``首日 + 365 天``；算不出这个
        日期的——上市历史已经够长却仍切不出三段，或标的连首根日线都读不到——沿用
        回查节奏（``INSUFFICIENT_RECHECK_DAYS``）：数据每天在长，隔一阵子值得再看
        一次，但不必每天看。
        """

        if prior is None or prior[2] != "insufficient_history":
            return None
        if ref.first_date is not None:
            eligible = ref.first_date + timedelta(days=MIN_LISTING_HISTORY_DAYS)
            if data_end is None or data_end < eligible:
                return eligible
        updated_at = prior[4]
        if updated_at is None:
            return None
        current = now or datetime.now(timezone.utc).replace(tzinfo=None)
        due = _research_calendar_date(updated_at) + timedelta(days=INSUFFICIENT_RECHECK_DAYS)
        return None if _research_calendar_date(current) >= due else due

    @staticmethod
    def _can_reuse(
        prior: tuple[str, str, str, bool, datetime | None] | None,
        config_fingerprint: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        """增量是否跳过这只股票：只看配置、上次结论与结论的新鲜度。

        全市场逐股寻优要跑十几天、每天同步都会新增日线；行情指纹一变全部作废，
        增量就永远等不到复用的那一天（实测：每天点增量都从第一只重新跑）。所以
        行情指纹刻意不参与判定，改按「上次结论是什么、多久之前下的」：

        - **ready / partial（选出了策略）→ 复用**。策略不因数据增长而失效，往后
          由跟踪（tracking）逐日检验；天天在重叠的数据上重选胜者，恰恰是多重
          检验校正要惩罚的那种研究。
        - **no_strategy（研究跑完、没有通过门槛的候选）→ 复用，但按
          ``NO_STRATEGY_RECHECK_DAYS`` 的节奏到期重查**。「没有策略」依赖当时的
          历史长度：验证段按可用交易日比例切（``split_trading_days``），数据增长
          可能让样本攒够。但一天新数据对样本量的影响微乎其微，每天重查是纯浪费
          （2026-10-08 实测：一夜 57 只里 30 只 no_strategy，用户每次点增量都
          看到它们从头再跑）。到期重查一次，仍不足则刷新时间戳再等一个周期。
        - **insufficient_history / failed → 不复用**。后者错误应当重试，不把一次
          故障当成结论存下来；前者由 :meth:`_insufficient_deferral` 在预扫描里先
          排期（2016 后上市未满两年排到「首日 + 730 天」，其余每
          ``INSUFFICIENT_RECHECK_DAYS`` 天重查一次），所以这里的「不复用」只在
          排期到期之后才真正触发重查。

        ``ready``/``partial`` 的复用还有例外（见 :meth:`_research_recheck_due`）：
        自动候选弱策略超 21 天、上线后衰减的条目到期重新寻优；策略年龄本身不触发。
        """

        if not prior or prior[1] != config_fingerprint:
            return False
        status = prior[2]
        if status in {"ready", "partial"}:
            return True
        if status != "no_strategy":
            return False
        updated_at = prior[4]
        if updated_at is None:
            # 时间戳缺失按过期处理：重查一次是安全的，结论会被刷新进库。
            return False
        current = now or datetime.now(timezone.utc).replace(tzinfo=None)
        return (
            _research_calendar_date(current) - _research_calendar_date(updated_at)
        ).days < no_strategy_recheck_days()

    @staticmethod
    def _research_recheck_due(
        entry: Mapping[str, object] | None,
        prior: tuple[str, str, str, bool, datetime | None] | None,
        post_launch: Mapping[str, Mapping[str, object]] | None = None,
        *,
        now: datetime | None = None,
        symbol: tuple[str, str] | None = None,
        bottom_symbols: set[tuple[str, str]] | None = None,
    ) -> bool:
        """ready 条目是否需要重新寻优——两种触发（2026-10-09 用户决策）。

        - **弱策略**：自动候选全区间样本不足或跑输基准，连续
          ``WEAK_STRATEGY_CONFIRM_DAYS`` 个交易日成立，且超过
          ``WEAK_STRATEGY_RECHECK_DAYS``；
        - **上线后衰减**：某目标生效版本上线满 ``POST_LAUNCH_MIN_TRADING_DAYS``
          且上线后跑输同窗口基准超过 ``POST_LAUNCH_MAX_UNDERPERFORMANCE``；
          另看最近 ``POST_LAUNCH_RECENT_WINDOW_DAYS`` 个交易日的滚动超额——
          上线以来累计赚得再多，也挡不住近期失效（2026-10-30 用户决策）。
          重研后同签名候选会保留原上线日，衰减结论不会自己消失，所以这条触发
          也要满 ``DEGRADATION_RECHECK_DAYS`` 天才再排一次队。

        - **综合排行靠后**：按每个目标内四项（年化·夏普·胜率·盈亏比）名次平均
          排名，落在后 ``BOTTOM_RECHECK_PERCENT``%（两个目标取并集）的条目满
          ``BOTTOM_RECHECK_DAYS`` 天重研一次（2026-11-18 用户决策）。绝对门槛
          只能抓水平差，抓不到「横向垫底但绝对数还过得去」的那批。

        不再按策略年龄强制重研（2026-11-09 用户决策）：只要表现没有转弱、
        也没有上线后衰减，结论再旧也继续复用，避免把仍在有效的策略换掉。

        只看自动候选：手工覆盖是用户自己的决定，重新寻优不会替换它，按它排队
        只会白跑。条目读不到（如 worker 模式）、时间戳缺失或老快照没有上线后
        字段时，对应判定不生效，保持原复用行为。命中返回 True，调用方跳过
        复用、落入正常研究队列重新寻优。
        """

        if entry is None or prior is None or prior[4] is None:
            return False
        current = now or datetime.now(timezone.utc).replace(tzinfo=None)
        age = (_research_calendar_date(current) - _research_calendar_date(prior[4])).days
        automatic = _mapping(entry.get("automatic_candidates"))
        benchmark_return = benchmark_full_return(_mapping(entry.get("benchmark")))
        weak = False
        for objective in ("annual_return", "sharpe"):
            candidate = _mapping(automatic.get(objective))
            if candidate.get("candidate_ref"):
                continue
            summary = _mapping((post_launch or {}).get(objective))
            metrics, objective_benchmark = fresh_quality_inputs(
                summary,
                candidate,
                fallback_benchmark=benchmark_return,
                research_end=prior[4].date(),
            )
            if not strategy_is_weak(metrics, objective_benchmark):
                continue
            if isinstance(summary.get("full_period"), Mapping):
                # 每天评估之后，一天的跑输就把老条目录进重研会把队列搅乱：最新口径
                # 要求连续满 WEAK_STRATEGY_CONFIRM_DAYS 个交易日才算数（老快照没有
                # 交易日计数时退回自然日差）。
                confirmed = weak_confirmation_days(summary, current)
                if confirmed is None or confirmed < WEAK_STRATEGY_CONFIRM_DAYS:
                    continue
            weak = True
            break
        if weak:
            # 重研后的同签名候选仍会判弱；没有冷却，到期重研每天都会重跑它。
            return age >= weak_strategy_recheck_days()
        if age >= DEGRADATION_RECHECK_DAYS and any(
            post_launch_degraded(_mapping((post_launch or {}).get(objective)))
            or recent_degraded(_mapping((post_launch or {}).get(objective)))
            for objective in ("annual_return", "sharpe")
        ):
            return True
        # 综合排行靠后：绝对门槛没命中，但四项名次在末段；同样按冷却周期排队，
        # 重研后时间戳刷新，仍在末段的话下一周期再排一次。
        return (
            symbol is not None
            and bottom_symbols is not None
            and symbol in bottom_symbols
            and age >= bottom_recheck_days()
        )

    @staticmethod
    def _needs_full_period_backfill(entry: Mapping[str, object]) -> bool:
        automatic_value = entry.get("automatic_candidates")
        automatic = automatic_value if isinstance(automatic_value, Mapping) else {}
        for objective in ("annual_return", "sharpe"):
            candidate = automatic.get(objective)
            if (
                not isinstance(candidate, Mapping)
                or isinstance(candidate.get("candidate_ref"), str)
                or candidate.get("replayable") is False
            ):
                continue
            metrics = _mapping(candidate.get("metrics"))
            full_period = _mapping(metrics.get("full_period"))
            if _finite_metric(full_period.get("total_return")) is None:
                return True
            # 平均持仓天数为新增指标：老候选缺失时同样触发快速回放补算
            if _finite_metric(full_period.get("avg_holding_days")) is None:
                return True
        return False

    def _replacement_is_worse(
        self,
        candidate: Mapping[str, object],
        previous: Mapping[str, object],
        objective: str,
        comparisons: dict[str, dict[str, float]] | None = None,
        *,
        replay: Callable[[Mapping[str, object], date, date], Mapping[str, object]] | None = None,
        composite_reference: Mapping[tuple[str, tuple[date, date]], tuple[tuple[float, ...], ...]]
        | None = None,
    ) -> bool:
        """同窗口复核新旧策略：验证段为主，全段极端走弱时也保留旧策略。

        验证段是搜索过程中唯一参与选择的样本外窗口，先按常规阈值判定；过关后
        再按「训练起点 → 留出终点」重放全段。全段含 60% 训练样本，新研究在
        训练段上的样本内拟合优势会系统性抬高分数，所以全段只用更宽的阈值拦
        明显劣化，避免「验证段没差多少、全段明显变差」的新策略顶掉仍可用的
        旧策略。
        """

        windows = _candidate_replay_windows(candidate)
        validation = windows.get("validation")
        if validation is None:
            return True
        try:
            if replay is None:
                replay = self._individual_service_for_thread().full_period_metrics
            new = replay(candidate, *validation)
            old = replay(previous, *validation)
        except Exception:  # noqa: BLE001 - 复核失败时继续保留可运行的现有策略
            logger.exception("新旧策略同区间复核失败，保留现有策略")
            return True
        new_score = _finite_metric(new.get(objective))
        old_score = _finite_metric(old.get(objective))
        new_trades = _candidate_trade_count(new)
        if (
            new_trades is None
            or new_trades < MIN_VALIDATION_TRADES
            or new_score is None
            or old_score is None
            or new_score < old_score - _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN[objective]
        ):
            return True
        reference = (composite_reference or {}).get((objective, validation))
        if reference is not None:
            new_rank = _replacement_composite_score(new, reference)
            old_rank = _replacement_composite_score(old, reference)
            if new_rank is None or (
                old_rank is not None and new_rank - old_rank < _MIN_COMPOSITE_REPLACEMENT_GAIN
            ):
                return True
        if comparisons is not None:
            delta = {"score": new_score - old_score}
            new_drawdown = _finite_metric(new.get("max_drawdown"))
            old_drawdown = _finite_metric(old.get("max_drawdown"))
            if new_drawdown is not None and old_drawdown is not None:
                delta["drawdown"] = abs(new_drawdown) - abs(old_drawdown)
            comparisons[objective] = delta
        full = windows.get("full")
        if full is None:
            return False
        try:
            new_full = replay(candidate, *full)
            old_full = replay(previous, *full)
        except Exception:  # noqa: BLE001 - 复核失败时保留可运行的现有策略
            # 和验证段保持一致：无法判定就不替换。若这里返回 False，同一个底层
            # 故障（例如某类候选在全段必崩）会用“崩掉的新策略”顶掉还能跑的旧策略。
            logger.exception("新旧策略全段复核失败，保留现有策略")
            return True
        new_full_score = _finite_metric(new_full.get(objective))
        old_full_score = _finite_metric(old_full.get(objective))
        if new_full_score is None or old_full_score is None:
            return False
        return new_full_score < old_full_score - _CANDIDATE_FULL_PERIOD_DOWNGRADE_MARGIN[objective]

    def _backfill_full_period_metrics(
        self,
        ref: StockRef,
        entry: Mapping[str, object],
        *,
        start_date: date,
        end_date: date,
        source_job_id: str,
    ) -> dict[str, object] | None:
        if self._pool_store is None:
            return None
        automatic_value = entry.get("automatic_candidates")
        automatic_raw = automatic_value if isinstance(automatic_value, Mapping) else {}
        automatic: dict[str, object] = dict(automatic_raw)
        calculator = getattr(self._individual_service_for_thread(), "full_period_metrics", None)
        if not callable(calculator):
            return None
        changed = False
        full_period_failures: list[str] = []
        # 两个目标可能选出完全相同的候选（同一套规则、同一个 candidate_id）：全区间指标
        # 只算一次，但必须复制给另一个目标。以前去重后直接跳过第二个目标，那个目标就
        # 永远缺 full_period，增量预估一直把它算作「待重算」，重跑多少次都清不掉。
        seen: dict[str, Mapping[str, object] | None] = {}
        for objective in ("annual_return", "sharpe"):
            candidate_value = automatic.get(objective)
            if (
                not isinstance(candidate_value, Mapping)
                or isinstance(candidate_value.get("candidate_ref"), str)
                or candidate_value.get("replayable") is False
            ):
                continue
            candidate_key = str(
                candidate_value.get("candidate_hash")
                or candidate_value.get("candidate_id")
                or objective
            )
            needs_backfill = self._needs_full_period_backfill(
                {"automatic_candidates": {objective: candidate_value}}
            )
            if candidate_key in seen:
                cached = seen[candidate_key]
                if needs_backfill and cached is not None:
                    updated = dict(candidate_value)
                    current_metrics = _mapping(updated.get("metrics"))
                    updated["metrics"] = {**current_metrics, "full_period": dict(cached)}
                    automatic[objective] = updated
                    changed = True
                continue
            if not needs_backfill:
                existing = _mapping(_mapping(candidate_value.get("metrics")).get("full_period"))
                if existing:
                    seen[candidate_key] = existing
                continue
            try:
                full_metrics = calculator(candidate_value, start_date, end_date)
            except Exception:  # noqa: BLE001 - display metric backfill must not discard cached winners
                logger.exception("全区间策略收益补算失败: %s %s", ref.symbol, objective)
                failed_candidate = dict(candidate_value)
                _mark_full_period_error(failed_candidate, "replay_failed")
                automatic[objective] = failed_candidate
                full_period_failures.append(objective)
                changed = True
                seen[candidate_key] = None
                continue
            if not isinstance(full_metrics, Mapping):
                failed_candidate = dict(candidate_value)
                _mark_full_period_error(failed_candidate, "invalid_result")
                automatic[objective] = failed_candidate
                full_period_failures.append(objective)
                changed = True
                seen[candidate_key] = None
                continue
            seen[candidate_key] = full_metrics
            updated = dict(candidate_value)
            current_metrics = _mapping(updated.get("metrics"))
            updated["metrics"] = {**current_metrics, "full_period": dict(full_metrics)}
            automatic[objective] = updated
            changed = True
        if not changed:
            return None
        return {
            "market": ref.market,
            "code": ref.code,
            "name": str(entry.get("name") or ref.name or ""),
            "annual_candidate": automatic.get("annual_return"),
            "sharpe_candidate": automatic.get("sharpe"),
            "full_period_errors": full_period_failures,
            "benchmark": entry.get("benchmark"),
            "data_fingerprint": str(entry.get("data_fingerprint") or ""),
            "market_fingerprint": str(entry.get("market_fingerprint") or ""),
            "config_fingerprint": str(entry.get("config_fingerprint") or ""),
            "source_job_id": source_job_id,
        }


def _individual_config(
    ref: StockRef,
    start_date: date,
    end_date: date,
    value_ids: Sequence[str],
    signal_ids: Sequence[str],
    settings: Mapping[str, object],
) -> IndividualResearchConfig:
    return IndividualResearchConfig(
        market=ref.market,
        code=ref.code,
        name=ref.name or "",
        # 研究起点取「股票自身数据起点」与「统一研究起点」的较晚者：2016 年后才
        # 上市的票从上市起跑；老票被 RESEARCH_START 裁剪，2015 全年只作引擎的
        # 指标预热。注意这里必须是两者取较晚，不能让 first_date 单方面优先——
        # 那会把老票的研究窗口又拉回 2015，预热段就混进研究样本了。
        start_date=max(ref.first_date, start_date) if ref.first_date else start_date,
        end_date=min(ref.last_date or end_date, end_date),
        value_ids=tuple(value_ids),
        signal_ids=tuple(signal_ids),
        reversal_multiple=cast(float, settings["reversal_multiple"]),
        max_hold_days=cast("int | None", settings["max_hold_days"]),
        atr_window=cast(int, settings["atr_window"]),
        min_bars=cast(int, settings["min_bars"]),
        horizon=cast(int, settings["horizon"]),
        candidate_limit=cast(int, settings["candidate_limit"]),
        risk_trials=cast(Literal[1000, 2000, 3000], settings["risk_trials"]),
        initial_cash=cast(float, settings["initial_cash"]),
        commission=cast(float, settings["commission"]),
        min_commission=cast(float, settings["min_commission"]),
        stamp_tax=cast(float, settings["stamp_tax"]),
        slippage=cast(float, settings["slippage"]),
        execution=cast(Literal["next_open", "next_close"], settings["execution"]),
        position_mode="full",
        split_windows=None,
        common_split_metadata=None,
        # 每只标的都把自己的前 268 根让给指标计算：老票在 2016-01-01 之前只有
        # 2015 年那 244 根，不够的部分由研究起点再往后让（见 _apply_warmup_window），
        # 剩下的样本不足 244 根就判「上市历史不足」。
        warmup_bars=RESEARCH_WARMUP_BARS,
        min_research_bars=MIN_RESEARCH_BARS,
    )


class ResearchConfig(NamedTuple):
    """一次研究请求的口径：设置、指标目录与它们的指纹。"""

    settings: dict[str, object]
    catalog: IndicatorCatalog
    fingerprint: str


def _research_config(payload: Mapping[str, object], risk_trials: int) -> ResearchConfig:
    """把"这次研究用什么口径"算成一份设置 + 指纹。

    任务的复用判定与页面上的「待重算」预估必须走这里同一份代码：两边各算一套的话，
    预估迟早会和真实工作量不一致，而用户就是拿这个数决定要不要点增量更新。
    """

    catalog = default_indicator_catalog()
    settings = _research_settings(payload, risk_trials)
    settings["value_ids"] = list(catalog.value_ids)
    settings["signal_ids"] = list(catalog.signal_ids)
    formula_ids = {
        value_id.split(".", 1)[0] for value_id in (*catalog.value_ids, *catalog.signal_ids)
    }
    settings["formula_versions"] = {
        formula_id: FORMULA_REGISTRY.formula(formula_id).cache_version
        for formula_id in sorted(formula_ids)
    }
    from aquest.individual_research.search_policy import search_policy_settings

    settings["search_policy"] = search_policy_settings()
    settings["algorithm_version"] = MARKET_POOL_ALGORITHM_VERSION
    return ResearchConfig(settings, catalog, _fingerprint(settings))


def _research_settings(
    payload: Mapping[str, object],
    risk_trials: int,
) -> dict[str, object]:
    # 显式 None = 不限制（对照实验用）；键缺席 = 按默认 20 个交易日收口。
    raw_max_hold = payload.get("max_hold_days", DEFAULT_MAX_HOLD_DAYS)
    settings: dict[str, object] = {
        "max_hold_days": (
            None
            if raw_max_hold is None
            else _positive_int(raw_max_hold, DEFAULT_MAX_HOLD_DAYS, "最长持仓交易日")
        ),
        "reversal_multiple": _positive_float(payload.get("reversal_multiple"), 2.0, "反转阈值"),
        "atr_window": _positive_int(payload.get("atr_window"), 14, "ATR 周期"),
        "min_bars": _positive_int(payload.get("min_bars"), 5, "最短波段交易日"),
        "horizon": _positive_int(payload.get("horizon"), 10, "波段预测窗口"),
        "candidate_limit": CANDIDATE_LIMIT,
        "risk_trials": risk_trials,
        "initial_cash": 1_000_000.0,
        "commission": 0.0001,
        "min_commission": 0.1,
        "stamp_tax": 0.001,
        "slippage": 0.0,
        "execution": "next_open",
        "split_policy": {
            "method": "per_stock_trading_days",
            "train_ratio": 0.6,
            "validation_ratio": 0.2,
            "holdout_ratio": 0.2,
            "purge_trading_days": _positive_int(payload.get("horizon"), 10, "波段预测窗口"),
        },
    }
    return settings


def _market_fingerprint(adapter: BatchMarketDataAdapter, ref: StockRef) -> str:
    return frame_fingerprint(adapter.read_stock(ref))


#: 个股基准的口径版本。改动一字就意味着存量 ``benchmark_json`` 全部作废：
#: 早期版本用不复权收盘价算买入持有，漏掉全部分红，基准被系统性低估。版本号写进
#: 存下来的 benchmark 里，:meth:`MarketStrategyPoolService._prior_entries` 只把版本
#: 对得上的行算作"已有基准"，其余的在下次全市场重选时补算——不然旧的错数字会一直
#: 躺在那儿，改了代码页面上却看不出变化。
BENCHMARK_CALIBER_VERSION = "buy-hold-dividend-adjusted-1"

#: SQL 里判断 benchmark 是否属于当前口径的 LIKE 片段。``strategy_pool/store.py``
#: 的 ``_dump_json`` 用紧凑分隔符落盘，键名格式固定，靠字符串匹配可以避免把整个
#: JSON 列读回来（每张表几千行）。
_BENCHMARK_VERSION_LIKE = f'%"caliber_version":"{BENCHMARK_CALIBER_VERSION}"%'


def _symbol_corporate_actions(
    adapter: BatchMarketDataAdapter,
    ref: StockRef,
) -> tuple[CorporateAction, ...]:
    """该标的的分红送转事件；适配器不支持时返回空，退化成不复权口径。

    取不到事件就用不复权价：基准算不出来只是少一个参考数，不该把策略研究整个拖垮。
    ``getattr`` 探测是因为 ``BatchMarketDataAdapter`` 协议没声明这个方法——生产注入
    的 ``StoreMarketDataAdapter`` 有，测试替身没有。
    """

    reader = getattr(adapter, "read_corporate_actions", None)
    if not callable(reader):
        return ()
    return tuple(reader(ref))


def _symbol_benchmark(
    adapter: BatchMarketDataAdapter,
    ref: StockRef,
    config: IndividualResearchConfig,
    split_metadata: Mapping[str, object],
) -> dict[str, object] | None:
    """Summarize close-to-close buy-and-hold returns for the same research windows.

    价格先按分红送转事件校正：基准回答的是"一直拿着会怎样"，而持有者会收到现金
    分红。不复权口径会把这部分收益全部漏掉——浦发银行 2015~2026 名义 -41%，按
    持有者现金流算实际 +31%，用它当基准，跑输的策略会显示成跑赢。
    """

    try:
        frame = adapter.read_stock(ref)
        actions = _symbol_corporate_actions(adapter, ref)
        if actions:
            frame = mark_adjusted(frame, actions)
        return _summarize_symbol_benchmark(frame, config, split_metadata)
    except Exception:  # noqa: BLE001 - a missing benchmark must not discard a valid strategy
        logger.debug("计算个股基准失败: %s", ref.symbol, exc_info=True)
        return None


def _summarize_symbol_benchmark(
    frame: pd.DataFrame,
    config: IndividualResearchConfig,
    split_metadata: Mapping[str, object],
) -> dict[str, object] | None:
    if frame.empty or "date" not in frame or "close" not in frame:
        return None

    dates = pd.to_datetime(frame["date"], errors="coerce")
    closes = pd.to_numeric(frame["close"], errors="coerce").to_numpy(dtype=float)
    valid = dates.notna().to_numpy() & np.isfinite(closes) & (closes > 0)
    if int(valid.sum()) < 2:
        return None
    bars = pd.DataFrame(
        {
            "date": dates[valid].dt.date.to_numpy(),
            "close": closes[valid],
        }
    ).sort_values("date")

    windows = dict(config.split_windows or {})
    observed_windows = _mapping(split_metadata.get("observed_windows"))
    for phase in ("train", "validation", "holdout"):
        observed = _mapping(observed_windows.get(phase))
        start = parse_iso_date(observed.get("start_date"))
        end = parse_iso_date(observed.get("end_date"))
        if start is not None and end is not None:
            windows[phase] = (start, end)

    periods: dict[str, tuple[date, date]] = {
        "full_period": (config.start_date, config.end_date),
        **windows,
    }
    benchmark: dict[str, object] = {
        "label": "个股买入持有",
        "method": "同区间首尾收盘价持有，价格按分红送转校正（分红再投资口径），未计交易费用",
        "caliber_version": BENCHMARK_CALIBER_VERSION,
    }
    for phase, (start, end) in periods.items():
        selected = bars.loc[bars["date"].between(start, end)]
        if len(selected) < 2:
            benchmark[phase] = None
            continue
        prices = selected["close"].to_numpy(dtype=float)
        performance = curve_performance(prices / prices[0] * config.initial_cash)
        benchmark[phase] = {
            "start_date": selected["date"].iloc[0].isoformat(),
            "end_date": selected["date"].iloc[-1].isoformat(),
            "bars": len(selected),
            **{
                key: performance.get(key)
                for key in ("total_return", "annual_return", "sharpe", "max_drawdown")
            },
        }
    return benchmark


def _prior_updated_at(
    prior: tuple[str, str, str, bool, datetime | None] | None,
) -> datetime:
    """上次研究完成时间；没有历史条目的按「最久没研究」处理。"""

    value = prior[4] if prior is not None else None
    return value or datetime.min


def _sort_pending_oldest_first(
    refs: Sequence[StockRef],
    prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
) -> list[StockRef]:
    """按上次研究时间升序排队，让跑不完的那天也覆盖到整张名单。

    增量任务常在某个时间点被取消或跨天：固定按证券代码顺序时，每天都会从头开始，
    短重查周期下头部标的反复重研、尾部长期轮不到。改为欠账最久的先跑，当天跑多久
    都先补齐最久没看的标的；时间相同（或都没有历史）时按市场与代码保持确定性。
    """

    return sorted(
        refs,
        key=lambda ref: (
            _prior_updated_at(prior_entries.get((ref.market, ref.code))),
            ref.market,
            ref.code,
        ),
    )


def _same_candidate(
    annual: Mapping[str, object] | None,
    sharpe: Mapping[str, object] | None,
) -> bool:
    return bool(
        annual
        and sharpe
        and annual.get("candidate_hash")
        and annual.get("candidate_hash") == sharpe.get("candidate_hash")
    )


def _candidate_validation_metric(
    candidate: Mapping[str, object],
    objective: str,
) -> float | None:
    """取候选在验证段的目标分数（年化目标看 annual_return，夏普目标看 sharpe）。"""

    metrics = _mapping(candidate.get("metrics"))
    validation = _mapping(metrics.get("validation")) or _mapping(candidate.get("validation"))
    return _finite_metric(validation.get(objective))


def _candidate_holdout_return(candidate: Mapping[str, object]) -> float | None:
    """取候选在留出段的总收益，作为“明显变差”的第二道判断。"""

    metrics = _mapping(candidate.get("metrics"))
    holdout = _mapping(metrics.get("holdout")) or _mapping(candidate.get("holdout"))
    return _finite_metric(holdout.get("total_return"))


def _candidate_replay_windows(
    candidate: Mapping[str, object],
) -> dict[str, tuple[date, date]]:
    """候选里可用于重放复核的窗口：验证段与全段（训练起点 → 留出终点）。

    全段窗口由三段拼接得到，而不是直接读 ``full_period`` 指标：新旧候选要在
    同一区间上重放才有可比性，冻结下来的全区间指标属于各自研究时的终点。
    """

    split = _mapping(candidate.get("split_metadata"))
    observed = _mapping(split.get("observed_windows"))

    def bounds(name: str) -> tuple[date, date] | None:
        window = _mapping(observed.get(name)) or _mapping(split.get(name))
        start = parse_iso_date(window.get("start_date") or window.get("start"))
        end = parse_iso_date(window.get("end_date") or window.get("end"))
        if start is None or end is None or start > end:
            return None
        return start, end

    windows: dict[str, tuple[date, date]] = {}
    validation = bounds("validation")
    if validation is not None:
        windows["validation"] = validation
    train = bounds("train")
    holdout = bounds("holdout")
    if train is not None and holdout is not None:
        windows["full"] = (train[0], holdout[1])
    return windows


def _candidate_is_clearly_worse(
    candidate: Mapping[str, object],
    previous: Mapping[str, object],
    objective: str,
) -> bool:
    """新候选是否明显劣于旧候选；任一侧缺指标时不下结论，按不劣处理。"""

    new_validation = _candidate_validation_metric(candidate, objective)
    old_validation = _candidate_validation_metric(previous, objective)
    if (
        new_validation is not None
        and old_validation is not None
        and new_validation < old_validation - _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN[objective]
    ):
        return True
    new_holdout = _candidate_holdout_return(candidate)
    old_holdout = _candidate_holdout_return(previous)
    return (
        new_holdout is not None
        and old_holdout is not None
        and new_holdout < old_holdout - _CANDIDATE_HOLDOUT_DOWNGRADE_MARGIN
    )


def _sample_trade_count(metrics: Mapping[str, object]) -> int | None:
    value = metrics.get("closed_trades", metrics.get("total_trades"))
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return None
    return None


def _candidate_sample_inadequate(candidate: Mapping[str, object]) -> bool:
    """候选样本是否不足（与列表里的「样本不足」徽章同一口径）。

    验证段或留出段任一不够就算不足。优先用研究落库时算好的 quality 徽章；
    老候选没有徽章时回退到两段的成交笔数，两样都缺就不下结论、按样本够处理。
    """

    quality = _mapping(candidate.get("quality"))
    badges = quality.get("badges")
    if isinstance(badges, list):
        if "样本不足" in badges:
            return True
        if "样本较充分" in badges:
            return False
    metrics = _mapping(candidate.get("metrics"))
    validation = _mapping(metrics.get("validation")) or _mapping(candidate.get("validation"))
    holdout = _mapping(metrics.get("holdout")) or _mapping(candidate.get("holdout"))
    validation_trades = _sample_trade_count(validation)
    holdout_trades = _sample_trade_count(holdout)
    if validation_trades is None or holdout_trades is None:
        return False
    return validation_trades < MIN_VALIDATION_TRADES or holdout_trades < MIN_HOLDOUT_TRADES


def _resolve_automatic_candidate(
    automatic: Mapping[str, object],
    objective: str,
) -> Mapping[str, object] | None:
    """取自动候选；``sharpe`` 的 ``candidate_ref`` 指回 ``annual_return`` 时解开引用。"""

    candidate = automatic.get(objective)
    if not isinstance(candidate, Mapping):
        return None
    reference = candidate.get("candidate_ref")
    if isinstance(reference, str):
        candidate = automatic.get(reference)
    return candidate if isinstance(candidate, Mapping) else None


def _replacement_reference(
    entries: Mapping[tuple[str, str], Mapping[str, object]],
) -> dict[tuple[str, tuple[date, date]], tuple[tuple[float, ...], ...]]:
    """Freeze one reference distribution per objective and exact validation window."""
    samples: dict[tuple[str, tuple[date, date]], list[tuple[float, ...]]] = {}
    for entry in entries.values():
        automatic = _mapping(entry.get("automatic_candidates"))
        for objective in ("annual_return", "sharpe"):
            candidate = _resolve_automatic_candidate(automatic, objective) or {}
            if candidate.get("candidate_ref") or candidate.get("replayable") is False:
                continue
            window = _candidate_replay_windows(candidate).get("validation")
            metrics = _mapping(_mapping(candidate.get("metrics")).get("validation")) or _mapping(
                candidate.get("validation")
            )
            values = [_finite_metric(metrics.get(metric)) for metric in COMPOSITE_METRICS]
            if window is not None and all(value is not None for value in values):
                samples.setdefault((objective, window), []).append(
                    tuple(value for value in values if value is not None)
                )
    return {
        key: tuple(tuple(sorted(column)) for column in zip(*rows, strict=True))
        for key, rows in samples.items()
        if len(rows) >= _MIN_REPLACEMENT_REFERENCE_SIZE
    }


def _replacement_composite_score(
    metrics: Mapping[str, object], reference: tuple[tuple[float, ...], ...]
) -> float | None:
    percentiles = []
    for metric, column in zip(COMPOSITE_METRICS, reference, strict=True):
        value = _finite_metric(metrics.get(metric))
        if value is None:
            return None
        percentiles.append(bisect_left(column, value) / len(column))
    return sum(percentiles) / len(percentiles)


def _bottom_ranked_symbols(
    entries: Mapping[tuple[str, str], Mapping[str, object]],
    summaries: Mapping[tuple[str, str, str], Mapping[str, object]] | None,
    percent: int,
) -> set[tuple[str, str]]:
    """每个目标内按四项名次平均排序，取后 ``percent``% 的并集。

    指标优先用跟踪摘要里每天刷新的「截至最新收盘」全区间口径（与弱策略判定和页面
    列同源）；没有摘要、或摘要没覆盖到研究日时回退研究时冻结的候选指标。这样
    「横向垫底」看到的是当前表现，而不是研究那一刻的快照。
    名次口径与信号面板的综合排序一致：每项取「严格小于它的条目数 ÷ (n-1)」，
    同值并列；四项缺一不参与排名。只看自动候选（手工覆盖是用户的决定，重研
    不会替换它），两个目标各排各的，命中任一即算靠后。
    """

    bottom: set[tuple[str, str]] = set()
    for objective in ("annual_return", "sharpe"):
        samples: dict[tuple[str, str], tuple[float, ...]] = {}
        for key, entry in entries.items():
            candidate = _mapping(_mapping(entry.get("automatic_candidates")).get(objective))
            if candidate.get("replayable") is False or candidate.get("candidate_ref"):
                continue
            quality_metrics, _benchmark = fresh_quality_inputs(
                (summaries or {}).get((key[0], key[1], objective), {}),
                candidate,
                fallback_benchmark=benchmark_full_return(_mapping(entry.get("benchmark"))),
                research_end=research_end_from_entry(entry),
            )
            full = _mapping(_mapping(quality_metrics).get("full_period"))
            metrics: list[float] = []
            for metric in COMPOSITE_METRICS:
                value = _finite_metric(full.get(metric))
                if value is None:
                    break
                metrics.append(value)
            else:
                samples[key] = tuple(metrics)
        if len(samples) < MIN_BOTTOM_RANK_ENTRIES:
            continue
        size = len(samples)
        scores = {key: 0.0 for key in samples}
        for index in range(len(COMPOSITE_METRICS)):
            ordered = sorted(sample[index] for sample in samples.values())
            for key, sample in samples.items():
                scores[key] += bisect_left(ordered, sample[index]) / (size - 1)
        ranked = sorted(scores.items(), key=lambda item: (item[1], item[0]))
        cutoff = max(1, math.ceil(size * percent / 100))
        bottom.update(key for key, _ in ranked[:cutoff])
    return bottom


def _preserve_existing_candidate(
    candidate: Mapping[str, object] | None,
    previous: Mapping[str, object] | None,
    objective: str,
    is_worse: Callable[[Mapping[str, object], Mapping[str, object], str], bool],
) -> Mapping[str, object] | None:
    """重研结果不降级：新结果为空或明显变差时保留旧候选。"""

    if previous is None or previous.get("replayable") is False:
        return candidate
    if candidate is None or candidate.get("replayable") is False:
        return previous
    if previous.get("candidate_id") == candidate.get("candidate_id"):
        return candidate
    if _candidate_sample_inadequate(candidate) and not _candidate_sample_inadequate(previous):
        # 样本不足的策略信号不进买卖面板，换过去等于把仍在工作、样本充分的老策略
        # 静默停发；新策略本身仍会按定期重研继续跑，等样本够了再替换。
        return previous
    return previous if is_worse(candidate, previous, objective) else candidate


def _research_change(
    record: Mapping[str, object],
    previous: Mapping[str, object] | None,
    comparisons: Mapping[str, Mapping[str, float]],
) -> dict[str, object]:
    """只记录最终待写入的候选，复用和补指标不进入这条路径。"""

    automatic = _mapping(_mapping(previous).get("automatic_candidates"))
    next_automatic = {
        "annual_return": record.get("annual_candidate"),
        "sharpe": record.get("sharpe_candidate"),
    }
    before = {
        objective: _resolve_automatic_candidate(automatic, objective)
        for objective in next_automatic
    }
    after = {
        objective: _resolve_automatic_candidate(next_automatic, objective)
        for objective in next_automatic
    }
    changes = {}
    retained = False
    for objective, new in after.items():
        old = before[objective]
        if old is None or new is None:
            continue
        if old.get("candidate_id") == new.get("candidate_id"):
            retained = True
        elif objective in comparisons:
            changes[objective] = dict(comparisons[objective])
    return {
        "market": record["market"],
        "code": record["code"],
        "name": record.get("name"),
        "new": not any(before.values()) and any(after.values()),
        "retained": retained,
        "comparisons": changes,
    }


def _keep_better_automatic_candidates(
    record: Mapping[str, object],
    previous_entry: Mapping[str, object] | None,
    *,
    is_worse: Callable[
        [Mapping[str, object], Mapping[str, object], str], bool
    ] = _candidate_is_clearly_worse,
) -> dict[str, object]:
    """把重研结果与旧候选逐目标比较，避免刷新后丢掉仍可用的策略。

    只在同一研究口径下重研（弱策略/上线后衰减触发）时使用；配置变化后的重研
    属于用户主动改口径，不保留旧候选。旧候选被保留时，新记录里的基准和指纹
    仍用本次研究的值，后续跟踪会继续检验被保留的策略。
    """

    merged = dict(record)
    if not isinstance(previous_entry, Mapping):
        return merged
    automatic = _mapping(previous_entry.get("automatic_candidates"))
    previous_annual = _resolve_automatic_candidate(automatic, "annual_return")
    previous_sharpe = _resolve_automatic_candidate(automatic, "sharpe")
    current_annual_value = record.get("annual_candidate")
    current_annual = current_annual_value if isinstance(current_annual_value, Mapping) else None
    current_sharpe_value = record.get("sharpe_candidate")
    current_sharpe = current_sharpe_value if isinstance(current_sharpe_value, Mapping) else None
    if current_sharpe is not None and isinstance(current_sharpe.get("candidate_ref"), str):
        current_sharpe = current_annual
    annual = _preserve_existing_candidate(
        current_annual, previous_annual, "annual_return", is_worse
    )
    sharpe = _preserve_existing_candidate(current_sharpe, previous_sharpe, "sharpe", is_worse)
    merged["annual_candidate"] = dict(annual) if annual is not None else None
    merged["sharpe_candidate"] = dict(sharpe) if sharpe is not None else None
    return merged


def _fingerprint(settings: Mapping[str, object]) -> str:
    raw = json.dumps(dict(settings), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _symbol_from_payload(payload: Mapping[str, object]) -> tuple[str, str]:
    market = str(payload.get("market") or "").upper()
    code = str(payload.get("code") or "")
    if market not in {"SH", "SZ"} or len(code) != 6 or not code.isdigit():
        raise ValueError("单股重跑证券代码无效")
    return market, code


def _payload_session(value: object) -> date | None:
    """任务请求里的扫描日；格式不对就当没传，回落到本地判据。"""

    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


#: 研究范围可选板块。本地行情库只有 SH/SZ 两市的 A 股（没有北交所），
#: 所以三个板块穷尽了全部标的。
POOL_BOARDS: tuple[str, ...] = ("main", "chinext", "star")


def _symbol_board(market: str, code: str) -> str:
    """按代码前缀归类板块；不属于创业板/科创板的都算主板。"""

    prefix = code[:3]
    if market == "SH" and prefix in {"688", "689"}:
        return "star"
    if market == "SZ" and prefix in {"300", "301", "302"}:
        return "chinext"
    return "main"


def _boards_from_payload(payload: Mapping[str, object]) -> Sequence[str] | None:
    raw = payload.get("boards")
    if raw is None:
        return None
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("研究范围板块必须是 main/chinext/star 的列表")
    boards = [str(item) for item in raw]
    invalid = sorted(set(boards) - set(POOL_BOARDS))
    if invalid:
        raise ValueError(f"研究范围板块无效: {', '.join(invalid)}")
    if not boards:
        raise ValueError("研究范围至少要保留一个板块")
    return boards


def _trial_count(value: object) -> int:
    if isinstance(value, bool) or value not in {1000, 2000, 3000}:
        raise ValueError("退出风控寻优组数只支持 1000、2000 或 3000")
    return int(value)


def _positive_int(value: object, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) <= 0:
        raise ValueError(f"{label}必须大于 0")
    return int(value)


def _positive_float(value: object, default: float, label: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise ValueError(f"{label}必须大于 0")
    return float(value)


def _calendar_metadata(
    calendar: Sequence[date], windows: Mapping[str, tuple[date, date]], horizon: int
) -> dict[str, object]:
    return {
        "method": "所有证券共用 A 股已完成日线交易日历，按时间顺序切分 60/20/20",
        "train_ratio": 0.6,
        "validation_ratio": 0.2,
        "holdout_ratio": 0.2,
        "purge_trading_days": horizon,
        "calendar_days": len(calendar),
        "calendar_start": calendar[0].isoformat(),
        "calendar_end": calendar[-1].isoformat(),
        "holdout_policy": "留出段只复核最终策略，不参与选策和排序",
        **{
            phase: {
                "start": bounds[0].isoformat(),
                "end": bounds[1].isoformat(),
                "days": sum(bounds[0] <= day <= bounds[1] for day in calendar),
            }
            for phase, bounds in windows.items()
        },
    }


def _active_candidate(
    entry: Mapping[str, object] | None,
    objective: str,
) -> Mapping[str, object] | None:
    if entry is None:
        return None
    automatic = entry.get("automatic_candidates")
    overrides = entry.get("manual_overrides")
    automatic_map = automatic if isinstance(automatic, Mapping) else {}
    override_map = overrides if isinstance(overrides, Mapping) else {}
    candidate = override_map.get(objective) or automatic_map.get(objective)
    if isinstance(candidate, Mapping) and isinstance(candidate.get("candidate_ref"), str):
        candidate = automatic_map.get(candidate["candidate_ref"])
    return candidate if isinstance(candidate, Mapping) else None


def _parse_rule(raw: object) -> RuleGroup | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return RuleGroupRequest.model_validate(raw).to_model()
    except ValueError as exc:
        raise ValueError("策略规则格式无效") from exc


def _union_rule(buy: RuleGroup, sell: RuleGroup) -> RuleGroup:
    signals = tuple(dict.fromkeys((*buy.signals, *sell.signals)))
    conditions = tuple(dict.fromkeys((*buy.conditions, *sell.conditions)))
    required = tuple(dict.fromkeys((*buy.required_conditions, *sell.required_conditions)))
    if not signals and not conditions and not required:
        raise ValueError("策略规则为空")
    return RuleGroup(
        signals=signals,
        conditions=conditions,
        required_conditions=required,
        combine_mode="any",
    )


def _feature_ids(*rules: RuleGroup) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            value
            for rule in rules
            for condition in (*rule.conditions, *rule.required_conditions)
            for value in (condition.left_value, condition.right_value)
            if isinstance(value, str)
        )
    )


def _signal_row(
    ref: StockRef,
    candidate: Mapping[str, object],
    objective: str,
    as_of: str,
    signal_type: str,
) -> dict[str, object]:
    candidate_metrics = _mapping(candidate.get("metrics"))
    metrics = _mapping(candidate_metrics.get("validation"))
    holdout_metrics = _mapping(candidate_metrics.get("holdout"))
    full_period_metrics = _mapping(candidate_metrics.get("full_period"))
    return {
        "market": ref.market,
        "code": ref.code,
        "name": ref.name or "",
        "symbol": f"{ref.market}{ref.code}",
        "as_of_date": as_of,
        "signal_type": signal_type,
        "objective": objective,
        "total_return": _finite_metric(metrics.get("total_return")),
        "annual_return": _finite_metric(metrics.get("annual_return")),
        "full_period_return": _finite_metric(full_period_metrics.get("total_return")),
        "holdout_return": _finite_metric(holdout_metrics.get("total_return")),
        "sharpe": _finite_metric(metrics.get("sharpe")),
        "win_rate": _finite_metric(metrics.get("win_rate")),
        "payoff_ratio": _finite_metric(metrics.get("payoff_ratio")),
        "max_drawdown": _finite_metric(metrics.get("max_drawdown")),
        "validation_trades": _candidate_trade_count(metrics),
        "holdout_trades": _candidate_trade_count(holdout_metrics),
        "candidate_id": candidate.get("candidate_id"),
        "quality": candidate.get("quality"),
    }


def _candidate_trade_count(metrics: Mapping[str, object]) -> float | None:
    for key in ("closed_trades", "total_trades"):
        count = _finite_metric(metrics.get(key))
        if count is not None:
            return count
    return None


def _signal_state(
    ref: StockRef,
    state: str,
    candidate: Mapping[str, object] | None,
    objective: str,
    error: str | None = None,
) -> dict[str, object]:
    row = _signal_row(ref, candidate, objective, "", "") if candidate is not None else {}
    row.update({"status": state, "error": error})
    row.setdefault("market", ref.market)
    row.setdefault("code", ref.code)
    row.setdefault("name", ref.name or "")
    row.setdefault("symbol", f"{ref.market}{ref.code}")
    return row


def _holding_strategy_is_weak(
    holding: Mapping[str, object],
    entries: Mapping[tuple[str, str], Mapping[str, object]],
    objective: str,
    summaries: Mapping[tuple[str, str, str], Mapping[str, object]] | None = None,
) -> bool:
    """持仓行的策略质量过滤（2026-10-09 用户决策，三个信号列表口径一致）。

    判定用该目标当前生效候选（与持仓回放所用策略一致，手工覆盖优先）；条目
    缺失或候选无法判定时不隐藏——那是补算未覆盖的暂态，不该当作弱策略处理。
    """

    key = (str(holding.get("market") or ""), str(holding.get("code") or ""))
    entry = entries.get(key)
    candidate = _active_candidate(entry, objective)
    if candidate is None:
        return False
    summary = (summaries or {}).get((key[0], key[1], objective))
    metrics, benchmark_return = fresh_quality_inputs(
        summary,
        candidate,
        fallback_benchmark=benchmark_full_return(
            _mapping(entry.get("benchmark")) if entry else None
        ),
        research_end=research_end_from_entry(entry),
    )
    return strategy_is_weak(metrics, benchmark_return)


def _signal_sort_key(row: Mapping[str, object], objective: str) -> tuple[float, float, str]:
    primary = _finite_metric(row.get(objective))
    secondary = _finite_metric(
        row.get("sharpe" if objective == "annual_return" else "annual_return")
    )
    return (
        -primary if primary is not None else float("inf"),
        -secondary if secondary is not None else float("inf"),
        str(row.get("symbol") or ""),
    )


def _status_order(state: str) -> int:
    return {"buy": 0, "buy_sell": 0, "sell": 1, "flat": 2, "no_strategy": 3}.get(state, 4)


def _portfolio_strategies(
    entries: Sequence[Mapping[str, object]],
    refs: Sequence[StockRef],
    objective: PoolObjective,
    *,
    require_validation_metric: bool = True,
) -> tuple[dict[str, dict[str, object]], dict[str, float]]:
    risk_fields = (
        "stop_loss_pct",
        "stop_loss_mode",
        "stop_loss_atr_multiplier",
        "stop_loss_cooldown_days",
        "take_profit_pct",
        "take_profit_mode",
        "take_profit_atr_multiplier",
        "take_profit_cooldown_days",
        "trailing_stop_pct",
        "trailing_stop_mode",
        "trailing_stop_atr_multiplier",
        "trailing_stop_cooldown_days",
        "atr_period",
        # 最长持有天数是逐股策略自己的参数：组合回放必须带着它，否则 20 日的策略在
        # 池子里变成无限持有，而同一策略在跟踪账户里却按到期卖出。
        "max_hold_days",
    )
    entry_map = {(str(entry.get("market")), str(entry.get("code"))): entry for entry in entries}
    ranked: list[tuple[float, float, float, str, dict[str, object]]] = []
    for ref in refs:
        entry = entry_map.get((ref.market, ref.code))
        candidate = _active_candidate(entry, objective)
        if candidate is None or candidate.get("replayable") is False:
            continue
        buy_rule = _parse_rule(candidate.get("buy_rule"))
        sell_rule = _parse_rule(candidate.get("sell_rule"))
        if buy_rule is None or sell_rule is None:
            continue
        metrics = _mapping(_mapping(candidate.get("metrics")).get("validation"))
        primary = _finite_metric(metrics.get(objective))
        if primary is None and require_validation_metric:
            continue
        secondary_name = "sharpe" if objective == "annual_return" else "annual_return"
        secondary = _finite_metric(metrics.get(secondary_name))
        drawdown = _finite_metric(metrics.get("max_drawdown"))
        strategy_config = _mapping(candidate.get("config"))
        symbol_strategy: dict[str, object] = {
            "buy_rule": buy_rule,
            "sell_rule": sell_rule,
            "candidate_id": candidate.get("candidate_id"),
        }
        for key in risk_fields:
            if key in strategy_config:
                symbol_strategy[key] = strategy_config[key]
        symbol = ref.market + ref.code
        ranked.append(
            (
                -(primary if primary is not None else 0.0),
                -(secondary if secondary is not None else float("-inf")),
                abs(drawdown) if drawdown is not None else float("inf"),
                symbol,
                symbol_strategy,
            )
        )
    ranked.sort(key=lambda item: item[:4])
    strategies = {item[3]: item[4] for item in ranked}
    total = len(ranked)
    priorities = {item[3]: float(total - index) for index, item in enumerate(ranked)}
    return strategies, priorities


def _pool_portfolio_config(
    refs: Sequence[StockRef],
    strategies: Mapping[str, Mapping[str, object]],
    priorities: Mapping[str, float],
    *,
    start_date: date,
    end_date: date,
    max_positions: int = 5,
    initial_cash: float = 1_000_000.0,
) -> PortfolioBacktestConfig:
    return PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=tuple(
            f"{ref.market}:{ref.code}" for ref in refs if ref.market + ref.code in strategies
        ),
        instrument_types=("stock",),
        boards=(),
        selected_signals=(),
        combine_mode="any",
        minimum_matches=None,
        ranking_value="technical.rsi14",
        rank_order="desc",
        max_positions=max_positions,
        rebalance_frequency="daily",
        start_date=start_date,
        end_date=end_date,
        initial_cash=initial_cash,
        symbol_strategies=strategies,
        symbol_priority_scores=priorities,
    )


def _report(
    callback: PoolProgressCallback | None,
    completed: int,
    total: int,
    phase: str,
    symbol: str,
    skipped: int,
) -> None:
    if callback is not None:
        callback(
            completed,
            total,
            phase,
            {
                "overall_progress": completed / max(1, total),
                "completed_symbols": completed,
                "total_symbols": total,
                "current_symbol": symbol,
                "skipped_symbols": skipped,
            },
        )


__all__ = ["MarketStrategyPoolService"]
