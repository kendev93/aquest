"""Progress reporting helpers for full-universe strategy pool research."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from threading import Lock
from typing import cast

from .phase_timing import PhaseTimings
from .resources import POOL_RAMP_INTERVAL_SECONDS

PoolProgressCallback = Callable[[int, int, str, Mapping[str, object] | None], None]
PoolEntryWriter = Callable[[Mapping[str, object]], None]
POOL_PROGRESS_EMIT_INTERVAL_SECONDS = 1.5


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
