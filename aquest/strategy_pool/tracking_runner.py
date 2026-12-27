"""Independent pool account refresh channel sharing the research process budget."""

from __future__ import annotations

import json
import logging
import time
import zlib
from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from aquest.indicators.cache import IndicatorCache
from aquest.market_data.adapter import StoreMarketDataAdapter
from aquest.market_data.store import MarketDataStore, MarketDataStoreError
from aquest.portfolio_backtest.service import PortfolioBacktestService
from aquest.screening.jobs import TaskUserError
from aquest.strategy_discovery.evaluation_budget import EvaluationWorkerBudget

from .quality import (
    benchmark_full_return,
    fresh_quality_inputs,
    research_end_from_entry,
    strategy_is_weak,
)
from .resources import get_cpu_load_average_1m as get_cpu_load_average_1m
from .tracking import account_summary, replay_account
from .tracking_run import PoolTrackingRun
from .tracking_store import ENGINE_VERSION, PoolTrackingStore, encode_snapshot

_WORKER_SERVICE: PortfolioBacktestService | None = None
logger = logging.getLogger(__name__)

#: 一次批量上报多少只跟踪快照，控制单次事务的写入量，
#: 单批快照 32 只：一只压缩块约 70 KB，一批约 2 MB 进一个写事务。批再大，一次卡顿
#: 牵连的行数就更多（退回逐只写时是一批的全量往返），批太小又会让提交次数翻倍。
SNAPSHOT_BATCH_SIZE = 32
#: 一个回放任务领多少只：整批只开一次状态库连接读检查点（全量扫描实测逐只打开
#: 0.67 秒/只），单只慢票对整轮的拖尾也只有一批的量。
REPLAY_CHUNK_SIZE = 12
#: 一次预取多少只的上一份检查点压缩块（块已压缩，一只约 0.3 MB）。
SNAPSHOT_PREFETCH = 64
#: 跟踪扫描的并发起步与爬坡：从 4 个起，每 2 秒 +1；实际并发仍受内存与 CPU 压力上限约束。
TRACKING_RAMP_INITIAL_WORKERS = 4
TRACKING_RAMP_INTERVAL_SECONDS = 2.0
#: worker 里按阶段计的耗时键，全部是「各进程之和」，用来看比例，不能和墙钟相加。
#: ``bars_s``…``finalize_s`` 这 6 项在 tracking.replay_account 里记，``weak_s``/``encode_s``
#: 是它返回之后的收尾，``decode_s`` 是回放进程解压上一份检查点（在计算计时之前）。
REPLAY_PHASE_KEYS = (
    "decode_s",
    "bars_s",
    "context_s",
    "prefix_s",
    "simulate_s",
    "summary_s",
    "finalize_s",
    "weak_s",
    "encode_s",
)
#: 日志里每个阶段键对应的中文说明（写的是这段时间**覆盖什么**，不是键名）。
REPLAY_PHASE_LABELS = {
    "decode_s": "检查点解压",
    "bars_s": "行情读取",
    "context_s": "建上下文",
    "prefix_s": "前缀校验",
    "simulate_s": "账户回放",
    "summary_s": "摘要与报告",
    "finalize_s": "存档哈希",
    "weak_s": "弱判定与版本摘要",
    "encode_s": "快照编码",
}


#: 开跑前读状态库的重试间隔：backend 每写一次快照或任务状态就独占一次状态库，读会话
#: 等满自己那套 0.1-2 秒的阶梯就会抛「状态库当前被其它进程占用」。一轮扫描半小时起，
#: 在门口多等十几秒远好过整单判死（2026-11-05 实测：开跑 20 秒内整单失败、任务重来）。
_STATE_READ_RETRY_DELAYS_SECONDS = (2.0, 5.0, 10.0)

T = TypeVar("T")


def _read_with_retry(read: Callable[[], T]) -> T:
    """状态库被占用的瞬态错误重试；用尽后把错误抛出去，别装作读到了。"""

    last: Exception | None = None
    for delay in (0.0, *_STATE_READ_RETRY_DELAYS_SECONDS):
        if delay:
            time.sleep(delay)
        try:
            return read()
        except (MarketDataStoreError, OSError) as exc:
            last = exc
    raise MarketDataStoreError("状态库连续被其它进程占用，本轮信号扫描未能开始") from last


def _initialize(database_path: str) -> None:
    global _WORKER_SERVICE
    store = MarketDataStore(database_path, read_only=True)
    adapter = StoreMarketDataAdapter(store, cache_stock_reads=True)
    _WORKER_SERVICE = PortfolioBacktestService(
        adapter=adapter,
        indicator_cache=IndicatorCache(
            store,
            max_memory_entries=64,
            persist_writes=False,
        ),
    )


def _final_summary(version: dict[str, Any], snapshot: dict[str, Any]) -> None:
    """回放后的最终摘要：账户字段、引擎版本、数据修订与弱策略起点一次算完。

    这一步原来在主进程里逐只做（全量扫描的「排队/IPC」一大半就是它），现在跟回放
    一起在 worker 里并行。
    """

    boundary = (
        version.get("launch_data_date")
        or datetime.fromisoformat(version["created_at"])
        .astimezone(ZoneInfo("Asia/Shanghai"))
        .date()
        .isoformat()
    )
    summary = {
        **snapshot["summary"],
        **account_summary(
            snapshot["checkpoint"],
            boundary,
            float(version["candidate"].get("config", {}).get("initial_cash", 1000000)),
            (snapshot.get("report") or {}).get("current_state"),
        ),
    }
    summary["engine_version"] = ENGINE_VERSION
    summary["data_revision"] = version.get("data_revision")
    previous_summary = version.get("summary")
    previous_weak_since = (
        previous_summary.get("weak_since") if isinstance(previous_summary, Mapping) else None
    )
    weak_metrics, weak_benchmark = fresh_quality_inputs(
        summary,
        version["candidate"] if isinstance(version["candidate"], Mapping) else None,
        fallback_benchmark=version.get("benchmark_return"),
        research_end=version.get("research_end"),
    )
    if strategy_is_weak(weak_metrics, weak_benchmark):
        weak_since = previous_weak_since or str(summary.get("as_of_date") or "")
        summary["weak_since"] = weak_since
        # 连续判弱按交易日数，而不是自然日差：周五判弱、下周三只有 3 个交易日，
        # 自然日却已经过了 5 天。净值行本身就是账户的交易日序列，直接数行。
        summary["weak_trading_days"] = _weak_trading_days(snapshot["checkpoint"], weak_since)
    else:
        summary["weak_since"] = None
        summary["weak_trading_days"] = None
    snapshot["summary"] = summary


def _weak_trading_days(
    checkpoint: Mapping[str, Any],
    weak_since: str | None,
) -> int | None:
    """从第一次判弱那天起，账户净值已经走过多少个交易日（含当天）。"""

    if not isinstance(weak_since, str) or not weak_since:
        return None
    equity = checkpoint.get("equity")
    if not isinstance(equity, list):
        return None
    count = sum(
        1 for row in equity if isinstance(row, Mapping) and str(row.get("date", "")) >= weak_since
    )
    return count or None


def _replay_one(
    version: dict[str, Any], previous_blob: bytes | None
) -> tuple[str, dict[str, Any], float, dict[str, float]]:
    """回放一只并压好快照：返回（压缩块, 最终摘要, 计算耗时, 阶段耗时）。

    上一份检查点由主进程整批读好、以压缩块传进来（回放进程自己开状态库会和 backend
    的写事务抢跨进程锁），这里只负责解压解析；解析失败就整段重放，不能判失败。
    解压在计时起点之前，所以单独计一份 ``decode_s``，否则这段开销谁都不认。
    """

    if _WORKER_SERVICE is None:
        raise RuntimeError("跟踪回放进程未初始化")
    adapter = _WORKER_SERVICE._adapter
    clear = getattr(adapter, "clear_thread_stock_cache", None)
    if callable(clear):
        clear()
    ref = adapter.stock_ref("", version["market"], version["code"])
    previous: dict[str, Any] | None = None
    decode_s = 0.0
    if previous_blob is not None:
        decode_started = time.monotonic()
        try:
            previous = json.loads(zlib.decompress(previous_blob))
        except (TypeError, ValueError, zlib.error) as exc:
            logger.warning("上一份跟踪检查点无法解析，本轮整段重放 %s: %s", ref.symbol, exc)
        decode_s = time.monotonic() - decode_started
    timings: dict[str, float] = {}
    started = time.monotonic()
    snapshot = replay_account(_WORKER_SERVICE, ref, version, previous, timings)
    weak_started = time.monotonic()
    _final_summary(version, snapshot)
    encode_started = time.monotonic()
    blob, summary = encode_snapshot(snapshot)
    timings["weak_s"] = encode_started - weak_started
    timings["encode_s"] = time.monotonic() - encode_started
    timings["decode_s"] = decode_s
    return blob, summary, time.monotonic() - started, timings


def _replay(
    version: dict[str, Any], previous_blob: bytes | None = None
) -> tuple[str, dict[str, Any], float, dict[str, float]]:
    """回放一只标的（单只路径/测试用）。"""

    return _replay_one(version, previous_blob)


def _replay_batch(
    versions: list[dict[str, Any]], previous_blobs: list[bytes | None]
) -> list[tuple[str, Any]]:
    """一批标的共用同一份预取的检查点块；单只失败不连累同批其它标的。"""

    outcomes: list[tuple[str, Any]] = []
    for version, previous_blob in zip(versions, previous_blobs, strict=True):
        try:
            blob, summary, compute_s, timings = _replay_one(version, previous_blob)
        except Exception as exc:  # noqa: BLE001 - 一只失败不能连累同批
            outcomes.append(("error", str(exc)[:500] or type(exc).__name__))
        else:
            outcomes.append(("ok", (blob, summary, compute_s, timings)))
    return outcomes


class PoolTrackingRunner:
    def __init__(
        self,
        store: MarketDataStore,
        budget: EvaluationWorkerBudget,
    ):
        self.store = store
        self.tracks = PoolTrackingStore(store)
        self.budget = budget

    def _instrument_names(self, versions: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
        """按跟踪版本批量取证券简称，供信号行展示。

        买入/卖出信号行是用跟踪版本字典拼的——那里面只有 market/code，没有名字，
        前端就只剩一个悬空的「·」分隔符（2026-10-08 用户报告）。名字的权威来源是
        行情库的 instruments 表，一次批量查询拿全；持仓行不需要查，它的名字跟着
        回放引擎的 checkpoint 走（引擎内部的 ref 自带名字），两条路各自都有名字
        之后三张卡片才一致。
        """

        keys = {(str(v["market"]), str(v["code"])) for v in versions}
        if not keys:
            return {}
        placeholders = ", ".join("(?, ?)" for _ in keys)
        params: list[object] = []
        for market, code in sorted(keys):
            params.extend((market, code))
        with self.store.read_session() as connection:
            rows = connection.execute(
                f"""
                SELECT market, code, name FROM instruments
                WHERE (market, code) IN ({placeholders})
                """,
                params,
            ).fetchall()
        return {(str(row[0]), str(row[1])): str(row[2] or "") for row in rows}

    def _snapshot_blobs(self, version_ids: list[str]) -> dict[str, bytes]:
        """成功读库后，缺失的检查点才允许走整段回放。"""

        if not version_ids:
            return {}
        try:
            return _read_with_retry(lambda: self.tracks.snapshot_blobs(version_ids))
        except MarketDataStoreError as exc:
            raise TaskUserError(
                "暂时无法读取策略跟踪检查点，本轮信号扫描已中止，请稍后重试"
            ) from exc

    def _data_revisions(self, keys: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """一次取本轮所有标的的数据修订号；读不到就全部回放，跳过只是优化。"""

        if not keys:
            return {}
        try:
            return self.store.data_revisions(keys)
        except Exception:  # noqa: BLE001 - 复用优化不能反过来让扫描失败
            logger.warning("无法读取行情数据修订号，本轮全部回放", exc_info=True)
            return {}

    def _entry_context(
        self, versions: list[dict[str, Any]]
    ) -> tuple[dict[tuple[str, str], float | None], dict[tuple[str, str], date | None]]:
        """按跟踪版本批量取条目的全区间基准与研究结论日期。

        基准在条目级 benchmark_json 里，与研究、信号扫描读的是同一份数据；
        ``updated_at`` 用来判断跟踪回放窗口有没有覆盖到研究结论那天（正常日更
        下总是覆盖，构造出来的短窗口夹具里不覆盖，就该退回研究口径）。
        """

        keys = {(str(v["market"]), str(v["code"])) for v in versions}
        if not keys:
            return {}, {}
        placeholders = ", ".join("(?, ?)" for _ in keys)
        params: list[object] = []
        for market, code in sorted(keys):
            params.extend((market, code))
        with self.store.state_read_session() as connection:
            rows = connection.execute(
                f"""
                SELECT market, code, benchmark_json, updated_at
                FROM strategy_pool_entries
                WHERE (market, code) IN ({placeholders})
                """,
                params,
            ).fetchall()
        returns: dict[tuple[str, str], float | None] = {}
        research_ends: dict[tuple[str, str], date | None] = {}
        for row in rows:
            try:
                benchmark = json.loads(row[2]) if row[2] else None
            except (TypeError, ValueError):
                benchmark = None
            key = (str(row[0]), str(row[1]))
            returns[key] = benchmark_full_return(
                benchmark if isinstance(benchmark, Mapping) else None
            )
            research_ends[key] = research_end_from_entry({"updated_at": row[3]})
        return returns, research_ends

    def run(
        self,
        payload: Mapping[str, Any],
        *,
        progress: Callable[..., None],
        abort_check: Callable[[], bool],
        writer: Callable[[dict[str, Any]], Any],
        batch_writer: Callable[[list[dict[str, Any]]], list[Any]] | None = None,
    ) -> dict[str, Any]:
        return PoolTrackingRun(
            self,
            payload,
            progress=progress,
            abort_check=abort_check,
            writer=writer,
            batch_writer=batch_writer,
        ).execute()
