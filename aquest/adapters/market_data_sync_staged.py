"""Staged multi-process sync execution for the market data sync orchestrator."""

from __future__ import annotations

import logging
import multiprocessing
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

from aquest.errors import error_reason
from aquest.market_data.models import MarketDataProvider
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


@dataclass
class _StagedSyncContext:
    """一次分片同步的共享上下文，避免各阶段辅助方法重复传参。"""

    plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]]
    prepared: list[ProviderStagePlan]
    provider: MarketDataProvider
    range_display_end: date | None
    stage_root: Path
    total: int
    context: Any
    rate_state: Any
    rate_lock: Any
    cancel_event: Any
    event_queue: Any
    retain_stage_on_failure: list[bool]
    progress_callback: ProgressCallback | None
    detail_callback: DetailCallback | None
    abort_check: AbortCheck | None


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
        prepared, total, empty_report = self._start_staged_sync(
            plans,
            progress_callback=progress_callback,
            detail_callback=detail_callback,
            abort_check=abort_check,
        )
        if empty_report is not None:
            return empty_report

        cleanup_stale_staging(staging_directory(self._store.database_path))
        ensure_staging_capacity(self._store.database_path)
        stage_root = new_staging_root(self._store.database_path, uuid.uuid4().hex)
        # 分批入库的 worker 池用的是 ``spawn``，管理进程也必须同法启动：Linux 默认是
        # ``fork``，会从这个已经跑着同步线程的进程里 fork 管理进程，Python 3.12 直接
        # 报弃用，而且子进程继承到加锁状态的数据库驱动/线程状态时有死锁风险。
        context = multiprocessing.get_context("spawn")
        manager = context.Manager()
        rate_state, rate_lock = create_rate_state(manager)
        cancel_event = manager.Event()
        event_queue = manager.Queue()
        retain_stage_on_failure = [False]
        ctx = _StagedSyncContext(
            plans=plans,
            prepared=prepared,
            provider=prepared[0].provider,
            range_display_end=next(
                (plan.range_display_end for plan in prepared if plan.range_display_end is not None),
                None,
            ),
            stage_root=stage_root,
            total=total,
            context=context,
            rate_state=rate_state,
            rate_lock=rate_lock,
            cancel_event=cancel_event,
            event_queue=event_queue,
            retain_stage_on_failure=retain_stage_on_failure,
            progress_callback=progress_callback,
            detail_callback=detail_callback,
            abort_check=abort_check,
        )
        return self._run_staged_lifecycle(
            ctx,
            stage_root=stage_root,
            manager=manager,
            retain_stage_on_failure=retain_stage_on_failure,
            detail_callback=detail_callback,
        )

    def _run_staged_lifecycle(
        self,
        ctx: _StagedSyncContext,
        *,
        stage_root: Path,
        manager: Any,
        retain_stage_on_failure: list[bool],
        detail_callback: DetailCallback | None,
    ) -> MarketSyncReport:
        """执行暂存传输并处理取消/失败上报与分片目录清理。"""

        try:
            return self._run_staged_transfer(ctx)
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
                    if retain_stage_on_failure[0]:
                        logger.warning(
                            "行情合并失败，已保留分片目录以便重试: %s",
                            stage_root,
                        )
                    else:
                        cleanup_staging_root(stage_root)
            finally:
                manager.shutdown()

    def _start_staged_sync(
        self,
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        *,
        progress_callback: ProgressCallback | None,
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> tuple[list[ProviderStagePlan], int, MarketSyncReport | None]:
        prepared = self._prepare_stage_plans(plans, abort_check)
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
        if prepared:
            return prepared, total, None
        return (
            prepared,
            total,
            MarketSyncReport(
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
            ),
        )

    def _run_staged_transfer(self, ctx: _StagedSyncContext) -> MarketSyncReport:
        stage_paths: list[Path] = []
        requests, worker_count = self._build_stage_requests(
            ctx.prepared,
            ctx.plans,
            stage_root=ctx.stage_root,
            provider=ctx.provider,
            cancel_event=ctx.cancel_event,
            rate_state=ctx.rate_state,
            rate_lock=ctx.rate_lock,
            event_queue=ctx.event_queue,
            range_display_end=ctx.range_display_end,
            stage_paths=stage_paths,
        )
        downloaded = 0
        worker_results: list[StageWorkerResult] = []
        download_started = time.monotonic()
        if worker_count:
            self._report_stage_fetching(
                ctx.detail_callback,
                worker_count=worker_count,
                total=ctx.total,
            )
            worker_results, downloaded = self._execute_stage_workers(
                requests,
                context=ctx.context,
                cancel_event=ctx.cancel_event,
                event_queue=ctx.event_queue,
                total=ctx.total,
                downloaded=downloaded,
                progress_callback=ctx.progress_callback,
                detail_callback=ctx.detail_callback,
                abort_check=ctx.abort_check,
            )
        if ctx.abort_check is not None and ctx.abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        download_seconds = max(0.0, time.monotonic() - download_started)
        worker_summary = _combine_stage_worker_results(worker_results)
        merged_rows, merge_seconds = self._merge_staged_outputs(
            ctx,
            stage_paths=stage_paths,
            worker_summary=worker_summary,
            worker_count=worker_count,
            downloaded=downloaded,
        )
        return self._finalize_staged_sync(
            ctx,
            stage_paths=stage_paths,
            worker_summary=worker_summary,
            worker_count=worker_count,
            downloaded=downloaded,
            merged_rows=merged_rows,
            download_seconds=download_seconds,
            merge_seconds=merge_seconds,
        )

    def _merge_staged_outputs(
        self,
        ctx: _StagedSyncContext,
        *,
        stage_paths: list[Path],
        worker_summary: StageWorkerResult,
        worker_count: int,
        downloaded: int,
    ) -> tuple[int, float]:
        merge_started = time.monotonic()
        _report_stage_detail(
            ctx.detail_callback,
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
        if ctx.abort_check is not None and ctx.abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        # 所有分片一次合并：逐片会把 1,100 万行的日线表按分片数重复扫好几遍。
        # 合并是唯一“可以把分片变成库内数据”的步骤。它失败时必须保留分片：
        # 一轮全市场同步要下载几十个目录页、五千多只票，重下一遍是几小时；
        # 分片留在磁盘上，24 小时内还能重新合并（cleanup_stale_staging 兜底）。
        ctx.retain_stage_on_failure[0] = True
        replace_history = any(config.replace_history for _, config, _ in ctx.plans)

        def report_merge_progress(done: int, total: int) -> None:
            if ctx.abort_check is not None and ctx.abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            if ctx.progress_callback is not None:
                ctx.progress_callback(done, total)

        merge_report = self._store.merge_online_stages(
            sorted(stage_paths),
            progress=report_merge_progress if replace_history else ctx.progress_callback,
            **({"replace_history": True} if replace_history else {}),
        )
        ctx.retain_stage_on_failure[0] = False
        merged_rows = merge_report.merged_rows
        if ctx.progress_callback is not None:
            ctx.progress_callback(worker_count or 1, worker_count or 1)
        _report_stage_detail(
            ctx.detail_callback,
            {
                "phase": "merging",
                "current_status": "running",
                "execution_mode": "process_pool_staging",
                "worker_count": worker_count,
                "downloaded_targets": downloaded,
                "staged_rows": worker_summary.staged_rows,
                "merged_workers": worker_count,
                "total_workers": worker_count,
                "merged_rows": merged_rows,
            },
        )
        return merged_rows, max(0.0, time.monotonic() - merge_started)

    def _finalize_staged_sync(
        self,
        ctx: _StagedSyncContext,
        *,
        stage_paths: list[Path],
        worker_summary: StageWorkerResult,
        worker_count: int,
        downloaded: int,
        merged_rows: int,
        download_seconds: float,
        merge_seconds: float,
    ) -> MarketSyncReport:
        cleanup_seconds = self._cleanup_stage_output(ctx.stage_root, ctx.detail_callback)
        rate = rate_state_snapshot(ctx.rate_state)
        finished_at = datetime.now(tz=ctx.prepared[0].as_of.tzinfo)
        self._record_staged_completion(
            ctx.plans,
            ctx.prepared,
            worker_summary,
            provider=ctx.provider,
            finished_at=finished_at,
        )
        _report_stage_detail(
            ctx.detail_callback,
            {
                "phase": "completed",
                "current_status": "completed",
                "execution_mode": "process_pool_staging",
                "worker_count": worker_count,
                "downloaded_targets": downloaded,
                "staged_rows": worker_summary.staged_rows,
                "merged_workers": worker_count,
                "total_workers": worker_count,
                "merged_rows": merged_rows,
                **rate,
            },
        )
        return self._build_staged_report(
            ctx.prepared,
            worker_summary,
            total=ctx.total,
            provider=ctx.provider,
            worker_count=worker_count,
            stage_paths=stage_paths,
            downloaded=downloaded,
            merged_rows=merged_rows,
            merged_workers=worker_count,
            download_seconds=download_seconds,
            merge_seconds=merge_seconds,
            cleanup_seconds=cleanup_seconds,
            rate=rate,
        )

    def _prepare_stage_plans(
        self,
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        abort_check: AbortCheck | None,
    ) -> list[ProviderStagePlan]:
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
        return prepared

    def _build_stage_requests(
        self,
        prepared: list[ProviderStagePlan],
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        *,
        stage_root: Path,
        provider: MarketDataProvider,
        cancel_event: object,
        rate_state: object,
        rate_lock: object,
        event_queue: object,
        range_display_end: date | None,
        stage_paths: list[Path],
    ) -> tuple[list[StageWorkerRequest], int]:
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
        return requests, worker_count

    @staticmethod
    def _report_stage_fetching(
        detail_callback: DetailCallback | None,
        *,
        worker_count: int,
        total: int,
    ) -> None:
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

    def _execute_stage_workers(
        self,
        requests: list[StageWorkerRequest],
        *,
        context: multiprocessing.context.BaseContext,
        cancel_event: Any,
        event_queue: object,
        total: int,
        downloaded: int,
        progress_callback: ProgressCallback | None,
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> tuple[list[StageWorkerResult], int]:
        worker_results: list[StageWorkerResult] = []
        executor = ProcessPoolExecutor(
            max_workers=len(requests),
            mp_context=context,
        )
        futures = {
            executor.submit(run_stage_worker, request): request.worker_id for request in requests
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
        return worker_results, downloaded

    @staticmethod
    def _cleanup_stage_output(
        stage_root: Path,
        detail_callback: DetailCallback | None,
    ) -> float:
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
        return max(0.0, time.monotonic() - cleanup_started)

    def _record_staged_completion(
        self,
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        prepared: list[ProviderStagePlan],
        worker_summary: StageWorkerResult,
        *,
        provider: str,
        finished_at: datetime,
    ) -> None:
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

    @staticmethod
    def _build_staged_report(
        prepared: list[ProviderStagePlan],
        worker_summary: StageWorkerResult,
        *,
        total: int,
        provider: str,
        worker_count: int,
        stage_paths: list[Path],
        downloaded: int,
        merged_rows: int,
        merged_workers: int,
        download_seconds: float,
        merge_seconds: float,
        cleanup_seconds: float,
        rate: dict[str, object],
    ) -> MarketSyncReport:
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
