"""Periodic reclamation of jobs whose worker stopped renewing its lease.

``recover_stale_running`` used to be called only from read paths (claim / get /
active_snapshots). During a research-process restart nobody calls those
endpoints, so a job could stay ``running`` indefinitely and the
``MAX_CLAIM_REQUEUES`` failed verdict would never be reached.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import Protocol

from aquest.strategy_discovery.job_store import DEFAULT_STALE_AFTER_SECONDS

logger = logging.getLogger(__name__)

DEFAULT_SWEEP_INTERVAL_SECONDS = 30.0


class _StaleJobStore(Protocol):
    def recover_stale_running(self, *, stale_after_seconds: float) -> list[str]: ...


class StaleJobSweeper:
    """Drive stale-job recovery on a timer, independently of frontend traffic."""

    def __init__(
        self,
        job_store: _StaleJobStore,
        *,
        interval_seconds: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        on_recovered: Callable[[Sequence[str]], None] | None = None,
    ) -> None:
        if interval_seconds <= 0 or stale_after_seconds <= 0:
            raise ValueError("过期任务回收的间隔与 stale 时间必须大于 0")
        self._job_store = job_store
        self._interval_seconds = interval_seconds
        self._stale_after_seconds = stale_after_seconds
        self._on_recovered = on_recovered

    def sweep_once(self) -> list[str]:
        recovered = list(
            self._job_store.recover_stale_running(stale_after_seconds=self._stale_after_seconds)
        )
        if recovered:
            logger.warning("回收 %d 个过期策略任务: %s", len(recovered), recovered[:10])
            if self._on_recovered is not None:
                self._on_recovered(recovered)
        return recovered

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self._interval_seconds)
            try:
                # recover_stale_running 会开 DuckDB 连接，别把它放在事件循环里。
                await asyncio.to_thread(self.sweep_once)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 一次回收失败不能停掉整个清扫
                logger.exception("过期策略任务回收失败，下一轮继续")
