"""Report coercion, provider planning and staging helper functions for market sync."""

from __future__ import annotations

import queue
from collections import Counter
from collections.abc import Mapping
from typing import Any, Protocol

from aquest.market_data.models import (
    InstrumentBoard,
    InstrumentType,
    ResolvedMarketDataProvider,
)
from aquest.market_data.staging import StageWorkerResult
from aquest.market_data.store import MarketDataStore
from aquest.market_data.sync_call import supports_abort_check

from .market_sync import (
    AbortCheck,
    DetailCallback,
    InstrumentDiscoveryReport,
    MarketSyncConfig,
    MarketSyncReport,
    ProgressCallback,
)
from .online_market_sync import OnlineProviderError

_EASTMONEY_STOCK_BOARDS = frozenset({"main", "star", "chinext"})
# 本系统只研究股票。基金（含 ETF）与指数既不在同步范围内也不进候选池：ETF 跟踪
# 同一指数会产生大量共线标的，指数本身不可交易。
_EASTMONEY_SUPPORTED_BOARDS = _EASTMONEY_STOCK_BOARDS
_EASTMONEY_SUPPORTED_TYPES = frozenset({"stock"})


class ProviderSyncService(Protocol):
    def discover_instruments(
        self,
        config: MarketSyncConfig,
        *,
        detail_callback: DetailCallback | None = None,
    ) -> InstrumentDiscoveryReport: ...

    def sync(
        self,
        config: MarketSyncConfig,
        progress_callback: ProgressCallback | None = None,
        *,
        detail_callback: DetailCallback | None = None,
        abort_check: AbortCheck | None = None,
    ) -> MarketSyncReport: ...


def _provider_detail_callback(
    callback: DetailCallback | None,
    provider: str,
) -> DetailCallback | None:
    if callback is None:
        return None

    def report(detail: Mapping[str, object]) -> None:
        callback({**detail, "provider": provider})

    return report


def _can_process_stage(
    plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
) -> bool:
    if not plans:
        return False
    for _provider, _config, service in plans:
        capability = getattr(service, "supports_process_staging", None)
        if not callable(capability) or not bool(capability()):
            return False
        if not callable(getattr(service, "prepare_stage_plan", None)):
            return False
    return True


def _report_stage_detail(
    callback: DetailCallback | None,
    detail: Mapping[str, object],
) -> None:
    if callback is not None:
        callback(detail)


def _drain_stage_events(
    event_queue: Any,
    *,
    downloaded: int,
    total: int,
    progress_callback: ProgressCallback | None,
    detail_callback: DetailCallback | None,
) -> int:
    while True:
        try:
            event = event_queue.get_nowait()
        except queue.Empty:
            return downloaded
        if not isinstance(event, Mapping):
            continue
        kind = event.get("kind")
        if kind == "started":
            # 这条事件只说明"轮到谁了"：上一只标的的 range_start/range_end 还留在
            # metadata 里，不清掉 UI 就会把上一只票的区间挂到当前标的名下。
            _report_stage_detail(
                detail_callback,
                {
                    "phase": "fetching",
                    "current_status": "fetching",
                    "worker_id": event.get("worker_id"),
                    "current_instrument": {
                        "market": event.get("market"),
                        "code": event.get("code"),
                        "name": event.get("name"),
                    },
                    "provider": event.get("provider"),
                    "range_label": event.get("range_label"),
                    "range_start": None,
                    "range_end": None,
                    "bar_count": None,
                    "retry": None,
                },
            )
            continue
        if kind != "finished":
            continue
        downloaded += 1
        detail = event.get("detail")
        if isinstance(detail, Mapping):
            # 子进程只知道自己的标的，父进程才是唯一知道总数的人：把真实计数并进
            # 上报，否则 UI 永远停在阶段开始时写下的 0 / 总数。
            _report_stage_detail(
                detail_callback,
                {**dict(detail), "downloaded_targets": downloaded},
            )
        if progress_callback is not None:
            progress_callback(downloaded, total)


def _combine_stage_worker_results(results: list[StageWorkerResult]) -> StageWorkerResult:
    failures: Counter[str] = Counter()
    history_sources: Counter[str] = Counter()
    for result in results:
        failures.update(result.failure_reasons)
        history_sources.update(result.history_sources)
    return StageWorkerResult(
        worker_id=-1,
        stage_path="",
        processed=sum(result.processed for result in results),
        updated_files=sum(result.updated_files for result in results),
        unchanged_files=sum(result.unchanged_files for result in results),
        staged_rows=sum(result.staged_rows for result in results),
        errors=sum(result.errors for result in results),
        failure_reasons=dict(failures),
        history_sources=dict(history_sources),
    )


def _provider_capabilities(service: ProviderSyncService) -> dict[str, object]:
    method = getattr(service, "provider_capabilities", None)
    if callable(method):
        result = method()
        if isinstance(result, dict):
            return result
    return {
        "provider": "eastmoney",
        "available": True,
        "version": None,
        "instrument_types": ["stock"],
    }


def _call_provider_sync(
    service: ProviderSyncService,
    config: MarketSyncConfig,
    progress_callback: ProgressCallback | None,
    *,
    detail_callback: DetailCallback | None,
    abort_check: AbortCheck | None,
) -> MarketSyncReport | Mapping[str, object]:
    if abort_check is not None and supports_abort_check(service.sync):
        return service.sync(
            config,
            progress_callback,
            detail_callback=detail_callback,
            abort_check=abort_check,
        )
    return service.sync(config, progress_callback, detail_callback=detail_callback)


def _eastmoney_types(config: MarketSyncConfig) -> tuple[InstrumentType, ...] | None:
    """Instrument kinds the East Money channel can serve for this request.

    An unspecified request keeps resolving to stocks only: silently pulling the
    whole ETF catalog into every "sync everything" run would multiply the
    download volume for users who never asked for funds.
    """

    if config.instrument_types is None:
        return ("stock",)
    supported = tuple(
        value for value in config.instrument_types if value in _EASTMONEY_SUPPORTED_TYPES
    )
    return supported or None


def _validate_eastmoney_scope(config: MarketSyncConfig) -> None:
    unsupported_types = set(config.instrument_types or ()) - _EASTMONEY_SUPPORTED_TYPES
    unsupported_boards = set(config.boards or ()) - _EASTMONEY_SUPPORTED_BOARDS
    if unsupported_types or unsupported_boards:
        unsupported = sorted({*unsupported_types, *unsupported_boards})
        raise OnlineProviderError(
            "在线同步当前仅支持主板、科创板、创业板股票；"
            f"当前范围包含不支持的品种/板块: {', '.join(unsupported)}。"
        )
    # Both sides can be legal on their own and still describe nothing: 基金 +
    # 主板 used to pass both set checks, then resolved to zero targets and made
    # the job report success with no explanation. Reject the empty intersection.
    selected_types = set(config.instrument_types or ())
    selected_boards = set(config.boards or ())
    if selected_types and selected_boards:
        reachable: set[str] = set(_EASTMONEY_STOCK_BOARDS)
        if not reachable & selected_boards:
            raise OnlineProviderError(
                "所选品种与板块没有交集，不会命中任何标的："
                f"品种 {', '.join(sorted(selected_types))} 只能落在 "
                f"{', '.join(sorted(reachable))} 板块，而当前选的是 "
                f"{', '.join(sorted(selected_boards))}。"
            )


def _eastmoney_boards(config: MarketSyncConfig) -> tuple[InstrumentBoard, ...] | None:
    if config.boards is None:
        return None
    selected = tuple(value for value in config.boards if value in _EASTMONEY_SUPPORTED_BOARDS)
    return selected or None


def _store_target_count(
    store: MarketDataStore,
    config: MarketSyncConfig,
) -> int | None:
    if not config.prefer_store_targets:
        return None
    return len(
        store.list_instruments(
            market=None if config.universe == "all" else config.universe.upper(),
            instrument_types=config.instrument_types,
            boards=config.boards,
        )
    )


def _known_store_total(
    store: MarketDataStore,
    config: MarketSyncConfig,
    plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
) -> int | None:
    if not config.prefer_store_targets:
        return None
    return sum(_store_target_count(store, provider_config) or 0 for _, provider_config, _ in plans)


def _combine_discovery_reports(
    reports: list[InstrumentDiscoveryReport],
) -> InstrumentDiscoveryReport:
    if not reports:
        return InstrumentDiscoveryReport(
            total_candidates=0,
            listed_instruments=0,
            filtered_instruments=0,
            new_instruments=0,
            existing_instruments=0,
            target_source="none",
            provider="mixed",
        )
    providers = {report.provider for report in reports}
    provider: str = next(iter(providers)) if len(providers) == 1 else "mixed"
    provider_versions = {report.provider_version for report in reports if report.provider_version}
    fingerprints = {
        report.instrument_list_fingerprint
        for report in reports
        if report.instrument_list_fingerprint
    }
    return InstrumentDiscoveryReport(
        total_candidates=sum(report.total_candidates for report in reports),
        listed_instruments=sum(report.listed_instruments for report in reports),
        filtered_instruments=sum(report.filtered_instruments for report in reports),
        new_instruments=sum(report.new_instruments for report in reports),
        existing_instruments=sum(report.existing_instruments for report in reports),
        target_source="+".join(report.target_source for report in reports),
        provider=cast_provider(provider),
        provider_reports=tuple(report.to_dict() for report in reports),
        provider_version=(next(iter(provider_versions)) if len(provider_versions) == 1 else None),
        instrument_list_fingerprint=(next(iter(fingerprints)) if len(fingerprints) == 1 else None),
    )


def _coerce_discovery_report(
    value: InstrumentDiscoveryReport | Mapping[str, object],
    provider: str,
) -> InstrumentDiscoveryReport:
    if isinstance(value, InstrumentDiscoveryReport):
        return value
    return InstrumentDiscoveryReport(
        total_candidates=_as_int(value.get("total_candidates")),
        listed_instruments=_as_int(value.get("listed_instruments")),
        filtered_instruments=_as_int(value.get("filtered_instruments")),
        new_instruments=_as_int(value.get("new_instruments")),
        existing_instruments=_as_int(value.get("existing_instruments")),
        target_source=str(value.get("target_source") or f"{provider}_unknown"),
        provider=cast_provider(str(value.get("provider") or provider)),
    )


def _combine_sync_reports(reports: list[MarketSyncReport]) -> MarketSyncReport:
    if not reports:
        return MarketSyncReport(
            total_candidates=0,
            processed=0,
            updated_files=0,
            unchanged_files=0,
            written_bars=0,
            errors=0,
            failure_reasons={},
            target_source="none",
            provider="mixed",
        )
    reasons: Counter[str] = Counter()
    history_sources: Counter[str] = Counter()
    for report in reports:
        reasons.update(report.failure_reasons)
        history_sources.update(report.history_sources)
    providers = {report.provider for report in reports}
    provider: str = next(iter(providers)) if len(providers) == 1 else "mixed"
    provider_versions = {report.provider_version for report in reports if report.provider_version}
    fingerprints = {
        report.instrument_list_fingerprint
        for report in reports
        if report.instrument_list_fingerprint
    }
    execution_modes = {report.execution_mode for report in reports}
    return MarketSyncReport(
        total_candidates=sum(report.total_candidates for report in reports),
        processed=sum(report.processed for report in reports),
        updated_files=sum(report.updated_files for report in reports),
        unchanged_files=sum(report.unchanged_files for report in reports),
        written_bars=sum(report.written_bars for report in reports),
        errors=sum(report.errors for report in reports),
        failure_reasons=dict(reasons),
        listed_instruments=sum(report.listed_instruments for report in reports),
        filtered_instruments=sum(report.filtered_instruments for report in reports),
        new_instruments=sum(report.new_instruments for report in reports),
        existing_instruments=sum(report.existing_instruments for report in reports),
        target_source="+".join(report.target_source for report in reports),
        provider=cast_provider(provider),
        provider_version=(next(iter(provider_versions)) if len(provider_versions) == 1 else None),
        instrument_list_fingerprint=(next(iter(fingerprints)) if len(fingerprints) == 1 else None),
        history_sources=dict(history_sources),
        execution_mode=(next(iter(execution_modes)) if len(execution_modes) == 1 else "mixed"),
        worker_count=max((report.worker_count for report in reports), default=1),
        staged_rows=sum(report.staged_rows for report in reports),
        merged_rows=sum(report.merged_rows for report in reports),
        stage_files=tuple(file for report in reports for file in report.stage_files),
        download_seconds=sum(report.download_seconds for report in reports),
        merge_seconds=sum(report.merge_seconds for report in reports),
        cleanup_seconds=sum(report.cleanup_seconds for report in reports),
        rate_limit_events=sum(report.rate_limit_events for report in reports),
        rate_limit_backoffs=sum(report.rate_limit_backoffs for report in reports),
    )


def _coerce_sync_report(
    value: MarketSyncReport | Mapping[str, object],
    provider: str,
) -> MarketSyncReport:
    if isinstance(value, MarketSyncReport):
        return value
    raw_reasons = value.get("failure_reasons")
    reasons = (
        {str(key): _as_int(item) for key, item in raw_reasons.items()}
        if isinstance(raw_reasons, Mapping)
        else {}
    )
    raw_history_sources = value.get("history_sources")
    history_sources = (
        {str(key): _as_int(item) for key, item in raw_history_sources.items()}
        if isinstance(raw_history_sources, Mapping)
        else {}
    )
    return MarketSyncReport(
        total_candidates=_as_int(value.get("total_candidates")),
        processed=_as_int(value.get("processed")),
        updated_files=_as_int(value.get("updated_files")),
        unchanged_files=_as_int(value.get("unchanged_files")),
        written_bars=_as_int(value.get("written_bars")),
        errors=_as_int(value.get("errors")),
        failure_reasons=reasons,
        listed_instruments=_as_int(value.get("listed_instruments")),
        filtered_instruments=_as_int(value.get("filtered_instruments")),
        new_instruments=_as_int(value.get("new_instruments")),
        existing_instruments=_as_int(value.get("existing_instruments")),
        target_source=str(value.get("target_source") or f"{provider}_unknown"),
        provider=cast_provider(str(value.get("provider") or provider)),
        history_sources=history_sources,
        execution_mode=str(value.get("execution_mode") or "direct"),
        worker_count=_as_int(value.get("worker_count")) or 1,
        staged_rows=_as_int(value.get("staged_rows")),
        merged_rows=_as_int(value.get("merged_rows")),
        stage_files=_as_string_tuple(value.get("stage_files")),
        download_seconds=_as_float(value.get("download_seconds")),
        merge_seconds=_as_float(value.get("merge_seconds")),
        cleanup_seconds=_as_float(value.get("cleanup_seconds")),
        rate_limit_events=_as_int(value.get("rate_limit_events")),
        rate_limit_backoffs=_as_int(value.get("rate_limit_backoffs")),
    )


def _as_int(value: object) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if not isinstance(value, (int, float, str)):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _as_float(value: object) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    if not isinstance(value, (int, float, str)):
        return 0.0
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _as_string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str))


def cast_provider(value: str) -> ResolvedMarketDataProvider:
    # Historical metadata written by the removed legacy TDX provider maps to the
    # "mixed" catch-all so old store rows keep deserializing.
    return "eastmoney" if value == "eastmoney" else "mixed"
