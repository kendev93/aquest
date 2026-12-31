"""Background scheduling for once-per-day online market-data refreshes."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from aquest.adapters.market_sync import (
    AbortCheck,
    DetailCallback,
    MarketDataCancelledError,
    MarketSyncConfig,
    MarketSyncReport,
)
from aquest.indicators.precompute import (
    PRECOMPUTE_MAX_BARS,
    IndicatorPrecomputeService,
    should_defer_precompute,
)
from aquest.market_data.benchmark import BENCHMARK_SPECS, sync_benchmark
from aquest.market_data.dates import parse_iso_date
from aquest.market_data.market_caps import MARKET_CAP_BACKFILL_DESCRIPTION
from aquest.market_data.models import DataStoreStatus, stored_end_year
from aquest.market_data.store import MarketDataStore
from aquest.market_data.sync_call import call_market_sync
from aquest.market_data.sync_session import (
    MARKET_SESSION_PUBLISHED_TIME,
    latest_completed_session,
    refresh_calendar_when_stale,
    session_fully_downloaded,
)
from aquest.screening.jobs import (
    ProgressReporter,
    ScreenJobRunner,
    TaskCancelledError,
    phased_progress_callback,
    report_progress_detail,
)

logger = logging.getLogger(__name__)

AUTO_SYNC_DESCRIPTION = "自动行情同步"
#: 健康检查与修复也走行情任务通道：它们读写同一个库，且都能跑十几秒以上，
#: 必须能被 ``/market-data/jobs/{job_id}`` 查到、能被取消、能被「已有行情任务」闸门挡住。
HEALTH_CHECK_DESCRIPTION = "行情健康检查"
HEALTH_REPAIR_DESCRIPTION = "行情修复"
#: 下载后替换的整段重刷：和修复共用闸门，但范围是用户选的市场/板块而不是问题标的。
FULL_REFRESH_DESCRIPTION = "行情全量重刷"
MARKET_SYNC_EXCLUSIVE_GROUP = "market_data_sync"
MARKET_SYNC_JOB_DESCRIPTIONS = frozenset(
    {
        "本地行情导入",
        "本地行情自动导入",
        "行情同步",
        "全市场行情同步",
        "历史全量回填",
        FULL_REFRESH_DESCRIPTION,
        AUTO_SYNC_DESCRIPTION,
        HEALTH_CHECK_DESCRIPTION,
        HEALTH_REPAIR_DESCRIPTION,
        MARKET_CAP_BACKFILL_DESCRIPTION,
    }
)
ACTIVE_DATA_JOB_DESCRIPTIONS = frozenset(
    {
        *MARKET_SYNC_JOB_DESCRIPTIONS,
        "指标预计算",
    }
)
DEFAULT_AUTO_SYNC_INTERVAL_SECONDS = 15 * 60
#: 连续失败后的等待上限：源站限流或断网时，按 15 分钟猛敲一整个交易日只会更糟。
AUTO_SYNC_MAX_BACKOFF_SECONDS: float = 2 * 60 * 60
#: 指数位移的上限，只为了不把连错几个月的次数算成天文数字（真实上限由上面的封顶决定）。
_AUTO_SYNC_BACKOFF_MAX_STEPS = 24
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class IndicatorCacheLike(Protocol):
    """The slice of ``IndicatorCache`` the scheduler needs.

    刻意只用 Protocol：``indicators.cache`` 反过来依赖 ``market_data.store``，
    从本模块直接导入会把两个包锁成环。
    """

    def clear_memory(self) -> None: ...


class MarketSyncService(Protocol):
    def sync(
        self,
        config: MarketSyncConfig,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        detail_callback: DetailCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> MarketSyncReport | dict[str, object]: ...


def auto_sync_due(last_online_sync_at: str | None, *, now: datetime | None = None) -> bool:
    """Return whether the online market data has not been synced on the local day."""

    current = _as_shanghai(now or datetime.now(_SHANGHAI_TZ))
    if not last_online_sync_at:
        return True
    try:
        previous = datetime.fromisoformat(last_online_sync_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return _as_shanghai(previous).date() < current.date()


class AutomaticMarketSyncScheduler:
    """Submit at most one online refresh per local calendar day."""

    def __init__(
        self,
        *,
        store: MarketDataStore,
        runner: ScreenJobRunner,
        market_sync: MarketSyncService,
        precomputer: IndicatorPrecomputeService,
        vipdoc_path: str | Path | None = None,
        interval_seconds: float = DEFAULT_AUTO_SYNC_INTERVAL_SECONDS,
        enabled: bool = True,
        clock: Callable[[], datetime] | None = None,
        indicator_cache: IndicatorCacheLike | None = None,
        indicator_caches: Sequence[IndicatorCacheLike] | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("自动行情同步检查间隔必须大于 0")
        self._store = store
        self._runner = runner
        self._market_sync = market_sync
        self._precomputer = precomputer
        # 进程里可能有多份缓存（组合回测那份是独立实例）。只清一份会让回测继续
        # 命中上一版行情算出的指标，且不报错；这里统一持有并逐份清理。
        if indicator_caches is None:
            self._indicator_caches: tuple[IndicatorCacheLike, ...] = (
                () if indicator_cache is None else (indicator_cache,)
            )
        else:
            self._indicator_caches = tuple(indicator_caches)
        # Kept as a compatibility-shaped constructor argument for embedders.
        # Automatic sync is online-only and must never inspect this path.
        del vipdoc_path
        self._interval_seconds = interval_seconds
        self._enabled = enabled
        self._clock = clock or (lambda: datetime.now(_SHANGHAI_TZ))
        self._active_job_id: str | None = None
        self._failure_streak = 0

    def _auto_sync_session(
        self,
        now: datetime,
        today: date,
        status: DataStoreStatus,
        fetch_calendar: Any,
    ) -> tuple[date | None, bool] | None:
        """判定本轮同步的截止交易日与是否只需补基准；None 表示本轮不发起。"""

        end_date: date | None = None
        if callable(fetch_calendar):
            # 当天日线只有在收盘并发布之后才算完整；之前一律本地等着，不去逐只问。
            if now.time() < MARKET_SESSION_PUBLISHED_TIME:
                return None
            end_date = latest_completed_session(self._store, now=now)
            if end_date is None:
                # 日历判不出来（覆盖不够长或读失败）时按自然日照旧发起：宁可多下一轮，
                # 也不能因为判不出交易日而整天不补行情。
                logger.warning("交易日历判不出最新交易日，自动同步回退到自然日范围")
                end_date = today
        benchmark_only = False
        if end_date is not None:
            # 判据是「最近一个已发布交易日是否已经完整同步」，不是「今天有没有同步过」：
            # 早上点过一次手动同步只补了昨天的日线，不该因此压掉当晚这一轮。
            benchmark_only = session_fully_downloaded(self._store, session=end_date)
            if benchmark_only and (
                not callable(getattr(self._market_sync, "fetch_benchmark_bars", None))
                or all(
                    self._store.read_benchmark_bars(
                        spec.symbol, start_date=end_date, end_date=end_date
                    )
                    for spec in BENCHMARK_SPECS
                )
            ):
                self._note_check(today, end_date)
                logger.info(
                    "自动行情同步跳过：本地已完成日线已覆盖最近交易日 %s（核对日 %s）",
                    end_date,
                    today,
                )
                return None
        elif not auto_sync_due(status.last_online_sync_at, now=now):
            # 没有日历判据可用，只能退回自然日口径：今天同步过就不再重复发起。
            self._note_check(today, parse_iso_date(status.data_end))
            return None
        return end_date, benchmark_only

    def submit_if_due(self) -> str | None:
        """Submit one session-bounded refresh when the latest market session is missing."""

        if not self._enabled:
            return None
        self._settle_auto_job()
        if self._has_active_auto_job() or self._runner.has_active_jobs(
            ACTIVE_DATA_JOB_DESCRIPTIONS
        ):
            return None

        status = self._store.status()
        if status.instrument_count == 0:
            return None
        now = _as_shanghai(self._clock())
        today = now.date()
        fetch_calendar = getattr(self._market_sync, "fetch_trading_calendar", None)
        # 交易日历是「今天算不算一个新交易日」的唯一依据，所以该刷就刷（发布时点前后各一次），
        # 而且刻意放在 due 判定之前：任何一次手动同步都会把下面整段挡掉，绑在一起日历就能
        # 连着几天不刷新（2026-10-22 实测 market_calendar_latest_date 停在 10-16，
        # 全靠用户手点补行情）。
        refresh_calendar_when_stale(self._store, fetch_calendar, now=now)
        get_meta = getattr(self._store, "get_meta", None)
        last_check_date = get_meta("last_auto_sync_check_date") if callable(get_meta) else None
        if last_check_date == today.isoformat():
            return None
        session = self._auto_sync_session(now, today, status, fetch_calendar)
        if session is None:
            return None
        end_date, benchmark_only = session

        job_id = uuid.uuid4().hex
        self._active_job_id = job_id
        try:
            self._runner.submit_callable(
                lambda progress: self._run_sync(
                    progress, end_date=end_date, benchmark_only=benchmark_only
                ),
                description=AUTO_SYNC_DESCRIPTION,
                job_id=job_id,
                exclusive_group=MARKET_SYNC_EXCLUSIVE_GROUP,
            )
        except Exception:
            self._active_job_id = None
            self._note_failure("提交自动行情同步任务失败")
            raise
        # 发起了下载也算「今天核对过」：这一段跑完要十几分钟，期间不该再被同一个判据
        # 重新发起一次。任务失败时在 ``_settle_auto_job`` 里把这个记号清掉，退避后照旧重试。
        self._note_check(today, end_date)
        logger.info("已提交每日自动行情同步任务: %s", job_id)
        return job_id

    async def run(self, on_job_submitted: Callable[[str], None] | None = None) -> None:
        """Keep checking while the application lifespan is alive."""

        while True:
            try:
                job_id = await asyncio.to_thread(self.submit_if_due)
                if job_id is not None and on_job_submitted is not None:
                    on_job_submitted(job_id)
            except Exception:  # noqa: BLE001 - scheduler must not kill the web app
                logger.exception("每日自动行情同步调度检查失败")
            await asyncio.sleep(self.next_check_delay_seconds())

    def next_check_delay_seconds(self) -> float:
        """距离下一次调度检查该等多久。

        没有失败时就是配置的 ``interval_seconds``；连续失败按 15 → 30 → 60 → 120 分钟
        退避并封顶 2 小时，成功后由 ``_settle_auto_job`` 清零。
        """

        if self._failure_streak <= 0:
            return self._interval_seconds
        # 2.0 而不是 2：整数幂在类型上算不出确定结果，这里要的就是一个倍数。
        growth: float = 2.0 ** min(self._failure_streak, _AUTO_SYNC_BACKOFF_MAX_STEPS)
        return min(self._interval_seconds * growth, AUTO_SYNC_MAX_BACKOFF_SECONDS)

    def _settle_auto_job(self) -> None:
        """给上一轮自动任务收尾：成功把退避清零，失败进入下一档等待。"""

        if self._active_job_id is None:
            return
        state = self._runner.get(self._active_job_id)
        if state is None:
            # 任务记录已被回收，判不出成败：放开引用继续调度，退避留到下一个真实终态。
            self._active_job_id = None
            return
        if state.status in {"queued", "running"}:
            return
        self._active_job_id = None
        if state.status == "completed":
            if self._failure_streak:
                logger.info(
                    "自动行情同步恢复正常，检查间隔回到 %s 分钟",
                    round(self._interval_seconds / 60, 1),
                )
            self._failure_streak = 0
            return
        if state.status == "failed":
            self._note_failure("自动行情同步任务失败", error=state.error)
            # 失败不该占住「今天已核对」：退避结束后还要能重新发起。
            self._clear_check()
        # cancelled 是用户主动停的，不算故障，也不重试：这一天就到此为止。

    def _note_check(self, today: date, session: date | None) -> None:
        """记下这一天的核对结果；记号只服务可观测量，写不进去不能影响调度。"""

        set_meta = getattr(self._store, "set_meta", None)
        if not callable(set_meta):
            return
        try:
            set_meta("last_auto_sync_check_date", today.isoformat())
            set_meta(
                "last_auto_sync_check_session", session.isoformat() if session is not None else ""
            )
        except Exception:  # noqa: BLE001 - 可观测性失败不参与调度决策
            logger.exception("写入自动行情同步核对记号失败")

    def _clear_check(self) -> None:
        set_meta = getattr(self._store, "set_meta", None)
        if not callable(set_meta):
            return
        try:
            set_meta("last_auto_sync_check_date", "")
        except Exception:  # noqa: BLE001 - 同上
            logger.exception("清除自动行情同步核对记号失败")

    def _note_failure(self, reason: str, *, error: str | None = None) -> None:
        self._failure_streak += 1
        logger.warning(
            "%s（连续 %s 次），%s 分钟后再检查调度：%s",
            reason,
            self._failure_streak,
            round(self.next_check_delay_seconds() / 60, 1),
            error or "无错误详情",
        )

    def _drop_indicator_cache(self) -> None:
        for cache in self._indicator_caches:
            try:
                cache.clear_memory()
            except Exception:  # noqa: BLE001 - cache is derived; never fail the sync
                logger.exception("自动行情同步后清理指标缓存失败")

    def _has_active_auto_job(self) -> bool:
        if self._active_job_id is None:
            return False
        state = self._runner.get(self._active_job_id)
        return bool(state is not None and state.status in {"queued", "running"})

    def _run_sync(
        self,
        progress: ProgressReporter,
        *,
        end_date: date | None = None,
        benchmark_only: bool = False,
    ) -> dict[str, object]:
        job_id = self._active_job_id or ""

        def abort_check() -> bool:
            return bool(job_id) and self._runner.is_cancel_requested(job_id)

        if benchmark_only:
            if abort_check():
                raise TaskCancelledError("行情同步已取消")
            return {"benchmark": self._sync_benchmark(end_date)}

        try:
            result = call_market_sync(
                self._market_sync,
                MarketSyncConfig(
                    universe="all",
                    provider="eastmoney",
                    end_date=end_date,
                    prefer_store_targets=False,
                    refresh_names=False,
                ),
                progress,
                detail_callback=lambda detail: report_progress_detail(progress, detail),
                abort_check=abort_check,
            )
            if abort_check():
                raise MarketDataCancelledError("行情同步已取消")
        except MarketDataCancelledError as exc:
            raise TaskCancelledError(str(exc)) from exc
        payload = result.to_dict() if isinstance(result, MarketSyncReport) else dict(result)
        if abort_check():
            raise TaskCancelledError("行情同步已取消")
        if callable(getattr(self._market_sync, "fetch_benchmark_bars", None)):
            payload["benchmark"] = self._sync_benchmark(end_date)
        # 行情已经写进库了，进程内的指标缓存和标的版本号副本必须一起丢掉，
        # 否则「日期不变、数值变了」的重写会继续命中旧条目——自动同步每天都
        # 可能触发这种重写。必须在预计算之前做：预计算也会读版本号。
        self._drop_indicator_cache()
        try:
            store_status = self._store.status()
            if should_defer_precompute(store_status.bar_count):
                payload["indicator_precompute"] = {
                    "status": "deferred",
                    "reason": "large_dataset",
                    "bar_count": store_status.bar_count,
                    "max_bars": PRECOMPUTE_MAX_BARS,
                    "message": (
                        f"行情数据量为 {store_status.bar_count:,} 根，超过指标预计算上限 "
                        f"{PRECOMPUTE_MAX_BARS:,} 根，已改为按需计算"
                    ),
                }
            else:
                precomputed = self._precomputer.run(
                    vipdoc_path=".",
                    progress_callback=phased_progress_callback(
                        progress,
                        phase="precomputing",
                        done_key="precompute_done",
                        total_key="precompute_total",
                    ),
                    # 与手动同步同一套参数：增量补算 + 按行情库实际末年锚定。
                    only_changed=True,
                    end_year=stored_end_year(store_status),
                )
                payload["indicator_precompute"] = precomputed.to_dict()
        except Exception:  # noqa: BLE001 - derived cache failure must not hide a sync success
            logger.exception("自动行情同步后的指标预计算失败")
            payload["indicator_precompute"] = {
                "status": "failed",
                "message": "指标预计算未完成，后续筛选或回测会按需重建",
            }
        return payload

    def _sync_benchmark(self, end_date: date | None) -> dict[str, object]:
        return sync_benchmark(
            self._store, self._market_sync, now=_as_shanghai(self._clock()), end_date=end_date
        )


def _as_shanghai(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=_SHANGHAI_TZ)
    return value.astimezone(_SHANGHAI_TZ)


__all__ = [
    "AUTO_SYNC_DESCRIPTION",
    "HEALTH_CHECK_DESCRIPTION",
    "HEALTH_REPAIR_DESCRIPTION",
    "FULL_REFRESH_DESCRIPTION",
    "MARKET_SYNC_JOB_DESCRIPTIONS",
    "MARKET_SYNC_EXCLUSIVE_GROUP",
    "DEFAULT_AUTO_SYNC_INTERVAL_SECONDS",
    "AUTO_SYNC_MAX_BACKOFF_SECONDS",
    "AutomaticMarketSyncScheduler",
    "auto_sync_due",
]
