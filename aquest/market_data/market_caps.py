"""按交易日保存的历史市值：同步、回补与最近日期读取。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

logger = logging.getLogger(__name__)

#: 东方财富估值接口最早可查日期；更早的年份没有逐日市值数据。
MARKET_CAP_HISTORY_START = date(2018, 1, 2)
MARKET_CAP_SYNC_META_KEY = "market_cap_sync_last_result"
MARKET_CAP_BACKFILL_DESCRIPTION = "历史市值回补"
MARKET_CAP_FETCH_TIMEOUT_SECONDS = 30.0
MAX_BACKFILL_WORKERS = 6
_MAX_FAILED_DATES_REPORTED = 20
_CONSECUTIVE_FAILURE_LIMIT = 5


@dataclass(frozen=True)
class MarketCapDailyRecord:
    """某只股票在某个交易日的收盘市值与股本；市值单位元，股本单位股。"""

    market: str
    code: str
    trade_date: date
    close_price: float
    total_market_cap: float
    float_market_cap: float
    total_shares: float
    float_shares: float
    source: str = "eastmoney"


class MarketCapSyncError(RuntimeError):
    """历史市值同步失败，消息可直接展示给用户。"""


class _MarketCapStore(Protocol):
    """同步流程需要的存储方法子集，便于单测用轻量替身。"""

    def get_meta(self, key: str) -> str | None: ...

    def set_meta(self, key: str, value: str) -> None: ...

    def latest_trade_date(self) -> date | None: ...

    def read_completed_trading_dates(self) -> list[date]: ...

    def read_market_cap_dates(self) -> set[date]: ...

    def latest_market_cap_date(self) -> date | None: ...

    def upsert_market_cap_daily(self, records: Sequence[MarketCapDailyRecord]) -> int: ...


def _as_records(raw: object) -> list[MarketCapDailyRecord]:
    """校验行情源返回的记录列表，拒绝混杂非市值记录的异常响应。"""

    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise MarketCapSyncError("历史市值响应格式无效")
    records: list[MarketCapDailyRecord] = []
    for item in raw:
        if not isinstance(item, MarketCapDailyRecord):
            raise MarketCapSyncError("历史市值响应包含无效记录")
        records.append(item)
    return records


def _write_sync_meta(
    store: _MarketCapStore,
    payload: dict[str, object],
    *,
    now: datetime,
) -> None:
    """把最近一次同步结果写进 data_meta，失败只记日志。"""

    try:
        store.set_meta(
            MARKET_CAP_SYNC_META_KEY,
            json.dumps({**payload, "updated_at": now.isoformat()}, ensure_ascii=False),
        )
    except Exception:  # noqa: BLE001 - 附加上报失败不影响主流程
        logger.debug("记录历史市值同步结果失败", exc_info=True)


def sync_market_cap_daily(
    store: _MarketCapStore,
    source: object,
    *,
    trade_date: date | None = None,
    now: datetime,
    timeout: float = MARKET_CAP_FETCH_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """按最新已完成交易日同步一天的全市场市值；失败不抛异常，只记录结果。

    Args:
        store: 行情库存储。
        source: 提供 ``fetch_market_cap_history`` 的在线行情服务。
        trade_date: 目标交易日；不传时取库里最新已完成日线日期，再退回今天。
        now: 当前时刻，用于写入 data_meta。
        timeout: 单次请求超时秒数。

    Returns:
        包含 ``status``（ok/empty/skipped/failed）、``trade_date`` 与行数的结果字典。
    """

    fetcher = getattr(source, "fetch_market_cap_history", None)
    if not callable(fetcher):
        return {"status": "skipped", "message": "当前行情源不支持历史市值"}
    resolved = trade_date or store.latest_trade_date() or now.date()
    if resolved < MARKET_CAP_HISTORY_START:
        return {
            "status": "skipped",
            "trade_date": resolved.isoformat(),
            "message": f"历史市值从 {MARKET_CAP_HISTORY_START.isoformat()} 起提供",
        }
    latest = store.latest_market_cap_date()
    if latest is not None and latest >= resolved:
        return {
            "status": "skipped",
            "trade_date": resolved.isoformat(),
            "latest": latest.isoformat(),
        }
    try:
        raw: object = fetcher(resolved, timeout=timeout)
        records = _as_records(raw)
        written = store.upsert_market_cap_daily(records) if records else 0
    except Exception as exc:  # noqa: BLE001 - 市值是附加数据，失败不拖垮基准同步
        message = str(exc)[:200]
        logger.warning("历史市值同步失败（%s）：%s", resolved.isoformat(), message)
        result: dict[str, object] = {
            "status": "failed",
            "trade_date": resolved.isoformat(),
            "message": message,
        }
        _write_sync_meta(store, result, now=now)
        return result
    result = {
        "status": "ok" if records else "empty",
        "trade_date": resolved.isoformat(),
        "rows": len(records),
        "written": written,
    }
    _write_sync_meta(store, result, now=now)
    return result


def _fetch_day(
    fetcher: Callable[..., object],
    trade_date: date,
    *,
    timeout: float,
    abort_check: Callable[[], bool] | None,
) -> tuple[date, list[MarketCapDailyRecord]]:
    """取单个交易日的市值并标准化成记录列表。"""

    raw: object = fetcher(trade_date, timeout=timeout, abort_check=abort_check)
    return trade_date, _as_records(raw)


def backfill_market_cap_history(
    store: _MarketCapStore,
    source: object,
    *,
    start_date: date = MARKET_CAP_HISTORY_START,
    end_date: date | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    abort_check: Callable[[], bool] | None = None,
    max_workers: int = MAX_BACKFILL_WORKERS,
    timeout: float = MARKET_CAP_FETCH_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> dict[str, object]:
    """回补本地已完成交易日里缺失的历史市值，支持中断后继续。

    已存在于 ``market_cap_daily`` 的交易日会直接跳过；并发抓取但只在主线程
    写库，任何失败日期都会保留在结果里，重新运行即可补齐。连续失败达到上限
    时提前停止，避免上游故障时反复请求。

    Args:
        store: 行情库存储。
        source: 提供 ``fetch_market_cap_history`` 的在线行情服务。
        start_date: 回补起点，默认接口最早覆盖日期。
        end_date: 回补终点；不传时取库里最新已完成日线日期。
        progress_callback: ``(已完成, 总数)`` 进度回调。
        abort_check: 返回 True 时停止领取新任务。
        max_workers: 并发抓取交易日数。
        timeout: 单次请求超时秒数。
        now: 当前时刻，用于记录同步结果。

    Returns:
        包含 ``status``、覆盖区间、抓取/跳过天数、写入行数与失败日期的结果。

    Raises:
        MarketCapSyncError: 行情源不支持历史市值，或首次回补全部失败。
    """

    fetcher = getattr(source, "fetch_market_cap_history", None)
    if not callable(fetcher):
        raise MarketCapSyncError("当前行情源不支持历史市值")
    clock = now or datetime.now()
    resolved_end = end_date or store.latest_trade_date() or clock.date()
    sessions = [
        day for day in store.read_completed_trading_dates() if start_date <= day <= resolved_end
    ]
    existing = store.read_market_cap_dates()
    missing = [day for day in sessions if day not in existing]
    skipped = len(sessions) - len(missing)
    base: dict[str, object] = {
        "start": start_date.isoformat(),
        "end": resolved_end.isoformat(),
        "dates_total": len(sessions),
        "dates_skipped": skipped,
        "dates_fetched": 0,
        "rows": 0,
        "errors": 0,
        "failed_dates": [],
    }
    if progress_callback is not None:
        progress_callback(0, len(missing) or 1)
    if not missing:
        if progress_callback is not None:
            progress_callback(1, 1)
        return {**base, "status": "ok"}

    workers = max(1, min(max_workers, len(missing)))
    processed = 0
    fetched = 0
    rows_written = 0
    failed: list[date] = []
    first_error = ""
    consecutive_failures = 0
    stopped_on_failure = False
    cancelled = False
    iterator = iter(missing)

    def submit_next(
        executor: ThreadPoolExecutor,
        pending: dict[Future[tuple[date, list[MarketCapDailyRecord]]], date],
    ) -> None:
        while len(pending) < workers:
            try:
                day = next(iterator)
            except StopIteration:
                return
            future = executor.submit(
                _fetch_day,
                fetcher,
                day,
                timeout=timeout,
                abort_check=abort_check,
            )
            pending[future] = day

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="market-cap") as executor:
        pending: dict[Future[tuple[date, list[MarketCapDailyRecord]]], date] = {}
        submit_next(executor, pending)
        while pending:
            if abort_check is not None and abort_check():
                cancelled = True
                break
            done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                day = pending.pop(future)
                processed += 1
                try:
                    _, records = future.result()
                    if not records:
                        raise MarketCapSyncError("已完成交易日没有返回有效市值")
                except Exception as exc:  # noqa: BLE001 - 单日失败可重试
                    failed.append(day)
                    consecutive_failures += 1
                    first_error = first_error or str(exc)[:200]
                    if consecutive_failures >= _CONSECUTIVE_FAILURE_LIMIT:
                        stopped_on_failure = True
                else:
                    consecutive_failures = 0
                    if records:
                        rows_written += store.upsert_market_cap_daily(records)
                        fetched += 1
                if progress_callback is not None:
                    progress_callback(processed, len(missing))
            if stopped_on_failure or cancelled:
                break
            submit_next(executor, pending)

    status = "cancelled" if cancelled else "ok"
    if stopped_on_failure or (fetched == 0 and failed and not cancelled):
        status = "failed"
    elif failed and not cancelled:
        status = "partial"
    summary: dict[str, object] = {
        **base,
        "status": status,
        "dates_fetched": fetched,
        "rows": rows_written,
        "errors": len(failed),
        "failed_dates": [day.isoformat() for day in failed[:_MAX_FAILED_DATES_REPORTED]],
    }
    if first_error:
        summary["message"] = first_error
    _write_sync_meta(store, summary, now=clock)
    if status == "failed":
        raise MarketCapSyncError(f"历史市值回补失败：{first_error or '上游没有返回有效数据'}")
    return summary


__all__ = [
    "MARKET_CAP_BACKFILL_DESCRIPTION",
    "MARKET_CAP_FETCH_TIMEOUT_SECONDS",
    "MARKET_CAP_HISTORY_START",
    "MARKET_CAP_SYNC_META_KEY",
    "MAX_BACKFILL_WORKERS",
    "MarketCapDailyRecord",
    "MarketCapSyncError",
    "backfill_market_cap_history",
    "sync_market_cap_daily",
]
