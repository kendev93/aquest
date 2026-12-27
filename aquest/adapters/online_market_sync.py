"""Online-backed stock universe discovery and daily-bar synchronization."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import date, datetime
from threading import Lock, local
from typing import Any, cast

import pandas as pd

from aquest.errors import error_reason
from aquest.market_data.benchmark import BENCHMARK_FETCH_TIMEOUT_SECONDS, BENCHMARK_SYMBOL
from aquest.market_data.models import (
    InstrumentBoard,
    InstrumentRef,
    InstrumentType,
    MarketCode,
)
from aquest.market_data.staging import (
    ProviderStagePlan,
    StageTarget,
    StageTargetResult,
    is_throttling_error,
    latest_frame_from_rows,
    serialize_latest_rows,
)
from aquest.market_data.store import MarketDataStore
from aquest.market_data.sync_session import latest_completed_session, range_display_bound

from .baostock_catalog import BaostockCatalogError, fetch_all_securities
from .market_sync import (
    AbortCheck,
    DetailCallback,
    InstrumentDiscoveryReport,
    MarketDataCancelledError,
    MarketSyncConfig,
    MarketSyncReport,
    ProgressCallback,
    _instrument_detail,
    _report_detail,
)
from .online_market_client import OnlineMarketClient as OnlineMarketClient
from .online_market_client import _default_module
from .online_market_selection import (
    _EXISTING_SNAPSHOT_BARS,
    _clip_to_range,
    _combine_history_sources,
    _empty_selection,
    _ExistingBars,
    _fingerprint_targets,
    _first_date,
    _frame_date_range,
    _frame_provider,
    _has_new_data,
    _latest_date,
    _merge_selections,
    _normalize_online_frame,
    _online_supported_types,
    _partition_targets,
    _requested_ranges,
    _restrict_to_codes,
    _selection_from_online_list,
    _selection_from_stored,
    _sync_end_date,
    _SyncResult,
    _TargetSelection,
    _unchanged_result,
)
from .online_provider import (
    _BAOSTOCK_CATALOG_MIN_TIMEOUT,
    _DEFAULT_CATALOG_SOURCES,
    _EMPTY_COLUMNS,
    _MAX_RETRIES,
    _REQUEST_INTERVAL_SECONDS,
    _RETRY_BASE_SECONDS,
    _SHANGHAI_TZ,
    _STOCK_BOARDS,
    OnlineDataError,
    OnlineModule,
    OnlineProviderError,
    OnlineProviderUnavailable,
    OnlineTarget,
    SleepFunction,
    _as_shanghai,
    _check_cancelled,
    _fetch_instruments,
    _is_valid_no_data,
    _market_for_stock_code,
    _RateLimiter,
    _valid_empty_frame,
)
from .online_provider import (
    OnlineModuleFactory as OnlineModuleFactory,
)

logger = logging.getLogger(__name__)


class _BarWriteBuffer:
    """每个同步线程自己攒的写缓冲：攒满 ``flush_size`` 只、或线程收尾时一次写入。

    整批语句的收益随批大小走：1,104 万行的临时库上实测 200 只一批 5.4 ms/只、20 只
    9.4 ms/只、4 只 36.9 ms/只（比逐只 17.9 ms 还贵）。而 8 个线程并发到达的瞬间平均
    只有 4 只，靠合并器凑不出大批；线程内部本来就有连续的一串标的，按 32 只攒一次正好。
    代价是单只可见性从「抓完即写」变成「最多攒 32 只」，同步报表的 written_bars 在冲刷
    时回填。
    """

    def __init__(self, store: Any, *, flush_size: int = 32, provider: str = "eastmoney") -> None:
        self._store = store
        self._flush_size = flush_size
        self._provider = provider
        self._frames: list[pd.DataFrame] = []
        self.written = 0
        self.failed = 0

    def add(self, frame: pd.DataFrame) -> None:
        self._frames.append(frame)
        if len(self._frames) >= self._flush_size:
            self.flush()

    def flush(self) -> None:
        if not self._frames:
            return
        batch, self._frames[:] = self._frames[:], []
        results = None
        for attempt in (1, 2):
            try:
                results = self._store.upsert_online_bars_many(batch, provider=self._provider)
            except Exception:
                logger.exception("批量写入行情失败（第 %s 次）", attempt)
            else:
                break
        if results is None:
            # 写不进去就按失败计，别让一次库抖动把整轮同步判死。
            self.failed += len(batch)
            return
        self.written += sum(written for written, _updated in results)


@dataclass(frozen=True)
class _BatchReport:
    processed: int
    updated_files: int
    unchanged_files: int
    written_bars: int
    errors: int
    failure_reasons: Mapping[str, int]
    history_sources: Mapping[str, int]


@dataclass(frozen=True)
class _FetchedTarget:
    frame: pd.DataFrame
    retries: int
    history_source: str


class OnlineMarketSync:
    #: 每个同步线程自己的写缓冲（线程本地，避免 8 个线程互相等）。
    _bar_buffers: local
    """Synchronize SH/SZ stock data through the project-owned store contract."""

    def __init__(
        self,
        store: MarketDataStore | None = None,
        module_factory: OnlineModuleFactory | None = None,
        clock: Callable[[], datetime] | None = None,
        sleep: SleepFunction = time.sleep,
        request_interval_seconds: float = _REQUEST_INTERVAL_SECONDS,
        catalog_sources: tuple[str, ...] | None = None,
    ) -> None:
        if request_interval_seconds < 0:
            raise ValueError("在线行情请求间隔不能小于 0")
        self._store = store or MarketDataStore()
        self._module_factory = module_factory or _default_module
        self._clock = clock or (lambda: datetime.now(_SHANGHAI_TZ))
        self._sleep = sleep
        self._rate_limiter = _RateLimiter(request_interval_seconds, sleep)
        self._catalog_sources = tuple(
            catalog_sources if catalog_sources is not None else _DEFAULT_CATALOG_SOURCES
        )
        self._bar_buffers = local()

    def supports_process_staging(self) -> bool:
        """Return whether the provider can be reconstructed safely in a child process."""

        return self._module_factory is _default_module

    def fetch_trading_calendar(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float,
    ) -> tuple[date, ...]:
        """Fetch recent observed sessions from the provider's broad-market index."""

        module = self._module_factory()
        fetcher = getattr(module, "fetch_trading_calendar", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持交易日历读取")
        values = fetcher(start_date, end_date, timeout=timeout)
        dates = {
            value for value in values if isinstance(value, date) and start_date <= value <= end_date
        }
        if not dates:
            raise OnlineDataError("行情源没有返回有效交易日历")
        return tuple(sorted(dates))

    def fetch_benchmark_bars(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
    ) -> tuple[tuple[date, float], ...]:
        """Fetch the 510300 forward-adjusted benchmark series for the given window.

        腾讯优先、东财兜底，和个股通道同一顺序：东财的日线接口会间歇性断连，
        腾讯的复权日线一直可用；两条都是前复权，整段覆盖口径一致。
        """

        module = self._module_factory()
        fetchers: list[tuple[str, Callable[..., pd.DataFrame]]] = []
        tencent = getattr(module, "fetch_tencent_benchmark_history", None)
        if callable(tencent):
            fetchers.append(("Tencent", tencent))
        eastmoney = getattr(module, "fetch_benchmark_history", None)
        if callable(eastmoney):
            fetchers.append(("East Money", eastmoney))
        if not fetchers:
            raise OnlineProviderUnavailable("当前行情源不支持基准行情读取")
        errors: list[str] = []
        for source, fetcher in fetchers:
            try:
                frame = fetcher(
                    BENCHMARK_SYMBOL,
                    start_date.strftime("%Y%m%d"),
                    end_date.strftime("%Y%m%d"),
                    timeout=timeout,
                )
                rows: list[tuple[date, float]] = []
                for day, close in zip(frame["date"], frame["close"], strict=False):
                    parsed = day.date() if isinstance(day, datetime) else day
                    if not isinstance(parsed, date) or not start_date <= parsed <= end_date:
                        continue
                    rows.append((parsed, float(close)))
            except Exception as exc:  # noqa: BLE001 - 换下一个行情源重试
                errors.append(f"{source}：{exc}")
                continue
            if rows:
                return tuple(sorted(rows))
            errors.append(f"{source}：没有返回有效日线")
        raise OnlineDataError("基准行情下载失败，" + "；".join(errors))

    def _stage_covered_session(self, config: MarketSyncConfig, as_of: datetime) -> date | None:
        """本轮可以按「已有本交易日」裁剪到哪个交易日；判不出来就返回 None（不裁剪）。"""

        if config.full_history or self._store is None:
            return None
        return latest_completed_session(self._store, now=as_of)

    def prepare_stage_plan(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> ProviderStagePlan:
        """Refresh the universe and build an immutable download plan in the parent."""

        _check_cancelled(abort_check)
        as_of = self._clock()
        requested_end = _sync_end_date(config, _as_shanghai(as_of).date())
        selection, new_instruments, existing_instruments = self._prepare_targets(
            config, abort_check=abort_check
        )
        existing_by_key = self._latest_existing_bars(selection.targets)
        # 本交易日已经有已收盘日线的标的直接不进下载计划：一次分组查询给出每只标的的最后一根
        # 已收盘日线，够得上判据的一只请求都不发（以前每次点同步都要把整个范围重新下一遍，
        # 因为回看重叠段是拿来逐值对照的，而当天那一段早在上一次就对照过了）。
        # 判不出交易日时一律照旧逐只下——宁可多下一轮，不能漏下该下的那只。
        session = self._stage_covered_session(config, as_of)
        # 进度里的区间右端只收「今天确定不出日线」的那些日子；下载请求本身仍然走到今天。
        display_end = None if self._store is None else range_display_bound(self._store, now=as_of)
        completed_dates = (
            self._store.last_completed_dates()
            if session is not None and self._store is not None
            else {}
        )
        stage_targets: list[StageTarget] = []
        skipped_current = 0
        for market, code, instrument_type, board, name in selection.targets:
            key = (market, code)
            last_completed = completed_dates.get(key)
            if session is not None and last_completed is not None and last_completed >= session:
                skipped_current += 1
                continue
            snapshot = existing_by_key.get(key, _ExistingBars(pd.DataFrame()))
            stage_targets.append(
                StageTarget(
                    provider="eastmoney",
                    market=market,
                    code=code,
                    instrument_type=instrument_type,
                    board=board,
                    name=name,
                    requested_ranges=tuple(_requested_ranges(snapshot, config, requested_end)),
                    existing_first_date=snapshot.first_date,
                    existing_last_date=snapshot.last_date,
                    existing_bar_count=snapshot.bar_count,
                    existing_latest_rows=serialize_latest_rows(snapshot.latest),
                )
            )
        return ProviderStagePlan(
            provider="eastmoney",
            targets=tuple(stage_targets),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider_version=self.provider_version(),
            instrument_list_fingerprint=selection.fingerprint,
            as_of=as_of,
            covered_session=session.isoformat() if session is not None else None,
            skipped_current=skipped_current,
            range_display_end=display_end,
        )

    def fetch_stage_target(
        self,
        target: StageTarget,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> StageTargetResult:
        """Fetch one planned target without opening or modifying the main store."""

        existing = _ExistingBars(
            latest=latest_frame_from_rows(target.existing_latest_rows),
            first_date=target.existing_first_date,
            last_date=target.existing_last_date,
            bar_count=target.existing_bar_count,
        )
        fetched = self._fetch_target(
            self._module_factory(),
            cast(MarketCode, target.market),
            target.code,
            cast(InstrumentType, target.instrument_type),
            cast(InstrumentBoard, target.board),
            target.name,
            config,
            existing=existing,
            requested_ranges=target.requested_ranges,
            abort_check=abort_check,
            rate_gate=rate_gate,
        )
        if fetched.frame.empty:
            if fetched.history_source == "no_new_data":
                unchanged = _unchanged_result(
                    existing,
                    retries=fetched.retries,
                    history_source="no_new_data",
                )
                return StageTargetResult(
                    status="unchanged",
                    frame=pd.DataFrame(),
                    written_bars=0,
                    range_start=unchanged.range_start,
                    range_end=unchanged.range_end,
                    retries=unchanged.retries,
                    history_source=unchanged.history_source,
                )
            if existing.latest.empty:
                raise OnlineDataError(f"在线行情 {target.code} 没有可用日线")
            return StageTargetResult(
                status="unchanged",
                frame=pd.DataFrame(),
                range_start=(
                    target.existing_first_date.isoformat()
                    if target.existing_first_date is not None
                    else None
                ),
                range_end=(
                    target.existing_last_date.isoformat()
                    if target.existing_last_date is not None
                    else None
                ),
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        if (
            not config.full_history
            and not existing.latest.empty
            and not _has_new_data(existing.latest, fetched.frame)
        ):
            unchanged = _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
            return StageTargetResult(
                status="unchanged",
                frame=pd.DataFrame(),
                written_bars=0,
                range_start=unchanged.range_start,
                range_end=unchanged.range_end,
                retries=unchanged.retries,
                history_source=unchanged.history_source,
            )
        range_start, range_end = _frame_date_range(fetched.frame)
        return StageTargetResult(
            status="updated",
            frame=fetched.frame,
            written_bars=len(fetched.frame),
            range_start=range_start,
            range_end=range_end,
            retries=fetched.retries,
            history_source=fetched.history_source,
        )

    def provider_version(self) -> str | None:
        try:
            module = self._module_factory()
        except OnlineProviderUnavailable:
            return None
        version = getattr(module, "__version__", None)
        if isinstance(version, str) and version.strip():
            return version.strip()
        return None

    def provider_capabilities(self) -> dict[str, object]:
        try:
            version = self.provider_version()
            self._module_factory()
        except OnlineProviderUnavailable as exc:
            return {
                "provider": "eastmoney",
                "available": False,
                "version": None,
                "error": str(exc),
                "instrument_types": [],
                "boards": [],
            }
        return {
            "provider": "eastmoney",
            "available": True,
            "version": version,
            "instrument_types": ["stock"],
            "boards": sorted(_STOCK_BOARDS),
            "history_sources": [
                "tencent",
                "eastmoney",
            ],
            "fallback_policy": "Tencent（含备用域名）→ East Money",
            "adjustments": ["raw"],
            "history": "full_or_incremental",
        }

    def discover_instruments(
        self,
        config: MarketSyncConfig,
        *,
        detail_callback: DetailCallback | None = None,
    ) -> InstrumentDiscoveryReport:
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "fetching",
                "range_label": "正在刷新在线行情证券列表…",
            },
        )
        selection, new_instruments, existing_instruments = self._prepare_targets(config)
        report = InstrumentDiscoveryReport(
            total_candidates=len(selection.targets),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider="eastmoney",
            provider_version=self.provider_version(),
            instrument_list_fingerprint=selection.fingerprint,
        )
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "completed",
                "discovery_summary": report.to_dict(),
            },
        )
        return report

    def sync(
        self,
        config: MarketSyncConfig,
        progress_callback: ProgressCallback | None = None,
        *,
        detail_callback: DetailCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> MarketSyncReport:
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        selection, new_instruments, existing_instruments = self._prepare_targets(
            config, abort_check=abort_check
        )
        if abort_check is not None and abort_check():
            raise MarketDataCancelledError("行情同步已取消")
        targets = selection.targets
        total = len(targets)
        failure_reasons: Counter[str] = Counter()
        processed = 0
        updated_files = 0
        unchanged_files = 0
        written_bars = 0
        history_sources: Counter[str] = Counter()
        _report_detail(
            detail_callback,
            {
                "phase": "instrument_discovery",
                "provider": "eastmoney",
                "current_status": "completed",
                "discovery_summary": {
                    "total_candidates": total,
                    "listed_instruments": selection.listed_instruments,
                    "filtered_instruments": selection.filtered_instruments,
                    "new_instruments": new_instruments,
                    "existing_instruments": existing_instruments,
                    "target_source": selection.target_source,
                    "provider": "eastmoney",
                },
            },
        )
        if progress_callback is not None:
            progress_callback(0, total)
        if targets:
            existing_by_key = self._latest_existing_bars(targets)
            batches = _partition_targets(targets, config.sync_workers)
            progress_lock = Lock()
            progress_count = 0

            def on_target_done() -> None:
                nonlocal progress_count
                with progress_lock:
                    progress_count += 1
                    current = progress_count
                if progress_callback is not None:
                    progress_callback(current, total)

            with ThreadPoolExecutor(
                max_workers=len(batches),
                thread_name_prefix="eastmoney-sync",
            ) as executor:
                futures = {
                    executor.submit(
                        self._sync_batch,
                        batch,
                        config,
                        existing_by_key,
                        on_target_done,
                        detail_callback,
                        abort_check,
                    ): batch
                    for batch in batches
                }
                for future in as_completed(futures):
                    batch_report = future.result()
                    processed += batch_report.processed
                    updated_files += batch_report.updated_files
                    unchanged_files += batch_report.unchanged_files
                    written_bars += batch_report.written_bars
                    failure_reasons.update(batch_report.failure_reasons)
                    history_sources.update(batch_report.history_sources)
        now = self._clock().isoformat()
        self._store.set_meta("last_online_sync_at", now)
        self._store.set_meta("last_online_provider", "eastmoney")
        version = self.provider_version()
        if version is not None:
            self._store.set_meta("last_online_provider_version", version)
        return MarketSyncReport(
            total_candidates=total,
            processed=processed,
            updated_files=updated_files,
            unchanged_files=unchanged_files,
            written_bars=written_bars,
            errors=sum(failure_reasons.values()),
            failure_reasons=dict(failure_reasons),
            listed_instruments=selection.listed_instruments,
            filtered_instruments=selection.filtered_instruments,
            new_instruments=new_instruments,
            existing_instruments=existing_instruments,
            target_source=selection.target_source,
            provider="eastmoney",
            provider_version=version,
            instrument_list_fingerprint=selection.fingerprint,
            history_sources=dict(history_sources),
            execution_mode="thread_pool_direct",
            worker_count=min(config.sync_workers, total) if total else 0,
        )

    def fetch_daily_bars(
        self,
        code: str,
        *,
        market: MarketCode | None = None,
        start_date: date,
        end_date: date,
        timeout: float,
    ) -> pd.DataFrame:
        frame, _retries, _source = self._fetch_with_retries(
            self._module_factory(),
            market=market or _market_for_stock_code(code) or "SZ",
            code=code,
            start_date=start_date,
            end_date=end_date,
            timeout=timeout,
        )
        return frame

    def _prepare_targets(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[_TargetSelection, int, int]:
        _check_cancelled(abort_check)
        wanted = _online_supported_types(config)
        if not wanted:
            return _empty_selection("eastmoney_list"), 0, 0
        if config.prefer_store_targets:
            stored = self._store.list_instruments(
                market=None if config.universe == "all" else config.universe.upper(),
                instrument_types=wanted,
                boards=config.boards,
            )
            selection = _selection_from_stored(stored, instrument_types=wanted)
        else:
            selection = self._selection_from_online_catalogs(
                config, wanted, abort_check=abort_check
            )
        _check_cancelled(abort_check)
        selection = _restrict_to_codes(selection, config.codes)
        selection = replace(selection, fingerprint=_fingerprint_targets(selection.targets))
        # 只重下一部分标的时不要覆盖全量指纹：下次常规同步会误判"标的列表变了"，
        # 从而白跑一次在线证券列表发现。
        if selection.fingerprint is not None and not config.codes:
            self._store.set_meta("instrument_list_fingerprint", selection.fingerprint)
        names: dict[tuple[str, str], str | None] = {
            (market, code): name
            for market, code, _instrument_type, _board, name in selection.targets
            if name is not None
        }
        if names:
            self._store.update_instrument_names(names)
        refs = [
            InstrumentRef(
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
            )
            for market, code, instrument_type, board, name in selection.targets
        ]
        new_instruments = self._store.ensure_instruments(refs) if refs else 0
        return selection, new_instruments, max(len(refs) - new_instruments, 0)

    def _selection_from_online_catalogs(
        self,
        config: MarketSyncConfig,
        wanted: tuple[InstrumentType, ...],
        *,
        abort_check: AbortCheck | None = None,
    ) -> _TargetSelection:
        """Build the download targets from the layered catalog sources.

        East Money's quote-list endpoint (``clist``) is the part that got blocked,
        so the catalog is no longer a single-provider concern: baostock answers
        the whole SH/SZ universe in one call and leads, East Money stays as the
        fallback.  See docs/archive/datasource-survey-2026-09-20.md section VII.
        """

        _check_cancelled(abort_check)
        module = self._module_factory()
        selections: list[_TargetSelection] = []
        frame, provider = self._fetch_catalog_frame(config, abort_check=abort_check)
        _check_cancelled(abort_check)
        if frame is not None:
            # baostock hands back every SH/SZ security at once, so one frame
            # serves every requested kind; the per-kind classifier drops the rest.
            selections.extend(
                _selection_from_online_list(
                    frame,
                    config,
                    instrument_type=instrument_type,
                    provider=provider,
                )
                for instrument_type in wanted
            )
            return _merge_selections(selections, provider=provider)
        if "stock" not in wanted:
            return _merge_selections(selections)
        try:
            frame = _fetch_instruments(module, timeout=config.timeout, abort_check=abort_check)
        except OnlineProviderError as exc:
            logger.warning("在线证券目录当前不可用：%s", exc)
            stored = self._store.list_instruments(
                market=None if config.universe == "all" else config.universe.upper(),
                instrument_types=wanted,
                boards=config.boards,
            )
            selection = _selection_from_stored(stored, instrument_types=wanted)
            if not _restrict_to_codes(selection, config.codes).targets:
                raise OnlineProviderError(
                    f"在线证券目录不可用，本地也没有匹配标的，尚未开始日线下载：{exc}"
                ) from exc
            logger.warning("本次使用本地证券目录，继续同步已有标的；不发现新标的")
            return selection
        selections.append(_selection_from_online_list(frame, config, instrument_type="stock"))
        return _merge_selections(selections)

    def _fetch_catalog_frame(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[pd.DataFrame | None, str]:
        """Return the whole-universe catalog frame, or ``None`` to use East Money.

        baostock needs more headroom than a single bar request: a fresh
        interpreter, a TCP login and ~7.4k rows all land inside one timeout.
        """

        if "baostock" not in self._catalog_sources:
            return None, "eastmoney"
        _check_cancelled(abort_check)
        timeout = max(float(config.timeout), _BAOSTOCK_CATALOG_MIN_TIMEOUT)
        try:
            frame = fetch_all_securities(timeout=timeout)
        except (BaostockCatalogError, OnlineDataError) as exc:
            _check_cancelled(abort_check)
            self._warn_catalog_unavailable(exc)
            return None, "eastmoney"
        _check_cancelled(abort_check)
        if frame.empty:
            self._warn_catalog_unavailable(None)
            return None, "eastmoney"
        return frame, "baostock"

    @staticmethod
    def _warn_catalog_unavailable(detail: BaseException | None) -> None:
        """记录目录降级及其对新标的发现的影响。"""

        reason = f"（原因：{detail}）" if detail is not None else ""
        logger.warning(
            "证券目录源 baostock 不可用%s，已退回东方财富目录接口；"
            "若东方财富目录也不可用，本次同步可能拿不到新标的。",
            reason,
        )

    def _latest_existing_bars(
        self,
        targets: list[OnlineTarget],
    ) -> dict[tuple[str, str], _ExistingBars]:
        refs = [
            InstrumentRef(
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
            )
            for market, code, instrument_type, board, name in targets
        ]
        stored_by_key = {
            (ref.market, ref.code): ref
            for ref in self._store.list_instruments(
                include_missing=True,
                # Restrict to the targeted kind so a scoped run never re-reads
                # instruments it did not ask for.
                instrument_types=tuple(sorted({target[2] for target in targets})) or None,
            )
        }
        latest = self._store.read_latest_bars(
            refs, count=_EXISTING_SNAPSHOT_BARS, include_provisional=True
        )
        latest_by_key = (
            {
                (str(market), str(code)): group.reset_index(drop=True)
                for (market, code), group in latest.groupby(["market", "code"], sort=False)
            }
            if not latest.empty
            else {}
        )
        snapshots: dict[tuple[str, str], _ExistingBars] = {}
        for market, code, _instrument_type, _board, _name in targets:
            key = (market, code)
            stored = stored_by_key.get(key)
            latest_frame = latest_by_key.get(key, pd.DataFrame())
            snapshots[key] = _ExistingBars(
                latest=latest_frame,
                first_date=(stored.first_date if stored is not None else None)
                or _first_date(latest_frame),
                last_date=(stored.last_date if stored is not None else None)
                or _latest_date(latest_frame),
                bar_count=(stored.bar_count if stored is not None else None) or len(latest_frame),
            )
        return snapshots

    def _sync_batch(
        self,
        batch: list[OnlineTarget],
        config: MarketSyncConfig,
        existing_by_key: Mapping[tuple[str, str], _ExistingBars],
        target_done: Callable[[], None],
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> _BatchReport:
        failure_reasons: Counter[str] = Counter()
        processed = 0
        updated_files = 0
        unchanged_files = 0
        written_bars = 0
        history_sources: Counter[str] = Counter()
        module = self._module_factory()
        buffer = _BarWriteBuffer(self._store)
        self._bar_buffers.buffer = buffer
        for market, code, instrument_type, board, name in batch:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            _report_detail(
                detail_callback,
                _instrument_detail(
                    market,
                    code,
                    name,
                    status="fetching",
                    range_label=(
                        "正在补齐缺失历史日线…" if config.full_history else "正在读取最新日线…"
                    ),
                )
                | {"provider": "eastmoney", "retry": 0},
            )
            try:
                sync_result = self._sync_one(
                    module,
                    market,
                    code,
                    instrument_type,
                    board,
                    name,
                    config,
                    existing=existing_by_key.get((market, code), _ExistingBars(pd.DataFrame())),
                )
                written = sync_result.written_bars
                _report_detail(
                    detail_callback,
                    _instrument_detail(
                        market,
                        code,
                        name,
                        status="updated" if written > 0 else "unchanged",
                        bar_count=sync_result.bar_count,
                        range_start=sync_result.range_start,
                        range_end=sync_result.range_end,
                        retry=sync_result.retries,
                    )
                    | {
                        "provider": "eastmoney",
                        "bar_provider": sync_result.bar_provider,
                        "history_source": sync_result.history_source,
                    },
                )
                if written > 0:
                    updated_files += 1
                    written_bars += written
                else:
                    unchanged_files += 1
                history_sources[sync_result.history_source] += 1
            except MarketDataCancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one instrument
                reason = error_reason(exc)
                failure_reasons[reason] += 1
                _report_detail(
                    detail_callback,
                    _instrument_detail(
                        market,
                        code,
                        name,
                        status="error",
                        error=reason,
                    )
                    | {"provider": "eastmoney"},
                )
            processed += 1
            target_done()
        buffer.flush()
        self._bar_buffers.buffer = None
        written_bars += buffer.written
        if buffer.failed:
            failure_reasons["批量写入失败"] += buffer.failed
        return _BatchReport(
            processed=processed,
            updated_files=updated_files,
            unchanged_files=unchanged_files,
            written_bars=written_bars,
            errors=sum(failure_reasons.values()),
            failure_reasons=dict(failure_reasons),
            history_sources=dict(history_sources),
        )

    def _sync_one(
        self,
        module: OnlineModule,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        *,
        existing: _ExistingBars,
    ) -> _SyncResult:
        fetched = self._fetch_target(
            module,
            market,
            code,
            instrument_type,
            board,
            name,
            config,
            existing=existing,
        )
        if fetched.frame.empty:
            if fetched.history_source == "no_new_data":
                return _unchanged_result(
                    existing,
                    retries=fetched.retries,
                    history_source="no_new_data",
                )
            if existing.latest.empty:
                raise OnlineDataError(f"在线行情 {code} 没有可用日线")
            return _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        normalized = fetched.frame
        range_start, range_end = _frame_date_range(normalized)
        if (
            not config.full_history
            and not existing.latest.empty
            and not _has_new_data(existing.latest, normalized)
        ):
            return _unchanged_result(
                existing,
                retries=fetched.retries,
                history_source=fetched.history_source,
            )
        written, _updated = self._write_online(normalized)
        return _SyncResult(
            written_bars=written,
            bar_count=len(normalized),
            range_start=range_start,
            range_end=range_end,
            retries=fetched.retries,
            history_source=fetched.history_source,
            bar_provider=_frame_provider(normalized),
        )

    def _write_online(self, frame: pd.DataFrame) -> tuple[int, int]:
        """在线日线落库：同步线程里先攒进写缓冲，攒满一批再写；其他路径直接写。

        缓冲期间这里返回 (0, 0)，写入数在线程收尾冲刷时回填到批次报表里。
        """

        buffer: _BarWriteBuffer | None = getattr(self._bar_buffers, "buffer", None)
        if buffer is not None:
            buffer.add(frame)
            return (0, 0)
        return self._store.upsert_online_bars(frame)

    def _fetch_target(
        self,
        module: OnlineModule,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        *,
        existing: _ExistingBars,
        requested_ranges: Sequence[tuple[date, date]] | None = None,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> _FetchedTarget:
        ranges = list(
            requested_ranges
            if requested_ranges is not None
            else _requested_ranges(
                existing,
                config,
                _sync_end_date(config, _as_shanghai(self._clock()).date()),
            )
        )
        if not ranges:
            return _FetchedTarget(pd.DataFrame(), 0, "already_complete")
        normalized_parts: list[pd.DataFrame] = []
        history_sources: list[str] = []
        empty_ranges: list[tuple[date, date]] = []
        valid_empty_ranges: list[tuple[date, date]] = []
        retries = 0
        for start_date, requested_end in ranges:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            frame, range_retries, history_source = self._fetch_with_retries(
                module,
                market=market,
                code=code,
                start_date=start_date,
                end_date=requested_end,
                timeout=config.timeout,
                abort_check=abort_check,
                rate_gate=rate_gate,
            )
            retries += range_retries
            if frame.empty:
                if _is_valid_no_data(frame):
                    valid_empty_ranges.append((start_date, requested_end))
                    history_sources.append("no_new_data")
                else:
                    empty_ranges.append((start_date, requested_end))
                continue
            normalized = _normalize_online_frame(
                frame,
                market=market,
                code=code,
                instrument_type=instrument_type,
                board=board,
                name=name,
                now=self._clock(),
                provider=history_source,
            )
            normalized = _clip_to_range(normalized, start_date, requested_end)
            if normalized.empty:
                empty_ranges.append((start_date, requested_end))
                continue
            normalized_parts.append(normalized)
            history_sources.append(history_source)
        if not normalized_parts:
            if valid_empty_ranges and not empty_ranges:
                return _FetchedTarget(pd.DataFrame(), retries, "no_new_data")
            raise OnlineDataError(f"在线行情 {code} 没有可用日线：所有请求范围均为空")
        if empty_ranges:
            labels = ", ".join(
                f"{start.isoformat()}~{end.isoformat()}" for start, end in empty_ranges[:3]
            )
            raise OnlineDataError(
                f"在线行情 {code} 有 {len(empty_ranges)} 个请求范围没有可用日线"
                f"（{labels}）；未应用部分结果"
            )
        normalized = (
            pd.concat(normalized_parts, ignore_index=True)
            .sort_values("date", kind="stable")
            .drop_duplicates(subset=["date"], keep="last")
            .reset_index(drop=True)
        )
        return _FetchedTarget(
            normalized,
            retries,
            _combine_history_sources(history_sources),
        )

    def _fetch_with_retries(
        self,
        module: OnlineModule,
        *,
        market: MarketCode,
        code: str,
        start_date: date,
        end_date: date,
        timeout: float,
        abort_check: AbortCheck | None = None,
        rate_gate: Any | None = None,
    ) -> tuple[pd.DataFrame, int, str]:
        date_start = start_date.strftime("%Y%m%d")
        date_end = end_date.strftime("%Y%m%d")
        # Tencent leads: East Money's day-kline endpoint is only intermittently
        # reachable (measured 2026-09-20, see docs/archive/datasource-survey-2026-09-20.md
        # section II) while Tencent's stayed up across every probe and carries
        # `amount` plus full ETF history.  East Money stays as the fallback so a
        # Tencent outage does not take the channel down entirely.
        source_requests: tuple[tuple[str, str, dict[str, object]], ...] = (
            (
                "tencent",
                "fetch_tencent_daily_history",
                {
                    "market": market,
                    "code": code,
                    "start_date": date_start,
                    "end_date": date_end,
                    "timeout": timeout,
                },
            ),
            (
                "eastmoney",
                "fetch_daily_history",
                {
                    "symbol": code,
                    "start_date": date_start,
                    "end_date": date_end,
                    "timeout": timeout,
                },
            ),
        )
        errors: list[str] = []
        no_data_sources: list[str] = []
        available = False
        retries = 0
        for source_name, method_name, kwargs in source_requests:
            method = getattr(module, method_name, None)
            if not callable(method):
                continue
            available = True
            for attempt in range(_MAX_RETRIES + 1):
                if abort_check is not None and abort_check():
                    raise MarketDataCancelledError("行情同步已取消")
                if rate_gate is None:
                    self._rate_limiter.wait()
                else:
                    rate_gate.wait(source_name)
                try:
                    frame = method(**kwargs)
                    if not isinstance(frame, pd.DataFrame):
                        raise OnlineDataError(f"{source_name} 响应不是 DataFrame")
                    if rate_gate is not None:
                        rate_gate.report(success=True, provider=source_name)
                    if frame.empty:
                        if _is_valid_no_data(frame):
                            no_data_sources.append(source_name)
                        else:
                            errors.append(f"{source_name}: 空日线响应没有明确的无数据标记")
                        break
                    return frame, retries, source_name
                except OnlineDataError as exc:
                    if rate_gate is not None:
                        rate_gate.report(success=False, provider=source_name)
                    errors.append(f"{source_name}: {exc}")
                    break
                except Exception as exc:  # noqa: BLE001 - upstream errors are retriable
                    if rate_gate is not None:
                        rate_gate.report(
                            success=False,
                            throttled=is_throttling_error(exc),
                            provider=source_name,
                        )
                    errors.append(f"{source_name}: {exc}")
                    if attempt == _MAX_RETRIES:
                        break
                    retries += 1
                    self._sleep(_RETRY_BASE_SECONDS * (2**attempt))
        if not available:
            raise OnlineProviderError("在线行情未提供可用的股票日线接口")
        if errors:
            detail = "; ".join(errors[-3:])
            raise OnlineProviderError(f"在线行情获取 {code} 日线失败: {detail}")
        if no_data_sources:
            return _valid_empty_frame(_EMPTY_COLUMNS), retries, "no_new_data"
        return pd.DataFrame(), retries, "empty"


__all__ = [
    "OnlineDataError",
    "OnlineMarketClient",
    "OnlineMarketSync",
    "OnlineModule",
    "OnlineProviderError",
    "OnlineProviderUnavailable",
]
