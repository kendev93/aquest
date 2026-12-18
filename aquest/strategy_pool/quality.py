"""策略池信号展示的质量口径：样本不足与跑输基准的判定。

2026-10-09 用户决策：三个信号列表（当天触发买入 / 当天触发卖出 / 今日持仓中）
只展示「值得按其行动」的策略——全区间平仓交易不足或全区间跑输买入持有的
标的直接过滤；这类策略在增量研究里按 ``WEAK_STRATEGY_RECHECK_DAYS`` 的节奏
重新寻优（与 ``no_strategy`` 的定期重查同款机制，见 service._can_reuse）。

口径一律用全区间（2016 年至今的实际回放），与「全市场标的状态」表格的
「策略收益 vs 全段基准」完全一致。判定函数只吃候选指标与基准值两个输入，
供信号扫描（service._scan_signals）、跟踪投影（tracking_runner）与增量复用
判定三处共用——三条路径的口径必须一致，改动要同时过这三处。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime

from aquest.runtime_settings import int_setting

#: 全区间平仓交易低于该笔数的策略，胜率 / 盈亏比统计上不可信（2026-10-09 用户选定）。
WEAK_STRATEGY_MIN_TRADES = 20

#: 弱策略的重新寻优节奏（自然日），从上次研究完成时间起算，可用
#: ``AQUEST_POOL_WEAK_RECHECK_DAYS`` 覆盖。默认 7 天（2026-11-10 用户决策）：
#: 与「连续 5 个交易日判弱」的确认窗口对齐，确认后不必再空等两周多；实测池内
#: 约 890 只弱策略，按 7 天分摊约 130 只/天，仍在日常研究时长之内。再短会让同一套
#: 规则被反复重选、白跑寻优。


def weak_strategy_recheck_days() -> int:
    """弱策略的重研周期（自然日），每次判定时读取当前设置。"""

    return int_setting("pool_weak_recheck_days")


#: 上线后衰减判定（2026-10-09 用户决策）：跟踪回放的「上线后收益」对照同窗口
#: 买入持有基准；上线不满该交易日数不判定——窗口太短噪声大，一波回调就会误杀。
POST_LAUNCH_MIN_TRADING_DAYS = 60

#: 上线后收益跑输同窗口基准超过该幅度即视为衰减（净费用口径对基准未计费用，
#: 有轻微利于触发的偏置，阈值取 10% 吸收它）。
POST_LAUNCH_MAX_UNDERPERFORMANCE = 0.10

#: 近期衰减的滚动窗口（交易日）。「上线以来累计」跑输要先把上线后的利润垫亏完
#: 才会触发，先赚 200% 再横盘一年也看不出来；滚动窗口只看最近一段，用来抓
#: 长期盈利之后的近期失效（2026-10-30 用户决策）。
POST_LAUNCH_RECENT_WINDOW_DAYS = 60

#: 弱策略要连续多少个交易日成立才会排进重研队列。指标改成每天延长之后，一天的
#: 跑输就触发重研会把队列搅乱；跟踪摘要里的 ``weak_since`` 记录第一次判弱的那天，
#: 连续满该交易日数才排队（2026-10-27 用户决策：展示用最新口径，重研要确认趋势；
#: 2026-10-30 改为按交易日计数，周末不再替策略凑天数）。
WEAK_STRATEGY_CONFIRM_DAYS = 5

#: 上线后衰减触发重研的最小间隔（自然日，从上次研究完成时间起算）。衰减窗口本身
#: 是 60 个交易日：重研后如果胜出的仍是同一套规则，跟踪版本和上线日都不变，滚动
#: 窗口会继续判弱；没有这道冷却，自动增量研究每天都会把同一只重新寻优一次。
DEGRADATION_RECHECK_DAYS = 21

REASON_INSUFFICIENT_SAMPLE = "insufficient_sample"
REASON_UNDERPERFORMING = "underperforming"


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def benchmark_full_return(benchmark: Mapping[str, object] | None) -> float | None:
    """条目 benchmark 结构里的全区间基准收益（与前端 benchmarkReturn 同口径）。"""

    if not isinstance(benchmark, Mapping):
        return None
    full = benchmark.get("full_period")
    if not isinstance(full, Mapping):
        return None
    return _finite(full.get("total_return"))


def weak_strategy_reasons(
    metrics: Mapping[str, object] | None,
    benchmark_return: float | None,
) -> tuple[str, ...]:
    """返回候选策略命中的质量缺陷；空元组表示可以正常展示 / 复用。

    - ``insufficient_sample``：全区间平仓交易不足 ``WEAK_STRATEGY_MIN_TRADES`` 笔。
    - ``underperforming``：全区间策略收益低于同口径基准（分红再投资买入持有）。
    - 全区间指标缺失时无法判定（增量补算机制会填上），视为不命中，避免把
      尚未补算的老条目整体隐藏；基准缺失时只判样本不判收益。
    """

    full = metrics.get("full_period") if isinstance(metrics, Mapping) else None
    full = full if isinstance(full, Mapping) else {}
    reasons: list[str] = []
    closed = _finite(full.get("closed_trades"))
    if closed is not None and closed < WEAK_STRATEGY_MIN_TRADES:
        reasons.append(REASON_INSUFFICIENT_SAMPLE)
    strategy_return = _finite(full.get("total_return"))
    if (
        strategy_return is not None
        and benchmark_return is not None
        and strategy_return < benchmark_return
    ):
        reasons.append(REASON_UNDERPERFORMING)
    return tuple(reasons)


def strategy_is_weak(
    metrics: Mapping[str, object] | None,
    benchmark_return: float | None,
) -> bool:
    """便捷判断：候选策略是否命中任一质量缺陷。"""

    return bool(weak_strategy_reasons(metrics, benchmark_return))


def post_launch_degraded(summary: Mapping[str, object] | None) -> bool:
    """上线后衰减：上线满窗口且上线后收益跑输同窗口基准超过阈值。

    三个输入都来自跟踪回放摘要（``post_launch_days`` / ``post_launch_return`` /
    ``post_launch_benchmark_return``，由 tracking.replay_account 写入）；任一
    缺失（老快照尚未刷新）视为不衰减，与 ``buy_blocked_reason`` 的灰度方式一致。
    """

    if not isinstance(summary, Mapping):
        return False
    days = _finite(summary.get("post_launch_days"))
    post = _finite(summary.get("post_launch_return"))
    benchmark = _finite(summary.get("post_launch_benchmark_return"))
    if days is None or post is None or benchmark is None:
        return False
    if days < POST_LAUNCH_MIN_TRADING_DAYS:
        return False
    return (post - benchmark) < -POST_LAUNCH_MAX_UNDERPERFORMANCE


def recent_degraded(summary: Mapping[str, object] | None) -> bool:
    """近期衰减：最近 ``POST_LAUNCH_RECENT_WINDOW_DAYS`` 个交易日跑输同窗口基准。

    与 :func:`post_launch_degraded` 的区别是只看最近一段，不管上线以来累计赚了
    多少。三个输入由 ``tracking.replay_account`` 从跟踪净值和复权收盘价写入；
    老快照缺字段时返回 False，下一轮跟踪刷新后自然补齐。
    """

    if not isinstance(summary, Mapping):
        return False
    days = _finite(summary.get("recent_days"))
    recent = _finite(summary.get("recent_return"))
    benchmark = _finite(summary.get("recent_benchmark_return"))
    if days is None or recent is None or benchmark is None:
        return False
    if days < POST_LAUNCH_RECENT_WINDOW_DAYS:
        return False
    return (recent - benchmark) < -POST_LAUNCH_MAX_UNDERPERFORMANCE


def weak_confirmation_days(
    summary: Mapping[str, object] | None,
    now: datetime,
) -> int | None:
    """连续判弱的交易日数；老快照没有计数时退回自然日差。

    跟踪回放按净值行数写入 ``weak_trading_days``，不受周末和节假日影响；升级前
    的摘要只有 ``weak_since``，用自然日差保持原来的行为，等下一轮回放换新字段。
    """

    if not isinstance(summary, Mapping):
        return None
    raw = summary.get("weak_trading_days")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(0, raw)
    return weak_since_days(summary, now)


def research_end_from_entry(entry: Mapping[str, object] | None) -> date | None:
    """条目里研究结论写下的日期（``updated_at``），用来判断回放窗口是否可比。"""

    if not isinstance(entry, Mapping):
        return None
    raw = entry.get("updated_at")
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _covers_research(fresh: Mapping[str, object], research_end: date | None) -> bool:
    """回放窗口是否至少覆盖到研究结论写下的那天。

    正常日更下回放窗口只会比研究窗口更长；数据被清过、或构造出来的短窗口夹具
    里，回放会更短，这时拿它判「样本不足」会把正常策略误伤。
    """

    if research_end is None:
        return True
    as_of = fresh.get("as_of_date")
    if not isinstance(as_of, str) or len(as_of) < 10:
        return False
    return as_of[:10] >= research_end.isoformat()


def fresh_quality_inputs(
    summary: Mapping[str, object] | None,
    candidate: Mapping[str, object] | None,
    *,
    fallback_benchmark: float | None = None,
    research_end: date | None = None,
) -> tuple[Mapping[str, object] | None, float | None]:
    """弱策略判定用的（指标, 基准收益）：优先跟踪摘要里的最新口径。

    摘要里的 ``full_period`` / ``benchmark`` 是每天回放到最新收盘的；没有这两块
    （升级前的老快照）就回退研究时冻结的候选指标与条目基准，绝不因为缺字段把
    策略误判成弱或强。

    只有研究时算过全区间指标的条目才切到最新口径：没有研究指标的条目本来就不
    参与质量过滤，而回放窗口比研究窗口短的情形（数据被清过、构造出来的夹具）下
    拿一个更短的窗口判「样本不足」会把正常策略误伤。
    """

    summary_map = summary if isinstance(summary, Mapping) else {}
    metrics = candidate.get("metrics") if isinstance(candidate, Mapping) else None
    if not isinstance(metrics, Mapping):
        return None, fallback_benchmark
    fresh = summary_map.get("full_period")
    if isinstance(fresh, Mapping) and _covers_research(fresh, research_end):
        benchmark_block = summary_map.get("benchmark")
        value = benchmark_full_return(
            benchmark_block if isinstance(benchmark_block, Mapping) else None
        )
        return (
            {"full_period": fresh},
            value if value is not None else fallback_benchmark,
        )
    return metrics, fallback_benchmark


def weak_since_days(summary: Mapping[str, object] | None, now: datetime) -> int | None:
    """摘要里第一次判弱那天距今多少天；没有记录或格式不认识时返回 None。

    返回 None 表示「判不了」。调用方要把它和「当前是否判弱」分开处理：老快照
    没有这个字段时按老行为走，新快照有字段时要求连续满确认天数。
    """

    if not isinstance(summary, Mapping):
        return None
    raw = summary.get("weak_since")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        since = date.fromisoformat(raw[:10])
    except ValueError:
        return None
    return max(0, (now.date() - since).days)
