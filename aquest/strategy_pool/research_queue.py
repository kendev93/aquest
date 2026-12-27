"""Research queue planning, reuse decisions and recheck scheduling."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.individual_research.service import IndividualStockResearchService
from aquest.market_data.models import StockRef

from .candidate_rules import (
    _BENCHMARK_VERSION_LIKE,
    INSUFFICIENT_RECHECK_DAYS,
    MIN_LISTING_HISTORY_DAYS,
    _research_calendar_date,
    _sort_pending_oldest_first,
    bottom_recheck_days,
    bottom_recheck_percent,
    no_strategy_recheck_days,
)
from .quality import (
    DEGRADATION_RECHECK_DAYS,
    WEAK_STRATEGY_CONFIRM_DAYS,
    benchmark_full_return,
    fresh_quality_inputs,
    post_launch_degraded,
    recent_degraded,
    strategy_is_weak,
    weak_confirmation_days,
    weak_strategy_recheck_days,
)
from .replacement import _bottom_ranked_symbols
from .service_base import _StrategyPoolServiceBase


class _ResearchBase(_StrategyPoolServiceBase):
    """Per-thread individual research service and shared candidate checks."""

    def _individual_service_for_thread(self) -> IndividualStockResearchService:
        if self._individual_service_factory is None:
            if self._individual_service is None:
                raise ValueError("全市场策略池研究引擎未配置：这个实例只用于预扫描统计")
            return self._individual_service
        service = getattr(self._research_local, "individual_service", None)
        if service is None:
            service = self._individual_service_factory()
            self._research_local.individual_service = service
        return service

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


@dataclass(frozen=True)
class _ResearchQueuePlan:
    pending: list[StockRef]
    reusable: list[StockRef]
    deferred: list[tuple[StockRef, date]]
    pending_reasons: dict[
        tuple[str, str], Literal["research_required", "missing_metrics", "recheck_due"]
    ]
    bottom_symbols: set[tuple[str, str]]


class _ResearchQueueMixin(_ResearchBase):
    """Queue planning, reuse checks and recheck due decisions for pool research."""

    def _plan_research_queue(
        self,
        refs: list[StockRef],
        prior_entries: Mapping[tuple[str, str], tuple[str, str, str, bool, datetime | None]],
        config_fingerprint: str,
        *,
        post_launch_summaries: Mapping[tuple[str, str, str], Mapping[str, object]],
        entries: Mapping[tuple[str, str], Mapping[str, object]],
        data_end: date | None,
    ) -> _ResearchQueuePlan:
        """Plan pending, reusable, and deferred stocks with one observation time."""
        bottom_symbols = _bottom_ranked_symbols(
            entries, post_launch_summaries, bottom_recheck_percent()
        )
        pending: list[StockRef] = []
        reusable: list[StockRef] = []
        deferred: list[tuple[StockRef, date]] = []
        pending_reasons: dict[
            tuple[str, str], Literal["research_required", "missing_metrics", "recheck_due"]
        ] = {}
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for ref in refs:
            key = (ref.market, ref.code)
            prior = prior_entries.get(key)
            until = self._insufficient_deferral(ref, prior, data_end=data_end, now=now)
            if until is not None:
                deferred.append((ref, until))
                continue
            if not self._can_reuse(prior, config_fingerprint, now=now):
                pending.append(ref)
                pending_reasons[key] = "research_required"
                continue
            if prior is not None and prior[2] in {"ready", "partial"}:
                entry = entries.get(key)
                if not prior[3] or (entry is not None and self._needs_full_period_backfill(entry)):
                    pending.append(ref)
                    pending_reasons[key] = "missing_metrics"
                    continue
                stock_post_launch = {
                    objective: post_launch_summaries.get((*key, objective), {})
                    for objective in ("annual_return", "sharpe")
                }
                if self._research_recheck_due(
                    entry,
                    prior,
                    stock_post_launch,
                    now=now,
                    symbol=key,
                    bottom_symbols=bottom_symbols,
                ):
                    pending.append(ref)
                    pending_reasons[key] = "recheck_due"
                    continue
            reusable.append(ref)
        return _ResearchQueuePlan(
            _sort_pending_oldest_first(pending, prior_entries),
            reusable,
            deferred,
            pending_reasons,
            bottom_symbols,
        )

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
        weak = _weak_strategy_due(
            automatic,
            post_launch=post_launch,
            benchmark_return=benchmark_return,
            research_end=prior[4].date(),
            current=current,
        )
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


def _weak_strategy_due(
    automatic: Mapping[str, object],
    *,
    post_launch: Mapping[str, Mapping[str, object]] | None,
    benchmark_return: float | None,
    research_end: date,
    current: datetime,
) -> bool:
    """判断自动候选是否满足弱策略重研条件（含连续确认天数）。"""

    for objective in ("annual_return", "sharpe"):
        candidate = _mapping(automatic.get(objective))
        if candidate.get("candidate_ref"):
            continue
        summary = _mapping((post_launch or {}).get(objective))
        metrics, objective_benchmark = fresh_quality_inputs(
            summary,
            candidate,
            fallback_benchmark=benchmark_return,
            research_end=research_end,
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
        return True
    return False
