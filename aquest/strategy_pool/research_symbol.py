"""Single-symbol research execution for full-universe strategy pool runs."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from typing import Literal

from aquest.coercion import as_mapping as _mapping
from aquest.individual_research.models import IndividualResearchConfig
from aquest.individual_research.service import (
    IndividualStockResearchService,
    InsufficientResearchHistoryError,
)
from aquest.market_data.models import StockRef
from aquest.market_data.store_base import MarketDataStoreError

from .candidate_rules import (
    MIN_LISTING_HISTORY_DAYS,
    MIN_RESEARCH_BARS,
    RESEARCH_WARMUP_BARS,
    _mark_full_period_error,
    _market_fingerprint,
    _symbol_benchmark,
)
from .phase_timing import PhaseTimings
from .progress import _TickerProgress
from .replacement import _same_candidate
from .research_queue import _ResearchBase
from .selection import ObjectiveCandidate, summarize_objective_winners

logger = logging.getLogger(__name__)

#: backend 落库与跟踪快照都要独占整个行情库，研究进程这时连只读句柄都拿不到。等到预算
#: 用尽（worker 侧默认 25 秒）就抛错——以前这会把这只标的几十到几百秒的已完成研究直接
#: 扔掉：2026-10-19 一轮里 16 只全是这么失败的。所以先退避重跑，重跑用尽才记失败。
_TRANSIENT_DB_RETRIES = 2
_TRANSIENT_DB_RETRY_SECONDS = (30.0, 90.0)


class _ResearchSymbolMixin(_ResearchBase):
    """Methods for researching one symbol and building its persisted record."""

    @staticmethod
    def _ensure_listing_history(ref: StockRef, config: IndividualResearchConfig) -> None:
        """上市历史不足自然日门槛时抛出带排期信息的异常。"""

        if ref.first_date is None or config.end_date is None:
            return
        observed_days = (config.end_date - ref.first_date).days
        policy_days = MIN_LISTING_HISTORY_DAYS
        if observed_days >= policy_days:
            return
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

    @staticmethod
    def _run_individual_with_retry(
        individual_service: IndividualStockResearchService,
        ref: StockRef,
        config: IndividualResearchConfig,
        progress: _TickerProgress,
        abort_check: Callable[[], bool] | None,
    ) -> dict[str, object]:
        """调用个股研究服务；行情库被独占时退避重跑，次数用尽才抛出。"""

        retries_left = _TRANSIENT_DB_RETRIES
        retried = 0
        while True:
            try:
                return individual_service.run(config, progress, abort_check)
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

    def _resolve_market_fingerprint(
        self,
        ref: StockRef,
        result: Mapping[str, object],
        previous_market_fingerprint: str,
    ) -> str:
        """核对研究结果里的行情指纹，研究期间行情变化时抛出异常。"""

        result_market_fingerprint = result.get("market_fingerprint")
        if not isinstance(result_market_fingerprint, str) or not result_market_fingerprint:
            result_market_fingerprint = previous_market_fingerprint or _market_fingerprint(
                self._adapter, ref
            )
        if previous_market_fingerprint and result_market_fingerprint != previous_market_fingerprint:
            raise ValueError("研究期间本地行情发生变化，请重新运行该股票")
        return result_market_fingerprint

    @staticmethod
    def _record_stage_durations(
        ref: StockRef,
        result: Mapping[str, object],
        timings: PhaseTimings,
    ) -> None:
        """把个股研究结果里的阶段耗时记入时间线并输出一行日志。"""

        # 研究结果里现成的阶段耗时此前没有任何落出口，全市场跑起来后时间去向
        # 无从回答。逐股一行 INFO：量小、可 grep，是后续优化取舍的依据。
        stage_durations = result.get("stage_durations_seconds")
        if not isinstance(stage_durations, Mapping):
            return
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

    @staticmethod
    def _effective_research_start(
        config: IndividualResearchConfig,
        result: Mapping[str, object],
    ) -> date:
        """研究服务会把起点后移到该标的自己的预热段之后，全区间口径沿用同一有效起点。"""

        effective_start = config.start_date
        result_start = result.get("start_date")
        if isinstance(result_start, str):
            try:
                effective_start = date.fromisoformat(result_start[:10])
            except ValueError:
                pass
        return effective_start

    @staticmethod
    def _select_pool_candidates(
        result: Mapping[str, object],
        config: IndividualResearchConfig,
        mode: Literal["full", "single"],
    ) -> tuple[ObjectiveCandidate | None, ObjectiveCandidate | None, object]:
        """按年化与夏普两个目标选出候选，并处理同候选复用与 split_metadata 透传。"""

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
        return annual_candidate, sharpe_candidate, split_metadata

    @staticmethod
    def _attach_full_period_metrics(
        individual_service: IndividualStockResearchService,
        ref: StockRef,
        candidates: Sequence[ObjectiveCandidate | None],
        effective_start: date,
        end_date: date,
    ) -> list[str]:
        """为两个目标候选补算全区间展示指标，返回失败候选键列表。"""

        full_period_failures: list[str] = []
        full_period_metrics = getattr(individual_service, "full_period_metrics", None)
        if not callable(full_period_metrics):
            return full_period_failures
        calculated: set[str] = set()
        for candidate in candidates:
            if candidate is None or isinstance(candidate.get("candidate_ref"), str):
                continue
            candidate_key = str(
                candidate.get("candidate_id") or candidate.get("candidate_hash") or id(candidate)
            )
            if candidate_key in calculated:
                continue
            calculated.add(candidate_key)
            try:
                full_metrics = full_period_metrics(
                    candidate,
                    effective_start,
                    end_date,
                )
            except Exception:  # noqa: BLE001 - full-period display metrics do not discard a valid strategy
                logger.exception("全区间策略收益回测失败: %s", ref.symbol)
                _mark_full_period_error(candidate, "replay_failed")
                full_period_failures.append(candidate_key)
                continue
            current_metrics = _mapping(candidate.get("metrics"))
            candidate["metrics"] = {**current_metrics, "full_period": full_metrics}
        return full_period_failures

    @staticmethod
    def _build_research_record(
        *,
        ref: StockRef,
        job_id: str,
        mode: Literal["full", "single"],
        config_fingerprint: str,
        result: Mapping[str, object],
        result_market_fingerprint: str,
        benchmark: dict[str, object] | None,
        annual_candidate: ObjectiveCandidate | None,
        sharpe_candidate: ObjectiveCandidate | None,
        split_metadata: object,
        full_period_failures: list[str],
    ) -> tuple[dict[str, object], dict[str, object] | None]:
        """组装落库记录与单股模式额外返回的明细。"""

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
            "split_metadata": dict(split_metadata) if isinstance(split_metadata, Mapping) else None,
        }
        if mode != "single":
            return record, None
        single_result = {
            **record,
            "split_metadata": result.get("split_metadata"),
            "date_range": result.get("date_range"),
            "condition_candidates": result.get("condition_candidates"),
            "risk_trials_per_rule_set": result.get("risk_trials_per_rule_set"),
            "risk_search_runs": result.get("risk_search_runs"),
        }
        return record, single_result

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
            self._ensure_listing_history(ref, config)
            clear_stock_cache = getattr(self._adapter, "clear_thread_stock_cache", None)
            if callable(clear_stock_cache):
                clear_stock_cache()
            individual_service = self._individual_service_for_thread()
            if mode == "full":
                config = replace(config, pool_replay_only=True)
            result = self._run_individual_with_retry(
                individual_service, ref, config, progress, abort_check
            )
            result_market_fingerprint = self._resolve_market_fingerprint(
                ref, result, previous_market_fingerprint
            )
            self._record_stage_durations(ref, result, timings)
            effective_start = self._effective_research_start(config, result)
            # 研究服务会把起点后移到该标的自己的预热段之后（老票也一样，它的
            # 2015 段最多只有 244 根）；全区间回测与基准必须用同一个有效起点，
            # 否则会把预热段又算回来。
            benchmark = _symbol_benchmark(
                self._adapter,
                ref,
                replace(config, start_date=effective_start),
                _mapping(result.get("split_metadata")),
            )
            annual_candidate, sharpe_candidate, split_metadata = self._select_pool_candidates(
                result, config, mode
            )
            full_period_failures = self._attach_full_period_metrics(
                individual_service,
                ref,
                (annual_candidate, sharpe_candidate),
                effective_start,
                config.end_date,
            )
            return self._build_research_record(
                ref=ref,
                job_id=job_id,
                mode=mode,
                config_fingerprint=config_fingerprint,
                result=result,
                result_market_fingerprint=result_market_fingerprint,
                benchmark=benchmark,
                annual_candidate=annual_candidate,
                sharpe_candidate=sharpe_candidate,
                split_metadata=split_metadata,
                full_period_failures=full_period_failures,
            )
