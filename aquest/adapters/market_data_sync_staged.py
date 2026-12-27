"""Staged multi-process sync execution for the market data sync orchestrator."""

from __future__ import annotations

import logging
import multiprocessing
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from datetime import date, datetime
from pathlib import Path
from typing import cast

from aquest.errors import error_reason
from aquest.market_data.staging import (
    STAGE_WORKERS,
    ProviderStagePlan,
    StageTarget,
    StageWorkerRequest,
    StageWorkerResult,
    cleanup_staging_root,
    cleanup_stale_staging,
    create_rate_state,
    ensure_staging_capacity,
    new_staging_root,
    rate_state_snapshot,
    run_stage_worker,
    staging_directory,
)
from aquest.market_data.store import MarketDataStore
from aquest.market_data.sync_call import supports_abort_check
from aquest.market_data.sync_session import record_synced_session, sync_scope_fingerprint

from .market_data_sync_support import (
    ProviderSyncService,
    _as_int,
    _combine_stage_worker_results,
    _drain_stage_events,
    _report_stage_detail,
    cast_provider,
)
from .market_sync import (
    AbortCheck,
    DetailCallback,
    MarketDataCancelledError,
    MarketSyncConfig,
    MarketSyncReport,
    ProgressCallback,
)

logger = logging.getLogger(__name__)


class _MarketDataSyncStagedMixin:
    """Staged process-pool sync path with per-provider stage plans."""

    _store: MarketDataStore

    def _sync_staged(
        self,
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        *,
        progress_callback: ProgressCallback | None,
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> MarketSyncReport:
        prepared: list[ProviderStagePlan] = []
        for _provider, provider_config, service in plans:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            prepare = getattr(service, "prepare_stage_plan")
            plan = (
                prepare(provider_config, abort_check=abort_check)
                if supports_abort_check(prepare, accept_var_keyword=True)
                else prepare(provider_config)
            )
            prepared.append(cast(ProviderStagePlan, plan))
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        total = sum(len(plan.targets) for plan in prepared)
        if progress_callback is not None:
            progress_callback(0, total)
        _report_stage_detail(
            detail_callback,
            {
                "phase": "planning",
                "current_status": "completed",
                "execution_mode": "process_pool_staging",
                "worker_count": STAGE_WORKERS,
                "total_candidates": total,
            },
        )
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        if not prepared:
            return MarketSyncReport(
                total_candidates=0,
                processed=0,
                updated_files=0,
                unchanged_files=0,
                written_bars=0,
                errors=0,
                failure_reasons={},
                provider="mixed",
                execution_mode="process_pool_staging",
                worker_count=0,
            )

        provider = prepared[0].provider
        range_display_end = next(
            (plan.range_display_end for plan in prepared if plan.range_display_end is not None),
            None,
        )
        run_id = uuid.uuid4().hex
        cleanup_stale_staging(staging_directory(self._store.database_path))
        ensure_staging_capacity(self._store.database_path)
        stage_root = new_staging_root(self._store.database_path, run_id)
        # 合并是唯一“可以把分片变成库内数据”的步骤。它失败时必须保留分片：
        # 一轮全市场同步要下载几十个目录页、五千多只票，重下一遍是几小时；
        # 分片留在磁盘上，24 小时内还能重新合并（cleanup_stale_staging 兜底）。
        retain_stage_on_failure = False
        stage_paths: list[Path] = []
        # 分批入库的 worker 池用的是 ``spawn``，管理进程也必须同法启动：Linux 默认是
        # ``fork``，会从这个已经跑着同步线程的进程里 fork 管理进程，Python 3.12 直接
        # 报弃用，而且子进程继承到加锁状态的数据库驱动/线程状态时有死锁风险。
        context = multiprocessing.get_context("spawn")
        manager = context.Manager()
        rate_state, rate_lock = create_rate_state(manager)
        cancel_event = manager.Event()
        event_queue = manager.Queue()
        worker_results: list[StageWorkerResult] = []
        download_started = time.monotonic()
        download_seconds = 0.0
        downloaded = 0
        try:
            all_targets = tuple(target for plan in prepared for target in plan.targets)
            worker_count = min(STAGE_WORKERS, len(all_targets)) if all_targets else 0
            buckets: list[list[StageTarget]] = [[] for _ in range(worker_count)]
            for index, target in enumerate(all_targets):
                buckets[index % worker_count].append(target)
            requests: list[StageWorkerRequest] = []
            for worker_id, targets in enumerate(buckets):
                path = stage_root / f"worker-{worker_id}.csv"
                stage_paths.append(path)
                requests.append(
                    StageWorkerRequest(
                        worker_id=worker_id,
                        stage_path=str(path),
                        provider=provider,
                        targets=tuple(targets),
                        config=plans[0][1],
                        as_of=prepared[0].as_of,
                        cancel_event=cancel_event,
                        rate_state=rate_state,
                        rate_lock=rate_lock,
                        event_queue=event_queue,
                        range_display_end=range_display_end,
                    )
                )
            if worker_count:
                _report_stage_detail(
                    detail_callback,
                    {
                        "phase": "fetching",
                        "current_status": "running",
                        "execution_mode": "process_pool_staging",
                        "worker_count": worker_count,
                        "total_candidates": total,
                        "downloaded_targets": 0,
                    },
                )
                executor = ProcessPoolExecutor(
                    max_workers=worker_count,
                    mp_context=context,
                )
                futures = {
                    executor.submit(run_stage_worker, request): request.worker_id
                    for request in requests
                }
                pending = set(futures)
                try:
                    while pending:
                        if abort_check is not None and abort_check():
                            cancel_event.set()
                            for future in pending:
                                future.cancel()
                            raise MarketDataCancelledError("行情同步已取消")
                        done, pending = wait(
                            pending,
                            timeout=0.2,
                            return_when=FIRST_COMPLETED,
                        )
                        downloaded = _drain_stage_events(
                            event_queue,
                            downloaded=downloaded,
                            total=total,
                            progress_callback=progress_callback,
                            detail_callback=detail_callback,
                        )
                        for future in done:
                            try:
                                worker_results.append(future.result())
                            except BrokenProcessPool as exc:
                                raise RuntimeError(
                                    "行情同步的 8 个进程异常退出，请检查 Docker 资源和上游连接"
                                ) from exc
                    downloaded = _drain_stage_events(
                        event_queue,
                        downloaded=downloaded,
                        total=total,
                        progress_callback=progress_callback,
                        detail_callback=detail_callback,
                    )
                finally:
                    executor.shutdown(wait=True, cancel_futures=True)
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            download_seconds = max(0.0, time.monotonic() - download_started)
            worker_summary = _combine_stage_worker_results(worker_results)
            merged_rows = 0
            merged_workers = 0
            merge_started = time.monotonic()
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "merging",
                    "current_status": "running",
                    "execution_mode": "process_pool_staging",
                    "worker_count": worker_count,
                    "downloaded_targets": downloaded,
                    "staged_rows": worker_summary.staged_rows,
                    "merged_workers": 0,
                    "total_workers": worker_count,
                },
            )
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            # 所有分片一次合并：逐片会把 1,100 万行的日线表按分片数重复扫好几遍。
            retain_stage_on_failure = True
            merge_report = self._store.merge_online_stages(
                sorted(stage_paths),
                progress=progress_callback,
            )
            retain_stage_on_failure = False
            merged_rows = merge_report.merged_rows
            merged_workers = worker_count
            if progress_callback is not None:
                progress_callback(worker_count or 1, worker_count or 1)
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "merging",
                    "current_status": "running",
                    "execution_mode": "process_pool_staging",
                    "worker_count": worker_count,
                    "downloaded_targets": downloaded,
                    "staged_rows": worker_summary.staged_rows,
                    "merged_workers": merged_workers,
                    "total_workers": worker_count,
                    "merged_rows": merged_rows,
                },
            )
            merge_seconds = max(0.0, time.monotonic() - merge_started)
            cleanup_started = time.monotonic()
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "cleanup",
                    "current_status": "running",
                    "execution_mode": "process_pool_staging",
                },
            )
            cleanup_staging_root(stage_root)
            cleanup_seconds = max(0.0, time.monotonic() - cleanup_started)
            rate = rate_state_snapshot(rate_state)
            finished_at = datetime.now(tz=prepared[0].as_of.tzinfo)
            self._store.set_meta("last_online_sync_at", finished_at.isoformat())
            self._store.set_meta("last_online_provider", provider)
            # 盖「这个范围已经下到了这个交易日」的记号，下一次点同步就能直接挡回来说不用下载。
            # 只有计划真的按交易日裁剪过（``covered_session`` 有值）才盖：判不出今天是不是
            # 交易日时，这一轮下完也不代表"下完了"，宁可让用户多点一次。
            for (stage_provider, stage_config, _stage_service), plan in zip(
                plans, prepared, strict=True
            ):
                if plan.covered_session is None:
                    continue
                record_synced_session(
                    self._store,
                    session=date.fromisoformat(plan.covered_session),
                    scope=sync_scope_fingerprint(
                        universe=stage_config.universe,
                        provider=stage_provider,
                        instrument_types=stage_config.instrument_types,
                        boards=stage_config.boards,
                    ),
                    # 存的是库里当时的标的数，专门用来发现「记号之后又多了标的」：
                    # 刚入库的新票没有那天的数据，闸门不能替它们做主。
                    instruments=self._store.status().instrument_count,
                    failed=worker_summary.errors,
                    provider=cast_provider(stage_provider),
                    finished_at=finished_at,
                )
            if prepared[0].provider_version is not None:
                self._store.set_meta(
                    "last_online_provider_version",
                    prepared[0].provider_version,
                )
            if prepared[0].instrument_list_fingerprint is not None:
                self._store.set_meta(
                    "instrument_list_fingerprint",
                    prepared[0].instrument_list_fingerprint,
                )
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "completed",
                    "current_status": "completed",
                    "execution_mode": "process_pool_staging",
                    "worker_count": worker_count,
                    "downloaded_targets": downloaded,
                    "staged_rows": worker_summary.staged_rows,
                    "merged_workers": merged_workers,
                    "total_workers": worker_count,
                    "merged_rows": merged_rows,
                    **rate,
                },
            )
            return MarketSyncReport(
                total_candidates=total,
                processed=worker_summary.processed,
                updated_files=worker_summary.updated_files,
                unchanged_files=worker_summary.unchanged_files,
                written_bars=merged_rows,
                errors=worker_summary.errors,
                failure_reasons=worker_summary.failure_reasons,
                listed_instruments=sum(plan.listed_instruments for plan in prepared),
                filtered_instruments=sum(plan.filtered_instruments for plan in prepared),
                new_instruments=sum(plan.new_instruments for plan in prepared),
                existing_instruments=sum(plan.existing_instruments for plan in prepared),
                target_source="+".join(plan.target_source for plan in prepared),
                provider=cast_provider(provider),
                provider_version=prepared[0].provider_version,
                instrument_list_fingerprint=prepared[0].instrument_list_fingerprint,
                history_sources=worker_summary.history_sources,
                execution_mode="process_pool_staging",
                worker_count=worker_count,
                staged_rows=worker_summary.staged_rows,
                merged_rows=merged_rows,
                stage_files=tuple(path.name for path in stage_paths),
                download_seconds=download_seconds,
                merge_seconds=merge_seconds,
                cleanup_seconds=cleanup_seconds,
                rate_limit_events=_as_int(rate.get("rate_limit_events")),
                rate_limit_backoffs=_as_int(rate.get("backoffs")),
                covered_session=next(
                    (plan.covered_session for plan in prepared if plan.covered_session),
                    None,
                ),
                skipped_current=sum(plan.skipped_current for plan in prepared),
            )
        except MarketDataCancelledError:
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "cancelled",
                    "current_status": "cancelled",
                    "execution_mode": "process_pool_staging",
                },
            )
            raise
        except Exception as exc:
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "failed",
                    "current_status": "error",
                    "execution_mode": "process_pool_staging",
                    "error": error_reason(exc),
                },
            )
            raise
        finally:
            try:
                if stage_root.exists():
                    if retain_stage_on_failure:
                        logger.warning(
                            "行情合并失败，已保留分片目录以便重试: %s",
                            stage_root,
                        )
                    else:
                        cleanup_staging_root(stage_root)
            finally:
                manager.shutdown()
