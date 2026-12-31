"""Small in-process job runner for long-running local scans."""

from __future__ import annotations

import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from inspect import Parameter, signature
from threading import Lock
from typing import Literal, Protocol, cast

from aquest.concurrency import MAX_WORKERS

from .engine import ProgressCallback, ScanOutcome, ScreenEngine
from .models import ScanConfig, ScanReport

logger = logging.getLogger(__name__)
FORMULA_SCREEN_DESCRIPTION = "公式选股"
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
ProgressReporter = Callable[[int, int], None]
ProgressDetailReporter = Callable[[Mapping[str, object]], None]
GenericTask = Callable[[ProgressReporter], dict[str, object]]


class _TaskProgress:
    """Callable progress adapter that also carries live task metadata."""

    def __init__(
        self,
        progress_callback: ProgressReporter,
        detail_callback: ProgressDetailReporter,
    ) -> None:
        self._progress_callback = progress_callback
        self._detail_callback = detail_callback

    def __call__(self, current: int, total: int) -> None:
        self._progress_callback(current, total)

    def report_detail(self, details: Mapping[str, object]) -> None:
        self._detail_callback(details)


def report_progress_detail(
    progress: ProgressReporter,
    details: Mapping[str, object],
) -> None:
    """Forward optional live details while keeping old callback compatibility."""

    reporter = cast(ProgressDetailReporter | None, getattr(progress, "report_detail", None))
    if reporter is not None:
        reporter(details)


def phased_progress_callback(
    progress: ProgressReporter | None,
    *,
    phase: str,
    done_key: str,
    total_key: str,
) -> ProgressReporter | None:
    """给某个阶段的进度打上阶段名和计数，界面才不会停在上一段文案上。

    同步之后的指标预计算就是这种情况：它只报百分比，而合并/清理的文案会一直挂着，
    十几分钟看起来都像是在合并。
    """

    if progress is None:
        return None
    report_progress_detail(progress, {"phase": phase, "current_status": "running", done_key: 0})

    def report(current: int, total: int) -> None:
        report_progress_detail(
            progress,
            {
                "phase": phase,
                "current_status": "running",
                done_key: current,
                total_key: total,
            },
        )
        progress(current, total)

    return report


class TaskUserError(Exception):
    """A safe, user-facing error raised by a background task."""


class TaskCancelledError(TaskUserError):
    """A user-requested cancellation that should not be reported as a failure."""


class ActiveJobConflictError(RuntimeError):
    """Raised when an exclusive task group already has active work."""


class ScanEngineLike(Protocol):
    def scan(
        self,
        config: ScanConfig,
        progress_callback: ProgressCallback | None = None,
        *,
        abort_check: Callable[[], bool] | None = None,
    ) -> ScanReport: ...


@dataclass
class JobState:
    job_id: str
    status: JobStatus = "queued"
    progress: float = 0.0
    total_candidates: int = 0
    total_scanned: int = 0
    total_signals: int = 0
    errors: int = 0
    skipped: int = 0
    error: str | None = None
    report: ScanReport | None = None
    result_payload: dict[str, object] | None = None
    description: str = ""
    worker_count: int | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    phase: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)
    cancel_requested: bool = False
    exclusive_group: str | None = None

    def snapshot(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "progress": self.progress,
            "total_candidates": self.total_candidates,
            "total_scanned": self.total_scanned,
            "total_signals": self.total_signals,
            "errors": self.errors,
            "skipped": self.skipped,
            "error": self.error,
            "result": self.result_payload,
            "description": self.description,
            "worker_count": self.worker_count,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "phase": self.phase,
            "metadata": dict(self.metadata),
            "cancel_requested": self.cancel_requested,
        }


class ScreenJobRunner:
    def __init__(
        self,
        engine: ScanEngineLike | None = None,
        max_workers: int = MAX_WORKERS,
        max_results: int = 100,
        save_scan: Callable[[str, ScanReport], None] | None = None,
    ) -> None:
        if isinstance(max_workers, bool) or not 1 <= max_workers <= MAX_WORKERS:
            raise ValueError(f"后台任务并发数必须在 1 到 {MAX_WORKERS} 之间")
        if max_results < 1:
            raise ValueError("任务结果上限必须大于 0")
        self._engine = engine or ScreenEngine()
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="screen-job"
        )
        self._jobs: OrderedDict[str, JobState] = OrderedDict()
        self._lock = Lock()
        self._max_results = max_results
        self._save_scan = save_scan
        self._shutdown = False

    def submit(self, config: ScanConfig, *, exclusive_group: str | None = None) -> str:
        job_id = uuid.uuid4().hex
        with self._lock:
            if self._shutdown:
                raise RuntimeError("任务执行器已关闭")
            self._ensure_group_free_locked(exclusive_group)
            self._jobs[job_id] = JobState(
                job_id=job_id,
                worker_count=config.workers,
                description=FORMULA_SCREEN_DESCRIPTION,
                exclusive_group=exclusive_group,
            )
            self._executor.submit(self._run, job_id, config)
            self._evict_if_needed_locked()
        return job_id

    def _ensure_group_free_locked(self, exclusive_group: str | None) -> None:
        """互斥组里已经有任务在排队或运行就拒绝；消息里带上它，用户才知道在等谁。"""

        if exclusive_group is None:
            return
        blocking = next(
            (
                state
                for state in self._jobs.values()
                if state.status in {"queued", "running"}
                and state.exclusive_group == exclusive_group
            ),
            None,
        )
        if blocking is not None:
            raise ActiveJobConflictError(
                f"已有任务正在运行（{blocking.description or '未命名任务'}），请等它结束再发起"
            )

    def get(self, job_id: str) -> JobState | None:
        with self._lock:
            return self._jobs.get(job_id)

    def update_callable_state(
        self,
        job_id: str,
        *,
        phase: str | None = None,
        metadata: dict[str, object] | None = None,
        progress: float | None = None,
        errors: int | None = None,
        skipped: int | None = None,
        total_candidates: int | None = None,
        total_scanned: int | None = None,
    ) -> None:
        """Update optional phase details for a generic long-running task."""

        with self._lock:
            state = self._jobs.get(job_id)
            if state is None:
                return
            if phase is not None:
                state.phase = phase
            if progress is not None:
                state.progress = min(1.0, max(0.0, float(progress)))
            if errors is not None:
                state.errors = max(0, errors)
            if skipped is not None:
                state.skipped = max(0, skipped)
            if total_candidates is not None:
                state.total_candidates = max(0, total_candidates)
            if total_scanned is not None:
                state.total_scanned = max(0, total_scanned)
            if metadata:
                state.metadata = {**state.metadata, **metadata}

    def request_cancel(self, job_id: str) -> bool:
        """Mark a queued/running generic job for cooperative cancellation."""

        with self._lock:
            state = self._jobs.get(job_id)
            if (
                state is None
                or state.status not in {"queued", "running"}
                or state.phase == "saving"
            ):
                return False
            state.cancel_requested = True
            state.phase = "cancelling"
            return True

    def begin_result_save(self, job_id: str) -> bool:
        """Reserve the final result write before accepting any further cancellation."""
        with self._lock:
            state = self._jobs.get(job_id)
            if state is None or state.status != "running" or state.cancel_requested:
                return False
            state.phase = "saving"
            return True

    def is_cancel_requested(self, job_id: str) -> bool:
        with self._lock:
            state = self._jobs.get(job_id)
            return bool(state and state.cancel_requested)

    def has_active_jobs(self, descriptions: Iterable[str] | None = None) -> bool:
        """Return whether a queued/running job matches the optional descriptions."""

        allowed = frozenset(descriptions) if descriptions is not None else None
        with self._lock:
            return any(
                state.status in {"queued", "running"}
                and (allowed is None or state.description in allowed)
                for state in self._jobs.values()
            )

    def active_snapshots(
        self,
        descriptions: Iterable[str] | None = None,
    ) -> list[dict[str, object]]:
        """Return immutable snapshots for queued/running jobs in stable order."""

        allowed = frozenset(descriptions) if descriptions is not None else None
        with self._lock:
            return [
                state.snapshot()
                for state in self._jobs.values()
                if state.status in {"queued", "running"}
                and (allowed is None or state.description in allowed)
            ]

    def submit_callable(
        self,
        func: GenericTask,
        *,
        description: str = "",
        worker_count: int | None = MAX_WORKERS,
        job_id: str | None = None,
        exclusive_group: str | None = None,
    ) -> str:
        """Run a non-screening task on the same lifecycle/executor infrastructure."""

        resolved_job_id = job_id.strip() if job_id is not None else uuid.uuid4().hex
        if not resolved_job_id:
            raise ValueError("任务 ID 不能为空")
        with self._lock:
            if self._shutdown:
                raise RuntimeError("任务执行器已关闭")
            self._ensure_group_free_locked(exclusive_group)
            self._jobs[resolved_job_id] = JobState(
                job_id=resolved_job_id,
                description=description,
                worker_count=worker_count,
                exclusive_group=exclusive_group,
            )
            self._executor.submit(self._run_callable, resolved_job_id, func)
            self._evict_if_needed_locked()
        return resolved_job_id

    def _run_callable(self, job_id: str, func: GenericTask) -> None:
        state = self.get(job_id)
        if state is None:
            return
        with self._lock:
            if state.cancel_requested:
                state.status = "cancelled"
                state.phase = "cancelled"
                state.finished_at = time.time()
                self._evict_if_needed_locked()
                return
            state.status = "running"
            state.phase = "running"

        def on_progress(current: int, total: int) -> None:
            with self._lock:
                state.progress = current / total if total else 1.0
                state.total_candidates = total
                state.total_scanned = current

        def on_detail(details: Mapping[str, object]) -> None:
            phase = details.get("phase")
            self.update_callable_state(
                job_id,
                phase=phase if isinstance(phase, str) else None,
                metadata=dict(details),
            )

        try:
            result = func(_TaskProgress(on_progress, on_detail))
        except TaskCancelledError as exc:
            with self._lock:
                state.status = "cancelled"
                state.phase = "cancelled"
                state.error = str(exc)
                state.finished_at = time.time()
                self._evict_if_needed_locked()
            return
        except TaskUserError as exc:
            with self._lock:
                state.status = "cancelled" if state.cancel_requested else "failed"
                state.phase = state.status
                state.error = None if state.cancel_requested else str(exc)
                state.finished_at = time.time()
                self._evict_if_needed_locked()
            return
        except Exception:  # noqa: BLE001 - task errors are returned safely by API
            logger.exception("后台任务 %s 执行失败", job_id)
            with self._lock:
                state.status = "cancelled" if state.cancel_requested else "failed"
                state.phase = state.status
                state.error = (
                    None if state.cancel_requested else "后台任务失败，请检查配置和服务状态后重试"
                )
                state.finished_at = time.time()
                self._evict_if_needed_locked()
            return
        with self._lock:
            if state.cancel_requested:
                state.status = "cancelled"
                state.phase = "cancelled"
            else:
                state.status = "completed"
                state.phase = "completed"
                state.progress = 1.0
                state.result_payload = result
            state.finished_at = time.time()
            self._evict_if_needed_locked()

    def _run(self, job_id: str, config: ScanConfig) -> None:
        state = self.get(job_id)
        if state is None:
            return
        with self._lock:
            if state.cancel_requested:
                state.status = "cancelled"
                state.phase = "cancelled"
                state.finished_at = time.time()
                self._evict_if_needed_locked()
                return
            state.status = "running"

        def on_progress(current: int, total: int, outcome: ScanOutcome) -> None:
            with self._lock:
                state.progress = current / total if total else 1.0
                state.total_candidates = total
                state.total_scanned = current
                state.total_signals += outcome.result.match_count if outcome.result else 0
                state.errors += 1 if outcome.error_reason else 0
                state.skipped += 1 if outcome.skipped_reason else 0

        def on_phase(phase: str, total: int) -> None:
            with self._lock:
                if not state.cancel_requested:
                    state.phase = phase
                    state.total_candidates = total

        try:
            scan = self._engine.scan
            scan_parameters = signature(scan).parameters.values()
            if isinstance(self._engine, ScreenEngine):
                report = self._engine.scan(
                    config,
                    progress_callback=on_progress,
                    abort_check=lambda: self.is_cancel_requested(job_id),
                    phase_callback=on_phase,
                )
            elif any(
                parameter.name == "abort_check" or parameter.kind is Parameter.VAR_KEYWORD
                for parameter in scan_parameters
            ):
                report = scan(
                    config,
                    progress_callback=on_progress,
                    abort_check=lambda: self.is_cancel_requested(job_id),
                )
            else:
                # Keep embedded engines implementing the historical protocol
                # usable; only the built-in engine can stop between stocks.
                report = scan(config, progress_callback=on_progress)
            report = replace(report, settings=config.result_settings())
            with self._lock:
                save_result = self._save_scan is not None and not state.cancel_requested
                if save_result:
                    state.phase = "saving"
            if save_result and self._save_scan is not None:
                self._save_scan(job_id, report)
        except Exception:  # noqa: BLE001 - API receives a safe task-level error
            logger.exception("公式选股任务 %s 执行失败", job_id)
            with self._lock:
                state.status = "cancelled" if state.cancel_requested else "failed"
                state.phase = state.status
                state.error = (
                    None
                    if state.cancel_requested
                    else "扫描任务失败，请检查数据目录和选股配置后重试"
                )
                state.finished_at = time.time()
                self._evict_if_needed_locked()
            return
        with self._lock:
            if state.cancel_requested:
                state.status = "cancelled"
                state.phase = "cancelled"
            else:
                state.status = "completed"
                state.phase = "completed"
                state.progress = 1.0
                state.total_candidates = report.total_candidates
                state.total_scanned = report.total_scanned
                state.total_signals = report.total_signals
                state.errors = report.errors
                state.skipped = report.skipped
                state.report = report
            state.finished_at = time.time()
            self._evict_if_needed_locked()

    def _evict_if_needed_locked(self) -> None:
        """Evict old finished jobs without removing work still in flight."""

        while len(self._jobs) > self._max_results:
            evict_id: str | None = None
            for job_id, state in self._jobs.items():
                # 取消的任务永远停在 "cancelled"，不进可淘汰集合的话 _jobs 会单调
                # 增长（每条还挂着 report / payload），反复「提交→取消」就是泄漏。
                if state.status in {"completed", "failed", "cancelled"}:
                    evict_id = job_id
                    break
            if evict_id is None:
                return
            self._jobs.pop(evict_id, None)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self._executor.shutdown(wait=wait, cancel_futures=True)
