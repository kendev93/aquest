"""Single-run orchestration for strategy-pool tracking replay and persistence."""

from __future__ import annotations

import logging
import multiprocessing
import time
from collections.abc import Callable, Mapping
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from datetime import time as day_time
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from aquest.concurrency import visible_cpu_count
from aquest.screening.jobs import TaskCancelledError, TaskUserError
from aquest.strategy_discovery.worker_api_client import TransientWorkerApiError

from .resources import (
    MemoryStatus,
    PoolConcurrencyRamp,
    cpu_bounded_worker_count,
    memory_bounded_worker_count,
    memory_status,
    pool_worker_cap,
)
from .signal_session import execution_cutoff
from .store import StrategyPoolStore
from .tracking_plan import plan_tracking_batches, select_tracking_versions
from .tracking_projection import project_tracking_result
from .tracking_store import OBJECTIVES

if TYPE_CHECKING:
    from .tracking_runner import PoolTrackingRunner

logger = logging.getLogger(__name__)


class PoolTrackingRun:
    """一次策略池跟踪扫描的上下文、状态与阶段方法。"""

    def __init__(
        self,
        runner: PoolTrackingRunner,
        payload: Mapping[str, Any],
        *,
        progress: Callable[..., None],
        abort_check: Callable[[], bool],
        writer: Callable[[dict[str, Any]], Any],
        batch_writer: Callable[[list[dict[str, Any]]], list[Any]] | None,
    ) -> None:
        self._runner = runner
        self._payload = payload
        self._progress_cb = progress
        self._abort_check = abort_check
        self._writer = writer
        self._batch_writer = batch_writer
        self._run_started = 0.0
        self._timing: dict[str, float | int] = {}
        self._all_versions: list[dict[str, Any]] = []
        self._historical = False
        self._selected_goal = "annual_return"
        self._single_objective = False
        self._names: dict[tuple[str, str], str] = {}
        self._exclude_st = False
        self._benchmarks: dict[tuple[str, str], float | None] = {}
        self._research_ends: dict[tuple[str, str], date | None] = {}
        self._pool_total = 0
        self._results: dict[str, dict[str, Any]] = {}
        self._applied: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
        self._selected_ids: Any = None
        self._selected_objectives: set[str] = set()
        self._total = 0
        self._target_data_date = ""
        self._revisions: dict[tuple[str, str], str] = {}
        self._tasks: list[tuple[list[list[dict[str, Any]]], bool]] = []
        self._replay_ids: list[str] = []
        self._blob_window: dict[str, bytes | None] = {}
        self._blob_cursor = 0
        self._completed = 0
        self._failed = 0
        self._skipped = 0
        self._phase_totals: dict[str, float] = {}
        self._snapshot_batch: list[dict[str, Any]] = []
        self._flush_pool: ThreadPoolExecutor | None = None
        self._flush_futures: list[Future[list[Any]]] = []
        self._slots: list[tuple[ExitStack, ProcessPoolExecutor]] = []
        self._pending: dict[
            Future[list[tuple[str, Any]]],
            tuple[list[list[dict[str, Any]]], ProcessPoolExecutor, float],
        ] = {}
        self._task_cursor = 0
        self._exhausted = True
        self._maximum = 0
        self._ramp: PoolConcurrencyRamp | None = None

    def execute(self) -> dict[str, Any]:
        """执行一次完整的跟踪扫描并返回结果结构。"""

        self._run_started = time.monotonic()
        self._init_timing()
        self._load_versions()
        self._build_results()
        self._plan_work()
        self._project_cached_other_objectives()
        self._run_replay_loop()
        self._log_timing()
        return {
            **self._results[self._selected_goal],
            "results_by_objective": self._results,
            "simulation_rank_version": 2,
            "total_symbols": self._total,
            "pool_total_symbols": self._pool_total,
            "completed_symbols": self._completed,
            "failed_symbols": self._failed,
            "skipped_symbols": self._skipped,
            "timing": self._timing,
        }

    def _init_timing(self) -> None:
        """初始化阶段耗时累计器（全部是计数与单调时钟，不改任何行为）。"""

        from . import tracking_runner

        # 阶段耗时：主进程里串行的工作（整批读检查点块、写库等待）和 worker 里的并行回放
        # 分开记，否则只看总时长会误判瓶颈。全部是计数与单调时钟，不改任何行为。
        # ``replay_compute_s`` 是各 worker 计算耗时之和，并行时可能大于 ``replay_wall_s``；
        # 两者之差要结合 ``replay_overhead_s``（排队 + IPC + worker 启动）一起看。
        # ``REPLAY_PHASE_KEYS`` 把 compute 再拆开：每天只多处理一个交易日，单只却按整段
        # 历史付时间，得先看清是读行情、前缀校验还是全历史报告在吃。
        self._timing = {
            "prepare_s": 0.0,
            "replay_wall_s": 0.0,
            "snapshot_load_s": 0.0,
            "replay_compute_s": 0.0,
            "replay_overhead_s": 0.0,
            "write_s": 0.0,
            "total_s": 0.0,
            "reused_symbols": 0,
            "replayed_symbols": 0,
            "worker_starts": 0,
            **{key: 0.0 for key in tracking_runner.REPLAY_PHASE_KEYS},
        }

    def _load_versions(self) -> None:
        """读取跟踪版本、标的简称、研究设置与条目基准上下文。"""

        from . import tracking_runner

        self._progress_cb(
            0,
            1,
            "准备信号扫描",
            {
                "mode": "signals",
                "scan_session": self._payload.get("as_of_date"),
                "phase_label": "读取策略版本，检查行情与快照",
            },
        )
        historical = self._payload.get("replayed") is True and isinstance(
            self._payload.get("as_of_date"), str
        )
        self._historical = historical
        if historical:
            signal_day = date.fromisoformat(str(self._payload["as_of_date"]))
            cutoff = tracking_runner._read_with_retry(
                lambda: execution_cutoff(self._runner.store, signal_day)
            )
            cutoff = cutoff or datetime.combine(signal_day + timedelta(days=1), day_time.min)
            cutoff = cutoff.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            all_versions = tracking_runner._read_with_retry(
                lambda: self._runner.tracks.versions_before(cutoff)
            )
        else:
            all_versions = tracking_runner._read_with_retry(self._runner.tracks.current_versions)
        self._all_versions = all_versions
        self._selected_goal = str(self._payload.get("objective") or "annual_return")
        # False = 只刷当前目标（默认的手动刷新）；None/True 兼容旧任务，双目标都刷。
        self._single_objective = self._payload.get("dual_objectives") is False
        self._names = tracking_runner._read_with_retry(
            lambda: self._runner._instrument_names(all_versions)
        )
        settings = tracking_runner._read_with_retry(
            StrategyPoolStore(self._runner.store).read_research_settings
        )
        self._exclude_st = (settings or {}).get("exclude_st") is True
        self._benchmarks, self._research_ends = (
            ({}, {})
            if historical
            else tracking_runner._read_with_retry(lambda: self._runner._entry_context(all_versions))
        )
        self._pool_total = len(all_versions)

    def _build_results(self) -> None:
        """初始化双目标结果结构与「当前生效版本」索引。"""

        all_versions = self._all_versions
        self._results = {
            goal: dict(
                mode="signals",
                objective=goal,
                as_of_date=self._payload.get("as_of_date"),
                data_lag=self._payload.get("data_lag"),
                buy_signals=[],
                sell_signals=[],
                states=[],
                holding_scope="per_stock_strategy",
                holding_snapshot_complete=True,
                model_portfolio=dict(
                    available=True,
                    holding_scope="per_stock_strategy",
                    holdings=[],
                    risk_exit_signals=[],
                    failed_symbols=0,
                ),
            )
            for goal in OBJECTIVES
        }
        applied: dict[tuple[Any, Any, Any], dict[str, Any]] = {
            (v["market"], v["code"], v["objective"]): v
            for v in all_versions
            if v["source"] == "automatic"
        }
        applied.update(
            {
                (v["market"], v["code"], v["objective"]): v
                for v in all_versions
                if v["source"] == "manual"
            }
        )
        self._applied = applied

    def _is_applied(self, v: Mapping[str, Any]) -> bool:
        """该版本是否仍是当前生效版本。"""

        current = self._applied.get((v["market"], v["code"], v["objective"]), {})
        return bool(current.get("version_id") == v["version_id"])

    def _plan_work(self) -> None:
        """选择本轮跟踪版本并按数据修订号划分复用/回放批次。"""

        from . import tracking_runner

        selected_ids, selected_versions = select_tracking_versions(
            self._all_versions,
            self._payload,
            historical=self._historical,
            selected_goal=self._selected_goal,
            single_objective=self._single_objective,
        )
        self._selected_ids = selected_ids
        self._selected_objectives = {str(v["objective"]) for v in selected_versions}
        self._total = len(selected_versions)
        self._target_data_date = str(self._payload.get("as_of_date") or "")
        self._revisions = self._runner._data_revisions(
            {(str(v["market"]), str(v["code"])) for v in selected_versions}
        )
        self._tasks, self._replay_ids = plan_tracking_batches(
            selected_versions,
            self._revisions,
            self._target_data_date,
            chunk_size=tracking_runner.REPLAY_CHUNK_SIZE,
        )
        if not self._tasks:
            self._progress_cb(
                0,
                self._total,
                "跟踪各股策略",
                dict(
                    mode="signals",
                    completed_symbols=0,
                    failed_symbols=0,
                    total_symbols=self._total,
                    current_parallelism=0,
                    maximum_parallelism=pool_worker_cap(),
                    phase_label="增量跟踪各股账户",
                ),
            )

    def _project_cached_other_objectives(self) -> None:
        """只跟踪单目标时，另一目标的榜单用当前版本的缓存摘要补全。"""

        # 只跟踪某一个目标时，另一目标的榜单用各自当前版本的缓存摘要补全（结果始终
        # 带两套面板）；同一个目标内不再投影未选中的标的——单只任务的结果保持
        # 目标标的自身，页面按「单只增量」合并时才不会把整块榜单重复追加。
        if self._selected_ids is None:
            return
        for v in self._all_versions:
            if (
                v["version_id"] not in self._selected_ids
                and str(v["objective"]) not in self._selected_objectives
                and v["summary"]
                and self._applied.get((v["market"], v["code"], v["objective"]), {}).get(
                    "version_id"
                )
                == v["version_id"]
            ):
                self._project(v, v["summary"])

    def _project(self, v: dict[str, Any], summary: dict[str, Any]) -> None:
        project_tracking_result(
            self._results[v["objective"]],
            v,
            summary,
            as_of_date=self._payload.get("as_of_date"),
            names=self._names,
            benchmarks=self._benchmarks,
            research_ends=self._research_ends,
            exclude_st=self._exclude_st,
        )

    def _project_reused(self, v: dict[str, Any]) -> None:
        """复用上一份快照时直接按摘要投影。

        ``summary_json`` 就是上一轮 ``consume`` 的产物（已经合并过持仓与账户字段），
        所以复用路径不需要再把检查点 blob 读出来解压。
        """

        summary = v.get("summary")
        if not isinstance(summary, Mapping) or not self._is_applied(v):
            return
        self._project(v, dict(summary))

    def _run_replay_loop(self) -> None:
        """在预算与进程池内跑完回放循环，并在收尾时排空快照写入。"""

        from . import tracking_runner

        self._phase_totals = dict.fromkeys(tracking_runner.REPLAY_PHASE_KEYS, 0.0)
        self._ramp = PoolConcurrencyRamp(
            interval_seconds=tracking_runner.TRACKING_RAMP_INTERVAL_SECONDS,
            initial_target=tracking_runner.TRACKING_RAMP_INITIAL_WORKERS,
        )
        self._maximum = pool_worker_cap()
        self._timing["prepare_s"] = time.monotonic() - self._run_started
        replay_started = time.monotonic()
        with self._runner.budget.stock(), ExitStack() as cleanup:
            # 写库放到后台线程：压缩 + 批量写一批约十几秒，占着这段主循环就等于让所有
            # worker 空转（全量扫描实测写库占墙钟 46%）。最多排两批，超出的先等最早的。
            flush_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="snapshot-write")
            cleanup.callback(flush_pool.shutdown, wait=False, cancel_futures=True)
            self._flush_pool = flush_pool
            # 首个 slot 只在「确实有要回放的组」时申请：建一个 slot 要 spawn 进程 + 重新
            # import（实测 0.7-0.9 秒），全命中复用时它整轮都在闲着，白付一次冷启动。
            first = self._new_slot(cleanup, True) if self._replay_ids else None
            self._slots = [first] if first is not None else []
            self._exhausted = not bool(self._tasks)
            self._loop(cleanup)
            # 最后一批也要落库：仍走后台线程，避免重复一套同步写。
            if self._snapshot_batch or self._flush_futures:
                self._report_progress("等待快照保存")
            self._flush_snapshots(drain_all=True)
        self._timing["replay_wall_s"] = time.monotonic() - replay_started
        self._timing["total_s"] = time.monotonic() - self._run_started
        self._timing.update(self._phase_totals)

    def _loop(self, cleanup: ExitStack) -> None:
        """主循环：复用组就地投影，按资源上限扩缩 slot 并回收已完成回放。"""

        while not self._exhausted or self._pending:
            if self._abort_check():
                for future in self._pending:
                    future.cancel()
                raise TaskCancelledError("每日策略池跟踪已取消")
            self._process_reused_groups()
            self._exhausted = self._task_cursor >= len(self._tasks)
            memory = memory_status()
            target, affordable = self._resource_target(memory)
            self._trim_slots(affordable)
            if not self._exhausted and len(self._slots) < target:
                borrowed = self._new_slot(cleanup, False)
                if borrowed:
                    self._slots.append(borrowed)
            self._submit_ready_tasks(target)
            if not self._pending:
                if self._exhausted:
                    break
                if not self._slots or target <= 0:
                    raise TaskUserError("资源不足，本轮信号扫描已跳过，稍后自动重试")
                # 复用路径不提交任何任务（行情没变时整轮都是复用），以前这里直接
                # break，结果只扫到第一组就当成"扫完了"发布出去：周末全命中复用时，
                # 当天面板会只剩一只标的，其余全部显示"信号待刷新"。还有组没处理
                # 就得继续下一轮。
                continue
            self._collect_finished()
            self._report_progress()

    def _process_reused_groups(self) -> None:
        """复用组就地处理，不占进程也不占 slot。"""

        while self._task_cursor < len(self._tasks) and self._tasks[self._task_cursor][1]:
            chunk, _reusable = self._tasks[self._task_cursor]
            self._task_cursor += 1
            # 同一行情日、同一份数据、同一版引擎：上一份快照就是这一轮的结果。
            # 摘要里已经有上一轮算好的持仓与账户字段，不提交回放、也不读检查点。
            group = chunk[0]
            self._timing["reused_symbols"] = int(self._timing["reused_symbols"]) + len(group)
            for member in group:
                self._project_reused(member)
                self._completed += 1
            self._report_progress()

    def _resource_target(self, memory: MemoryStatus) -> tuple[int, int]:
        """按内存与 CPU 压力计算目标并发与可负担的 slot 数。"""

        from . import tracking_runner

        maximum = self._maximum
        active = len(self._pending)
        memory_limit = memory_bounded_worker_count(
            status=memory,
            estimated_worker_bytes=512 * 1024**2,
            maximum_workers=maximum,
            active_workers=active,
        )
        cpu_limit = cpu_bounded_worker_count(
            load_average_1m=tracking_runner.get_cpu_load_average_1m(),
            visible_cpus=visible_cpu_count(),
            maximum_workers=maximum,
            active_workers=active,
        )
        assert self._ramp is not None
        target = self._ramp.target(
            resource_limit=min(memory_limit, cpu_limit),
            active_workers=active,
            now=time.monotonic(),
        )
        # 回收只看内存，不看 CPU 压力：把并发拉起来之后抬高分位数的主要是我们
        # 自己那批 worker，按 CPU 拆掉再重开要再付一次 spawn+import。实测一轮
        # 101 次启动、有效并行只有 2.4/8。空闲 slot 不占 CPU，只占配额，下一批直接用。
        affordable = memory_bounded_worker_count(
            status=memory,
            estimated_worker_bytes=512 * 1024**2,
            maximum_workers=maximum,
            active_workers=0,
        )
        return target, affordable

    def _trim_slots(self, affordable: int) -> None:
        """按内存可负担上限回收空闲 slot（不碰在途任务）。"""

        busy = {id(executor) for _, executor, _ in self._pending.values()}
        keep = max(1, affordable)
        if len(self._slots) > keep:
            for slot in list(reversed(self._slots)):
                if len(self._slots) <= keep:
                    break
                if id(slot[1]) not in busy:
                    slot[0].close()
                    self._slots.remove(slot)

    def _submit_ready_tasks(self, target: int) -> None:
        """给空闲 slot 领取回放任务并提交到进程池。"""

        from . import tracking_runner

        busy = {id(executor) for _, executor, _ in self._pending.values()}
        for _, executor in self._slots[:target]:
            if self._exhausted or id(executor) in busy:
                continue
            # 队头到这里一定已经不是复用组（上面刚排干净），直接当回放任务领。
            chunk, _reusable = self._tasks[self._task_cursor]
            self._task_cursor += 1
            self._exhausted = self._task_cursor >= len(self._tasks)
            versions = [self._replay_version(group[0]) for group in chunk]
            previous_blobs = [self._take_blob(group[0]["version_id"]) for group in chunk]
            self._pending[
                executor.submit(tracking_runner._replay_batch, versions, previous_blobs)
            ] = (chunk, executor, time.monotonic())

    def _replay_version(self, v: Mapping[str, Any]) -> dict[str, Any]:
        """补上目标数据日、数据修订与条目基准，作为回放 worker 的输入。"""

        key = (str(v["market"]), str(v["code"]))
        return dict(
            v,
            target_data_date=self._payload.get("as_of_date"),
            data_revision=self._revisions.get(key),
            benchmark_return=self._benchmarks.get(key),
            research_end=self._research_ends.get(key),
        )

    def _take_blob(self, version_id: str) -> bytes | None:
        """上一份检查点的压缩块：窗口里没有再补一批（正常就是接下来要用的那几只）。"""

        from . import tracking_runner

        if self._historical:
            return None
        if version_id in self._blob_window:
            return self._blob_window.pop(version_id)
        chunk_ids = self._replay_ids[
            self._blob_cursor : self._blob_cursor + tracking_runner.SNAPSHOT_PREFETCH
        ]
        started = time.monotonic()
        blobs = self._runner._snapshot_blobs(chunk_ids)
        # 记住这一批确认缺失的版本，避免下一只缺失时提前读取下一批。
        self._blob_window.update((item, blobs.get(item)) for item in chunk_ids)
        self._blob_cursor += len(chunk_ids)
        self._timing["snapshot_load_s"] = (
            float(self._timing["snapshot_load_s"]) + time.monotonic() - started
        )
        return self._blob_window.pop(version_id, None)

    def _collect_finished(self) -> None:
        """等待并结算已完成回放批次，更新计时与投影。"""

        finished, _ = wait(self._pending, timeout=0.25, return_when=FIRST_COMPLETED)
        for future in finished:
            chunk, _executor, submitted_at = self._pending.pop(future)
            try:
                outcomes = future.result()
            except TaskCancelledError:
                raise
            except Exception as exc:
                for chunk_group in chunk:
                    self._fail_group(chunk_group, str(exc)[:500])
                continue
            elapsed = time.monotonic() - submitted_at
            computed = 0.0
            for group, outcome in zip(chunk, outcomes, strict=True):
                status, outcome_payload = outcome
                if status != "ok":
                    self._fail_group(group, str(outcome_payload))
                    continue
                blob, summary, compute_s, timings = cast(
                    tuple[str, dict[str, Any], float, dict[str, float]], outcome_payload
                )
                computed += compute_s
                self._timing["replay_compute_s"] = (
                    float(self._timing["replay_compute_s"]) + compute_s
                )
                self._timing["replayed_symbols"] = int(self._timing["replayed_symbols"]) + len(
                    group
                )
                for phase_key, phase_seconds in timings.items():
                    if phase_key in self._phase_totals:
                        self._phase_totals[phase_key] += phase_seconds
                self._apply_snapshot(group, blob, summary)
            self._timing["replay_overhead_s"] = float(self._timing["replay_overhead_s"]) + max(
                0.0, elapsed - computed
            )

    def _fail_group(self, group: list[dict[str, Any]], message: str) -> None:
        self._failed += len(group)
        for v in group:
            try:
                if not self._historical:
                    self._writer(
                        dict(
                            version_id=v["version_id"],
                            signature=v["signature"],
                            error=message,
                        )
                    )
            except Exception:
                logger.exception(
                    "无法记录策略追踪失败状态 version_id=%s",
                    v["version_id"],
                )
            if self._is_applied(v):
                result = self._results[v["objective"]]
                result["holding_snapshot_complete"] = False
                result["model_portfolio"]["failed_symbols"] += 1

    def _apply_snapshot(
        self, group: list[dict[str, Any]], blob: str, summary: dict[str, Any]
    ) -> None:
        for v in group:
            if self._historical:
                if self._is_applied(v):
                    self._project(v, summary)
                self._completed += 1
                continue
            self._apply_snapshot_member(v, blob, summary)

    def _apply_snapshot_member(self, v: dict[str, Any], blob: str, summary: dict[str, Any]) -> None:
        from . import tracking_runner

        entry = dict(
            version_id=v["version_id"],
            signature=v["signature"],
            snapshot_blob=blob,
            summary=summary,
        )
        try:
            if self._batch_writer is not None:
                self._snapshot_batch.append(entry)
                if len(self._snapshot_batch) >= tracking_runner.SNAPSHOT_BATCH_SIZE:
                    self._flush_snapshots()
                if self._is_applied(v):
                    self._project(v, summary)
                self._completed += 1
                return
            # 没有批量通道（单只重跑等）：写被拒就不投影，面板里不留没落库的状态。
            ack = self._writer(entry)
        except TransientWorkerApiError as exc:
            # 传输/忙碌不是策略失败：版本状态保持原样，下一轮扫描重试。
            self._skipped += 1
            logger.warning(
                "跟踪快照暂未落库，下一轮重试 version_id=%s: %s",
                v["version_id"],
                exc,
            )
            if self._is_applied(v):
                self._project(v, summary)
            return
        except TaskCancelledError:
            raise
        except Exception as exc:
            self._failed += 1
            try:
                self._writer(
                    dict(
                        version_id=v["version_id"],
                        signature=v["signature"],
                        error=str(exc)[:500],
                    )
                )
            except Exception:
                logger.exception(
                    "无法记录策略追踪失败状态 version_id=%s",
                    v["version_id"],
                )
            if self._is_applied(v):
                result = self._results[v["objective"]]
                result["holding_snapshot_complete"] = False
                result["model_portfolio"]["failed_symbols"] += 1
            return
        if isinstance(ack, Mapping) and ack.get("saved") is False:
            self._skipped += 1
            return
        if self._is_applied(v):
            self._project(v, summary)
        self._completed += 1

    def _write_batch(self, batch: list[dict[str, Any]]) -> list[Any]:
        """写一批快照，返回逐只回执；不碰计数器（回执在主线程里结算）。"""

        acks: list[Any] | None = None
        if self._batch_writer is not None:
            started = time.monotonic()
            try:
                acks = self._batch_writer(batch)
            except TransientWorkerApiError as exc:
                # 超时后服务端可能仍在提交。让下次扫描按已持久化状态续跑。
                logger.warning(
                    "批量保存跟踪快照暂不可用（%d 条，等待 %.1f 秒）: %s",
                    len(batch),
                    time.monotonic() - started,
                    exc,
                )
                return [{"saved": False} for _ in batch]
            except Exception:
                logger.exception("批量保存跟踪快照失败，退回逐只写入")
        if acks is not None:
            return list(acks)
        acks = []
        for item in batch:
            try:
                acks.append(self._writer(item))
            except TransientWorkerApiError as exc:
                logger.warning(
                    "跟踪快照暂未落库，下一轮重试 version_id=%s: %s",
                    item.get("version_id"),
                    exc,
                )
                acks.append({"saved": False})
            except Exception:
                logger.exception("无法保存跟踪快照 version_id=%s", item.get("version_id"))
                acks.append({"saved": False})
        return acks

    def _apply_acks(self, acks: list[Any]) -> None:
        for ack in acks:
            if isinstance(ack, Mapping) and ack.get("saved") is False:
                # 这些标的进循环时已按「已完成」计过，退回给 skipped，三个计数不重复。
                self._skipped += 1
                self._completed -= 1

    def _drain_one(self) -> None:
        if not self._flush_futures:
            return
        started = time.monotonic()
        acks = self._flush_futures.pop(0).result()
        self._timing["write_s"] = float(self._timing["write_s"]) + time.monotonic() - started
        self._apply_acks(acks)

    def _flush_snapshots(self, *, drain_all: bool = False) -> None:
        if self._snapshot_batch:
            batch, self._snapshot_batch[:] = list(self._snapshot_batch), []
            assert self._flush_pool is not None
            self._flush_futures.append(self._flush_pool.submit(self._write_batch, batch))
        while self._flush_futures and (drain_all or len(self._flush_futures) >= 2):
            self._drain_one()

    def _new_slot(
        self, cleanup: ExitStack, blocking: bool
    ) -> tuple[ExitStack, ProcessPoolExecutor] | None:
        from . import tracking_runner

        context = ExitStack()
        try:
            grant = context.enter_context(
                self._runner.budget.lease(1, self._abort_check)
                if blocking
                else self._runner.budget.try_lease()
            )
            if not grant:
                context.close()
                return None
            executor = context.enter_context(
                ProcessPoolExecutor(
                    max_workers=1,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=tracking_runner._initialize,
                    initargs=(str(self._runner.store.database_path),),
                )
            )
            cleanup.callback(context.close)
            self._timing["worker_starts"] = int(self._timing["worker_starts"]) + 1
            return context, executor
        except BaseException:
            context.close()
            raise

    def _report_progress(self, phase: str = "增量跟踪各股账户") -> None:
        self._progress_cb(
            self._completed + self._failed + self._skipped,
            max(1, self._total),
            "跟踪各股策略",
            dict(
                mode="signals",
                completed_symbols=self._completed,
                failed_symbols=self._failed,
                skipped_symbols=self._skipped,
                reused_symbols=self._timing["reused_symbols"],
                pending_snapshot_batches=len(self._flush_futures) + bool(self._snapshot_batch),
                scan_session=self._payload.get("as_of_date"),
                total_symbols=self._total,
                current_parallelism=len(self._pending),
                maximum_parallelism=self._maximum,
                phase_label=phase,
            ),
        )

    def _log_timing(self) -> None:
        """输出本轮扫描的耗时拆解日志。"""

        from . import tracking_runner

        timing = self._timing
        logger.info(
            "策略池信号扫描耗时 %.1fs：准备 %.1fs，回放墙钟 %.1fs"
            "（计算 %.1fs，排队/IPC %.1fs），检查点读取 %.1fs，写库等待 %.1fs；"
            "复用 %d 只，回放 %d 只，worker 启动 %d 次",
            timing["total_s"],
            timing["prepare_s"],
            timing["replay_wall_s"],
            timing["replay_compute_s"],
            timing["replay_overhead_s"],
            timing["snapshot_load_s"],
            timing["write_s"],
            timing["reused_symbols"],
            timing["replayed_symbols"],
            timing["worker_starts"],
        )
        replayed = max(1, int(timing["replayed_symbols"]))
        logger.info(
            "跟踪回放阶段拆解（各进程之和，回放 %d 只；括号内是单只均摊）：%s",
            replayed,
            "，".join(
                f"{tracking_runner.REPLAY_PHASE_LABELS[key]} {self._phase_totals[key]:.1f}s"
                f"({self._phase_totals[key] * 1000 / replayed:.0f}ms)"
                for key in tracking_runner.REPLAY_PHASE_KEYS
            ),
        )
