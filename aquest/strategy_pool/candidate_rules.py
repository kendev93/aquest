"""Pure configuration, symbol, benchmark, and rule helpers for the strategy pool."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Literal, NamedTuple, cast

import numpy as np
import pandas as pd

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.formulas.registry import FORMULA_REGISTRY
from aquest.indicators.cache import frame_fingerprint
from aquest.individual_research.models import IndividualResearchConfig
from aquest.individual_research.search_policy import CANDIDATE_LIMIT
from aquest.market_data.adapter import BatchMarketDataAdapter
from aquest.market_data.adjustment import CorporateAction, mark_adjusted
from aquest.market_data.dates import parse_iso_date
from aquest.market_data.models import StockRef
from aquest.market_data.sync_session import shanghai_now
from aquest.portfolio_backtest.benchmark import curve_performance
from aquest.portfolio_backtest.models import PortfolioBacktestConfig
from aquest.runtime_settings import int_setting
from aquest.screening.rules import RuleGroup
from aquest.strategy_discovery.candidates import DEFAULT_MAX_HOLD_DAYS
from aquest.strategy_discovery.catalog import IndicatorCatalog, default_indicator_catalog
from aquest.web.schemas.screening import RuleGroupRequest

from .quality import (
    benchmark_full_return,
    fresh_quality_inputs,
    research_end_from_entry,
    strategy_is_weak,
)

PoolObjective = Literal["annual_return", "sharpe"]
logger = logging.getLogger(__name__)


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
#: 综合排行的四项，与信号面板「综合（年化·夏普·胜率·盈亏比 名次平均）」同一套。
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
