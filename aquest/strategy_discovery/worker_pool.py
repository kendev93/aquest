"""Strategy-pool tracking and market-research job execution for the worker."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from queue import Empty, Full, Queue
from statistics import median
from typing import TYPE_CHECKING, cast

from aquest.screening.jobs import TaskCancelledError
from aquest.strategy_pool.service import (
    MarketStrategyPoolService,
    PoolProgressCallback,
)
from aquest.strategy_pool.tracking_runner import PoolTrackingRunner

from .worker_api_client import TransientWorkerApiError

if TYPE_CHECKING:
    from .worker import StrategyJobClient

logger = logging.getLogger(__name__)

#: 逐标的结果连续攒到这么多条还没送进库，就认定后端已经不是一时抖动：这些结果只在
#: 本进程内存里，继续跑等于默默丢掉几千只标的的研究产出，不如让任务带着原因失败。
_MAX_DEFERRED_POOL_ENTRIES = 256


def _summarize_pool_changes(changes: list[Mapping[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {
        "new_symbols": sum(row.get("new") is True for row in changes),
        "retained_symbols": sum(row.get("retained") is True for row in changes),
    }
    drawdown_increased: set[tuple[object, object]] = set()
    for objective in ("annual_return", "sharpe"):
        improved: list[tuple[float, Mapping[str, object]]] = []
        for row in changes:
            comparisons = row.get("comparisons")
            change = comparisons.get(objective) if isinstance(comparisons, Mapping) else None
            if not isinstance(change, Mapping):
                continue
            score = change.get("score")
            if isinstance(score, (int, float)) and score > 1e-9:
                improved.append((score, row))
            drawdown = change.get("drawdown")
            if isinstance(drawdown, (int, float)) and drawdown > 1e-9:
                drawdown_increased.add((row["market"], row["code"]))
        improved.sort(key=lambda item: (-item[0], str(item[1]["market"]), str(item[1]["code"])))
        result[objective] = {
            "improved_symbols": len(improved),
            "median_delta": median(score for score, _ in improved) if improved else None,
            "top": [
                {
                    "market": row["market"],
                    "code": row["code"],
                    "name": row.get("name"),
                    "delta": score,
                }
                for score, row in improved[:5]
            ],
        }
    result["drawdown_increased_symbols"] = len(drawdown_increased)
    return result


class PoolResearchCancelled(TaskCancelledError):
    def __init__(self, changes: dict[str, object], unpersisted_entries: int) -> None:
        super().__init__("全市场策略池研究已取消")
        self.metadata = {
            "strategy_changes": changes,
            "unpersisted_entries": unpersisted_entries,
        }


class DeferredPoolEntryWriter:
    """后端一时答不上时把逐标的结果按序攒着继续研究，别把几小时的任务判死。

    只对 `TransientWorkerApiError`（超时或暂时不可用）让步——其它异常说明请求本身有
    问题，重试也不会变好，照旧抛出。补发严格按写入顺序：同一标的的检查点晚落库才有
    意义，乱序会让早先的结果盖掉新的。生产实测一次后端不可用持续了 5 分钟，而逐标的
    节拍约 75-100 秒，一次抖动只攒得下几条，下一次写入就顺带补出去了。
    """

    def __init__(self, write: Callable[[Mapping[str, object]], None]) -> None:
        self._write = write
        self._pending: list[Mapping[str, object]] = []
        self._warning_open = False

    def __call__(self, entry: Mapping[str, object]) -> None:
        self._pending.append(entry)
        self._flush()
        if self.pending_entry_count > _MAX_DEFERRED_POOL_ENTRIES:
            raise TransientWorkerApiError(
                f"逐标的结果已连续 {len(self._pending)} 条未能落库，策略 worker API 持续不可用"
            )

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def pending_entry_count(self) -> int:
        return sum(
            len(entries) if isinstance(entries := item.get("entries"), list) else 1
            for item in self._pending
        )

    def flush(self) -> int:
        """任务收尾再补一轮，返回仍然没能落库的条数。"""

        self._flush()
        return len(self._pending)

    def _flush(self) -> None:
        while self._pending:
            try:
                self._write(self._pending[0])
            except TransientWorkerApiError as exc:
                if not self._warning_open:
                    logger.warning(
                        "策略 worker 暂时无法落库逐标的结果，先攒着并继续研究（%d 条待补）: %s",
                        len(self._pending),
                        exc,
                    )
                    self._warning_open = True
                return
            self._pending.pop(0)
            self._warning_open = False


def _write_pool_entry_group(
    job_id: str,
    confirmed: dict[tuple[str, str], Mapping[str, object]],
    write_many: Callable[[str, list[Mapping[str, object]]], None],
    group: Mapping[str, object],
) -> None:
    """剥离内部变更字段后批量写入一组逐股结果并登记确认的变更。"""

    entries = cast(list[Mapping[str, object]], group["entries"])
    outgoing: list[Mapping[str, object]] = [
        {key: value for key, value in entry.items() if key != "_research_change"}
        for entry in entries
    ]
    write_many(job_id, outgoing)
    for entry in entries:
        if isinstance(change := entry.get("_research_change"), Mapping):
            confirmed[str(change["market"]), str(change["code"])] = change


def _consume_pool_entry_queue(
    queue: Queue[Mapping[str, object] | None],
    deferred: DeferredPoolEntryWriter,
) -> int:
    """消费逐股结果队列，按批或按 1 秒窗口聚合后交给延迟写入器。"""

    pending: list[Mapping[str, object]] = []
    deadline = 0.0
    while True:
        timeout = max(0.0, deadline - time.monotonic()) if pending else None
        try:
            entry = queue.get(timeout=timeout)
        except Empty:
            deferred({"entries": pending})
            pending = []
            continue
        if entry is None:
            if pending:
                deferred({"entries": pending})
            return deferred.flush()
        if not pending:
            deadline = time.monotonic() + 1.0
        pending.append(entry)
        if len(pending) >= 16 or time.monotonic() >= deadline:
            deferred({"entries": pending})
            pending = []


def _push_pool_entry(
    queue: Queue[Mapping[str, object] | None],
    save: Future[int],
    entry: Mapping[str, object] | None,
) -> None:
    """向批量保存队列写入条目；保存线程提前退出时立即抛出。"""

    while True:
        if save.done():
            save.result()
            raise RuntimeError("批量保存线程已退出")
        try:
            queue.put(entry, timeout=0.25)
            return
        except Full:
            continue


class _WorkerPoolMixin:
    """Execute strategy-pool tracking and market-research jobs with durable writes."""

    _job_store: StrategyJobClient
    _strategy_pool_service: MarketStrategyPoolService | None
    _pool_tracking_service: PoolTrackingRunner | None

    def _dispatch_pool_tracking(
        self,
        job_id: str,
        payload: Mapping[str, object],
        *,
        abort_check: Callable[[], bool],
        progress_callback: PoolProgressCallback,
    ) -> dict[str, object]:
        """执行策略池跟踪任务，进度上报合并到单线程避免阻塞计算。"""

        if self._pool_tracking_service is None:
            raise ValueError("策略池跟踪服务未配置")
        writer = getattr(self._job_store, "write_pool_tracking", None)
        if not callable(writer):
            raise ValueError("策略 worker 不支持保存跟踪账户")
        tracking_writer = writer
        batch_writer = getattr(self._job_store, "write_pool_tracking_many", None)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pool-progress") as reporter:
            in_flight: Future[None] | None = None

            def report_tracking_progress(
                current: int,
                total: int,
                phase: str,
                metadata: Mapping[str, object] | None = None,
            ) -> None:
                nonlocal in_flight
                # 上一次还在等后端时跳过中间状态。下一次回调直接上报当时的最新进度。
                if in_flight is not None:
                    if not in_flight.done():
                        return
                    in_flight.result()
                in_flight = reporter.submit(
                    progress_callback, current, total, phase, dict(metadata or {})
                )

            result = self._pool_tracking_service.run(
                payload,
                progress=report_tracking_progress,
                abort_check=abort_check,
                writer=lambda snapshot: tracking_writer(job_id, snapshot),
                batch_writer=(
                    (lambda items: batch_writer(job_id, items)) if callable(batch_writer) else None
                ),
            )
            # 收尾等最后一个在途请求，避免旧进度与任务终态并发写入。
            if in_flight is not None:
                in_flight.result()
            return result

    def _dispatch_market_pool(
        self,
        job_id: str,
        payload: Mapping[str, object],
        *,
        abort_check: Callable[[], bool],
        progress_callback: PoolProgressCallback,
    ) -> dict[str, object]:
        """执行全市场/单股策略池研究任务，并把逐股结果可靠落库。"""

        if self._strategy_pool_service is None:
            raise ValueError("全市场策略池服务未配置")
        writer = getattr(self._job_store, "write_pool_entry", None)
        if not callable(writer):
            raise ValueError("策略 worker 不支持逐股保存策略池检查点")
        saved_changes: dict[tuple[str, str], Mapping[str, object]] = {}

        def save_entry(entry: Mapping[str, object]) -> None:
            payload = dict(entry)
            change = payload.pop("_research_change", None)
            writer(job_id, payload)
            # 延迟补写也经过这里；只有后端确认后才计入任务成果。
            if isinstance(change, Mapping):
                saved_changes[str(change["market"]), str(change["code"])] = change

        entry_batch_writer = getattr(self._job_store, "write_pool_entries", None)
        if payload.get("mode") == "full" and callable(entry_batch_writer):
            return self._run_batched_pool_research(
                payload, job_id, progress_callback, abort_check, writer, entry_batch_writer
            )
        return self._run_sequential_pool_research(
            payload,
            job_id,
            progress_callback,
            abort_check,
            save_entry=save_entry,
            saved_changes=saved_changes,
        )

    def _run_sequential_pool_research(
        self,
        payload: Mapping[str, object],
        job_id: str,
        progress_callback: PoolProgressCallback,
        abort_check: Callable[[], bool],
        *,
        save_entry: Callable[[Mapping[str, object]], None],
        saved_changes: dict[tuple[str, str], Mapping[str, object]],
    ) -> dict[str, object]:
        """逐股提交检查点并等待落库，任务结束时汇报未落库条数与变更摘要。"""

        assert self._strategy_pool_service is not None
        deferred = DeferredPoolEntryWriter(save_entry)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pool-entry-write") as saver:
            pending_save: Future[None] | None = None

            def await_save() -> None:
                nonlocal pending_save
                if pending_save is not None:
                    pending_save.result()
                    pending_save = None

            def enqueue_entry(entry: Mapping[str, object]) -> None:
                nonlocal pending_save
                await_save()
                if payload.get("mode") != "full" or entry.get("reset"):
                    deferred(entry)
                else:
                    pending_save = saver.submit(deferred, dict(entry))

            snapshot_reader = getattr(self._job_store, "read_pool_research_snapshot", None)
            try:
                result = dict(
                    self._strategy_pool_service.run(
                        payload,
                        job_id=job_id,
                        progress_callback=progress_callback,
                        abort_check=abort_check,
                        entry_writer=enqueue_entry,
                        research_snapshot_reader=(
                            (lambda: snapshot_reader(job_id)) if callable(snapshot_reader) else None
                        ),
                    )
                )
            except TaskCancelledError as exc:
                await_save()
                if payload.get("mode") != "full":
                    raise
                raise PoolResearchCancelled(
                    _summarize_pool_changes(list(saved_changes.values())),
                    deferred.pending_count,
                ) from exc
            await_save()
            leftover = deferred.flush()
        if leftover:
            logger.error("策略池任务结束时仍有 %d 条逐标的结果没能落库", leftover)
            result["unpersisted_entries"] = leftover
        if result.get("mode") == "full":
            result["strategy_changes"] = _summarize_pool_changes(list(saved_changes.values()))
        return result

    def _run_batched_pool_research(
        self,
        payload: Mapping[str, object],
        job_id: str,
        progress: PoolProgressCallback,
        abort_check: Callable[[], bool],
        write_one: Callable[[str, Mapping[str, object]], None],
        write_many: Callable[[str, list[Mapping[str, object]]], None],
    ) -> dict[str, object]:
        """全市场模式把逐股结果按批合并写入，减少后端请求与事务次数。"""

        assert self._strategy_pool_service is not None
        queue: Queue[Mapping[str, object] | None] = Queue(maxsize=32)
        confirmed: dict[tuple[str, str], Mapping[str, object]] = {}

        def save_group(group: Mapping[str, object]) -> None:
            _write_pool_entry_group(job_id, confirmed, write_many, group)

        deferred = DeferredPoolEntryWriter(save_group)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pool-entry-batch") as executor:
            save = executor.submit(_consume_pool_entry_queue, queue, deferred)

            def enqueue(entry: Mapping[str, object]) -> None:
                if entry.get("reset"):
                    write_one(job_id, entry)
                else:
                    _push_pool_entry(queue, save, dict(entry))

            snapshot_reader = getattr(self._job_store, "read_pool_research_snapshot", None)
            cancelled: TaskCancelledError | None = None
            try:
                result = dict(
                    self._strategy_pool_service.run(
                        payload,
                        job_id=job_id,
                        progress_callback=progress,
                        abort_check=abort_check,
                        entry_writer=enqueue,
                        research_snapshot_reader=(
                            (lambda: snapshot_reader(job_id)) if callable(snapshot_reader) else None
                        ),
                    )
                )
            except TaskCancelledError as exc:
                cancelled = exc
                result = {}
            finally:
                if not save.done():
                    _push_pool_entry(queue, save, None)
            save.result()
        changes = _summarize_pool_changes(list(confirmed.values()))
        unsaved = deferred.pending_entry_count
        if cancelled is not None:
            raise PoolResearchCancelled(changes, unsaved) from cancelled
        result["strategy_changes"] = changes
        if unsaved:
            result["unpersisted_entries"] = unsaved
        return result
