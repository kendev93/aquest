"""Market data sync orchestration for online providers."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from aquest.market_data.benchmark import BENCHMARK_FETCH_TIMEOUT_SECONDS, BENCHMARK_SYMBOL
from aquest.market_data.market_caps import MARKET_CAP_FETCH_TIMEOUT_SECONDS, MarketCapDailyRecord
from aquest.market_data.staging import (
    STAGE_DIRECTORY_NAME,
    STAGE_WORKERS,
)
from aquest.market_data.store import MarketDataStore

from .market_data_sync_staged import _MarketDataSyncStagedMixin
from .market_data_sync_support import (
    _EASTMONEY_STOCK_BOARDS as _EASTMONEY_STOCK_BOARDS,
)
from .market_data_sync_support import (
    _EASTMONEY_SUPPORTED_BOARDS as _EASTMONEY_SUPPORTED_BOARDS,
)
from .market_data_sync_support import (
    _EASTMONEY_SUPPORTED_TYPES as _EASTMONEY_SUPPORTED_TYPES,
)
from .market_data_sync_support import (
    ProviderSyncService as ProviderSyncService,
)
from .market_data_sync_support import (
    _as_float as _as_float,
)
from .market_data_sync_support import (
    _as_int as _as_int,
)
from .market_data_sync_support import (
    _as_string_tuple as _as_string_tuple,
)
from .market_data_sync_support import (
    _call_provider_sync as _call_provider_sync,
)
from .market_data_sync_support import (
    _can_process_stage as _can_process_stage,
)
from .market_data_sync_support import (
    _coerce_discovery_report as _coerce_discovery_report,
)
from .market_data_sync_support import (
    _coerce_sync_report as _coerce_sync_report,
)
from .market_data_sync_support import (
    _combine_discovery_reports as _combine_discovery_reports,
)
from .market_data_sync_support import (
    _combine_stage_worker_results as _combine_stage_worker_results,
)
from .market_data_sync_support import (
    _combine_sync_reports as _combine_sync_reports,
)
from .market_data_sync_support import (
    _drain_stage_events as _drain_stage_events,
)
from .market_data_sync_support import (
    _eastmoney_boards as _eastmoney_boards,
)
from .market_data_sync_support import (
    _eastmoney_types as _eastmoney_types,
)
from .market_data_sync_support import (
    _known_store_total as _known_store_total,
)
from .market_data_sync_support import (
    _provider_capabilities as _provider_capabilities,
)
from .market_data_sync_support import (
    _provider_detail_callback as _provider_detail_callback,
)
from .market_data_sync_support import (
    _report_stage_detail as _report_stage_detail,
)
from .market_data_sync_support import (
    _store_target_count as _store_target_count,
)
from .market_data_sync_support import (
    _validate_eastmoney_scope as _validate_eastmoney_scope,
)
from .market_data_sync_support import (
    cast_provider as cast_provider,
)
from .market_sync import (
    AbortCheck,
    DetailCallback,
    InstrumentDiscoveryReport,
    MarketDataCancelledError,
    MarketSyncConfig,
    MarketSyncReport,
    ProgressCallback,
)
from .online_market_sync import (
    OnlineMarketSync,
    OnlineModuleFactory,
    OnlineProviderError,
    OnlineProviderUnavailable,
)


class MarketDataSync(_MarketDataSyncStagedMixin):
    """Route the default Online flow (East Money is the only provider)."""

    def __init__(
        self,
        store: MarketDataStore | None = None,
        *,
        eastmoney_sync: ProviderSyncService | None = None,
        eastmoney_module_factory: OnlineModuleFactory | None = None,
    ) -> None:
        selected_store = store or MarketDataStore()
        self._eastmoney_sync = eastmoney_sync or OnlineMarketSync(
            store=selected_store,
            module_factory=eastmoney_module_factory,
        )
        self._store = selected_store

    def fetch_trading_calendar(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float = 10.0,
    ) -> tuple[date, ...]:
        fetcher = getattr(self._eastmoney_sync, "fetch_trading_calendar", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持交易日历读取")
        return tuple(fetcher(start_date, end_date, timeout=timeout))

    def fetch_benchmark_bars(
        self,
        start_date: date,
        end_date: date,
        *,
        timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
        symbol: str = BENCHMARK_SYMBOL,
    ) -> tuple[tuple[date, float], ...]:
        fetcher = getattr(self._eastmoney_sync, "fetch_benchmark_bars", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持基准行情读取")
        return tuple(fetcher(start_date, end_date, timeout=timeout, symbol=symbol))

    def fetch_market_cap_history(
        self,
        trade_date: date,
        *,
        timeout: float = MARKET_CAP_FETCH_TIMEOUT_SECONDS,
        abort_check: AbortCheck | None = None,
    ) -> list[MarketCapDailyRecord]:
        fetcher = getattr(self._eastmoney_sync, "fetch_market_cap_history", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持历史市值")
        return list(fetcher(trade_date, timeout=timeout, abort_check=abort_check))

    def discover_instruments(
        self,
        config: MarketSyncConfig,
        *,
        detail_callback: DetailCallback | None = None,
    ) -> InstrumentDiscoveryReport:
        reports: list[InstrumentDiscoveryReport] = []
        for provider, provider_config, service in self._plans(config):
            reports.append(
                _coerce_discovery_report(
                    service.discover_instruments(
                        provider_config,
                        detail_callback=_provider_detail_callback(detail_callback, provider),
                    ),
                    provider,
                )
            )
        return _combine_discovery_reports(reports)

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
        plans = self._plans(config)
        if _can_process_stage(plans):
            return self._sync_staged(
                plans,
                progress_callback=progress_callback,
                detail_callback=detail_callback,
                abort_check=abort_check,
            )
        if config.replace_history:
            raise OnlineProviderError("行情重刷需要支持暂存合并的在线数据源。")
        return self._sync_direct(
            plans,
            config=config,
            progress_callback=progress_callback,
            detail_callback=detail_callback,
            abort_check=abort_check,
        )

    def _sync_direct(
        self,
        plans: list[tuple[str, MarketSyncConfig, ProviderSyncService]],
        *,
        config: MarketSyncConfig,
        progress_callback: ProgressCallback | None,
        detail_callback: DetailCallback | None,
        abort_check: AbortCheck | None,
    ) -> MarketSyncReport:
        reports: list[MarketSyncReport] = []
        offset = 0
        known_total = _known_store_total(self._store, config, plans)
        for provider, provider_config, service in plans:
            if abort_check is not None and abort_check():
                raise MarketDataCancelledError("行情同步已取消")
            sub_total = _store_target_count(self._store, provider_config)

            def on_progress(current: int, total: int, *, base: int = offset) -> None:
                if progress_callback is None:
                    return
                if known_total is not None:
                    progress_callback(base + current, known_total)
                else:
                    progress_callback(current, total)

            reports.append(
                _coerce_sync_report(
                    _call_provider_sync(
                        service,
                        provider_config,
                        on_progress if progress_callback is not None else None,
                        detail_callback=_provider_detail_callback(detail_callback, provider),
                        abort_check=abort_check,
                    ),
                    provider,
                )
            )
            offset += sub_total if sub_total is not None else reports[-1].total_candidates
        combined = _combine_sync_reports(reports)
        self._store.set_meta("last_online_provider", combined.provider)
        if combined.provider_version is not None:
            self._store.set_meta("last_online_provider_version", combined.provider_version)
        if combined.instrument_list_fingerprint is not None:
            self._store.set_meta(
                "instrument_list_fingerprint",
                combined.instrument_list_fingerprint,
            )
        return combined

    def provider_capabilities(self) -> dict[str, object]:
        eastmoney_capabilities = _provider_capabilities(self._eastmoney_sync)
        try:
            instrument_count = self._store.status().instrument_count
        except Exception:  # noqa: BLE001 - capability reporting must survive an unavailable store
            instrument_count = 0
        try:
            last_online_provider = self._store.get_meta("last_online_provider")
            last_online_provider_version = self._store.get_meta("last_online_provider_version")
            instrument_list_fingerprint = self._store.get_meta("instrument_list_fingerprint")
        except Exception:  # noqa: BLE001 - metadata is informational
            last_online_provider = None
            last_online_provider_version = None
            instrument_list_fingerprint = None
        return {
            "default_provider": "eastmoney",
            "instrument_count": instrument_count,
            "last_online_provider": last_online_provider,
            "last_online_provider_version": last_online_provider_version,
            "instrument_list_fingerprint": instrument_list_fingerprint,
            "sync_execution": {
                "mode": "process_pool_staging",
                "worker_count": STAGE_WORKERS,
                "staging_directory": STAGE_DIRECTORY_NAME,
            },
            "providers": {
                "eastmoney": eastmoney_capabilities,
            },
        }

    def _plans(
        self,
        config: MarketSyncConfig,
    ) -> list[tuple[str, MarketSyncConfig, ProviderSyncService]]:
        _validate_eastmoney_scope(config)
        eastmoney_types = _eastmoney_types(config)
        if not eastmoney_types:
            raise OnlineProviderError("在线同步当前只支持沪市主板、科创板和创业板股票。")
        return [
            (
                "eastmoney",
                replace(
                    config,
                    provider="eastmoney",
                    instrument_types=eastmoney_types,
                    boards=_eastmoney_boards(config),
                ),
                self._eastmoney_sync,
            )
        ]


__all__ = ["MarketDataSync", "ProviderSyncService"]
