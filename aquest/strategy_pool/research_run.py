"""Full-universe research execution, reuse decisions, and candidate replacement."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Literal, cast

from aquest.coercion import as_mapping as _mapping
from aquest.concurrency import visible_cpu_count
from aquest.errors import error_reason
from aquest.individual_research.models import IndividualResearchConfig
from aquest.individual_research.service import InsufficientResearchHistoryError
from aquest.market_data.models import StockRef
from aquest.market_data.store_base import MarketDataStoreError
from aquest.screening.jobs import TaskCancelledError

from .candidate_rules import (
    MIN_LISTING_HISTORY_DAYS,
    MIN_RESEARCH_BARS,
    RESEARCH_WARMUP_BARS,
    _entry_research_start,
    _individual_config,
    _mark_full_period_error,
    _market_fingerprint,
    _symbol_benchmark,
)
from .phase_timing import PhaseTimings
from .progress import (
    PoolEntryWriter,
    PoolProgressCallback,
    _PoolProgressCoordinator,
    _report,
    _TickerProgress,
)
from .replacement import (
    _keep_better_automatic_candidates,
    _replacement_reference,
    _research_change,
    _same_candidate,
)
from .research_queue import _ResearchBase as _ResearchBase
from .research_queue import _ResearchQueueMixin
from .research_queue import _ResearchQueuePlan as _ResearchQueuePlan
from .research_replacement import _ResearchReplacementMixin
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

logger = logging.getLogger(__name__)

#: backend 落库与跟踪快照都要独占整个行情库，研究进程这时连只读句柄都拿不到。等到预算
#: 用尽（worker 侧默认 25 秒）就抛错——以前这会把这只标的几十到几百秒的已完成研究直接
#: 扔掉：2026-10-19 一轮里 16 只全是这么失败的。所以先退避重跑，重跑用尽才记失败。
_TRANSIENT_DB_RETRIES = 2
_TRANSIENT_DB_RETRY_SECONDS = (30.0, 90.0)


class _ResearchRunMixin(_ResearchQueueMixin, _ResearchReplacementMixin):
    """Methods for queueing, running, rechecking, and reviewing pool research."""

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
