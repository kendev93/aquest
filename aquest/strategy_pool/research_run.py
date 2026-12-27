"""Full-universe research execution, reuse decisions, and candidate replacement."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from typing import Literal, cast

from aquest.coercion import as_finite_float as _finite_metric
from aquest.coercion import as_mapping as _mapping
from aquest.concurrency import visible_cpu_count
from aquest.errors import error_reason
from aquest.individual_research.metrics import MIN_VALIDATION_TRADES
from aquest.individual_research.models import IndividualResearchConfig
from aquest.individual_research.service import (
    IndividualStockResearchService,
    InsufficientResearchHistoryError,
)
from aquest.market_data.models import StockRef
from aquest.market_data.store_base import MarketDataStoreError
from aquest.screening.jobs import TaskCancelledError

from .candidate_rules import (
    _BENCHMARK_VERSION_LIKE,
    _CANDIDATE_FULL_PERIOD_DOWNGRADE_MARGIN,
    _MIN_COMPOSITE_REPLACEMENT_GAIN,
    INSUFFICIENT_RECHECK_DAYS,
    MIN_LISTING_HISTORY_DAYS,
    MIN_RESEARCH_BARS,
    RESEARCH_WARMUP_BARS,
    _candidate_trade_count,
    _entry_research_start,
    _individual_config,
    _mark_full_period_error,
    _market_fingerprint,
    _research_calendar_date,
    _sort_pending_oldest_first,
    _symbol_benchmark,
    bottom_recheck_days,
    bottom_recheck_percent,
    no_strategy_recheck_days,
)
from .phase_timing import PhaseTimings
from .progress import (
    PoolEntryWriter,
    PoolProgressCallback,
    _PoolProgressCoordinator,
    _report,
    _TickerProgress,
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
from .replacement import (
    _CANDIDATE_VALIDATION_DOWNGRADE_MARGIN,
    _bottom_ranked_symbols,
    _candidate_replay_windows,
    _keep_better_automatic_candidates,
    _replacement_composite_score,
    _replacement_reference,
    _research_change,
    _same_candidate,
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
)
from .selection import summarize_objective_winners
from .service_base import _StrategyPoolServiceBase

logger = logging.getLogger(__name__)

#: backend 落库与跟踪快照都要独占整个行情库，研究进程这时连只读句柄都拿不到。等到预算
#: 用尽（worker 侧默认 25 秒）就抛错——以前这会把这只标的几十到几百秒的已完成研究直接
#: 扔掉：2026-10-19 一轮里 16 只全是这么失败的。所以先退避重跑，重跑用尽才记失败。
_TRANSIENT_DB_RETRIES = 2
_TRANSIENT_DB_RETRY_SECONDS = (30.0, 90.0)


@dataclass(frozen=True)
class _ResearchQueuePlan:
    pending: list[StockRef]
    reusable: list[StockRef]
    deferred: list[tuple[StockRef, date]]
    pending_reasons: dict[
        tuple[str, str], Literal["research_required", "missing_metrics", "recheck_due"]
    ]
    bottom_symbols: set[tuple[str, str]]


class _ResearchRunMixin(_StrategyPoolServiceBase):
    """Methods for queueing, running, rechecking, and reviewing pool research."""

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
