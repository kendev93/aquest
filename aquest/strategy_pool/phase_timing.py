"""Task-level phase timings for incremental pool updates.

Pure observation: samples never feed a backtest number, a candidate score, or a
sorting decision. They exist to answer "where did the incremental update get
slower" without waiting for the whole review roadmap.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

PHASES = (
    "risk_search_ms",
    "replacement_review_ms",
    "progress_report_ms",
    "persist_wait_ms",
)


class PhaseTimings:
    """Thread-safe samples with cached P50/P95 snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._samples: dict[str, list[float]] = {phase: [] for phase in PHASES}
        self._cache: dict[str, dict[str, float | int]] = {}
        self._dirty = False

    def record(self, phase: str, elapsed_ms: float) -> None:
        if phase not in self._samples or not math.isfinite(elapsed_ms) or elapsed_ms < 0:
            return
        with self._lock:
            self._samples[phase].append(round(elapsed_ms, 3))
            self._dirty = True

    @contextmanager
    def measure(self, phase: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.record(phase, (time.perf_counter() - started) * 1000)

    def snapshot(self) -> dict[str, dict[str, float | int]]:
        with self._lock:
            if not self._dirty:
                return dict(self._cache)
            computed: dict[str, dict[str, float | int]] = {}
            for phase, raw in self._samples.items():
                if not raw:
                    continue
                values = sorted(raw)
                count = len(values)
                # nearest-rank：小样本也要把最慢的那次算进 P95，否则 5 个样本
                # 的 P95 会被凑成第 4 个，「落库偶发卡住」在报表里消失。
                median = values[max(0, math.ceil(0.5 * count) - 1)]
                p95 = values[max(0, math.ceil(0.95 * count) - 1)]
                computed[phase] = {
                    "count": count,
                    "p50_ms": round(median, 3),
                    "p95_ms": round(p95, 3),
                    "total_ms": round(sum(values), 3),
                }
            self._cache = computed
            self._dirty = False
            return dict(computed)
