"""Calendar, benchmark and daily-bar fetching for online market synchronization."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from aquest.market_data.benchmark import BENCHMARK_FETCH_TIMEOUT_SECONDS, BENCHMARK_SYMBOL
from aquest.market_data.market_caps import (
    MARKET_CAP_FETCH_TIMEOUT_SECONDS,
    MarketCapDailyRecord,
)
from aquest.market_data.models import InstrumentBoard, InstrumentType, MarketCode
from aquest.market_data.staging import is_throttling_error
from aquest.market_data.store import MarketDataStore

from .market_sync import (
    AbortCheck,
    MarketDataCancelledError,
    MarketSyncConfig,
)
from .online_market_selection import (
    _clip_to_range,
    _combine_history_sources,
    _ExistingBars,
    _normalize_online_frame,
    _requested_ranges,
    _sync_end_date,
    _TargetSelection,
)
from .online_provider import (
    _EMPTY_COLUMNS,
    _MAX_RETRIES,
    _RETRY_BASE_SECONDS,
    OnlineDataError,
    OnlineModule,
    OnlineModuleFactory,
    OnlineProviderError,
    OnlineProviderUnavailable,
    OnlineTarget,
    SleepFunction,
    _as_shanghai,
    _is_valid_no_data,
    _market_for_stock_code,
    _RateLimiter,
    _valid_empty_frame,
)


def _source_requests(
    market: MarketCode,
    code: str,
    date_start: str,
    date_end: str,
    timeout: float,
) -> tuple[tuple[str, str, dict[str, object]], ...]:
    """构造按优先级排列的数据源请求参数。"""

    # Tencent leads: East Money's day-kline endpoint is only intermittently
    # reachable (measured 2026-09-20, see docs/archive/datasource-survey-2026-09-20.md
    # section II) while Tencent's stayed up across every probe and carries
    # `amount` plus full ETF history.  East Money stays as the fallback so a
    # Tencent outage does not take the channel down entirely.
    return (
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


@dataclass(frozen=True)
class _FetchedTarget:
    frame: pd.DataFrame
    retries: int
    history_source: str


class _OnlineMarketSyncBase:
    """Shared instance attributes and cross-mixin method contracts."""

    _store: MarketDataStore
    _module_factory: OnlineModuleFactory
    _clock: Callable[[], datetime]
    _sleep: SleepFunction
    _rate_limiter: _RateLimiter
    _catalog_sources: tuple[str, ...]

    def provider_version(self) -> str | None:
        raise NotImplementedError

    def _prepare_targets(
        self,
        config: MarketSyncConfig,
        *,
        abort_check: AbortCheck | None = None,
    ) -> tuple[_TargetSelection, int, int]:
        raise NotImplementedError

    def _latest_existing_bars(
        self,
        targets: list[OnlineTarget],
    ) -> dict[tuple[str, str], _ExistingBars]:
        raise NotImplementedError

    def _fetch_target(
        self,
        module: Any,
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
        raise NotImplementedError


class _OnlineBarsMixin(_OnlineMarketSyncBase):
    """Provider-facing calendar, benchmark and daily-bar fetches."""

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
        symbol: str = BENCHMARK_SYMBOL,
    ) -> tuple[tuple[date, float], ...]:
        """Fetch the given forward-adjusted benchmark series for the given window.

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
                    symbol,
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

    def fetch_market_caps(
        self,
        *,
        timeout: float = BENCHMARK_FETCH_TIMEOUT_SECONDS,
    ) -> dict[str, float]:
        """Fetch current float market caps (亿元) keyed by market+code."""

        module = self._module_factory()
        fetcher = getattr(module, "fetch_market_caps", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持市值快照")
        symbols = [
            f"{ref.market}{ref.code}"
            for ref in self._store.list_instruments(
                instrument_types=("stock",), include_missing=False
            )
        ]
        raw = fetcher(timeout=timeout, symbols=symbols or None)
        if not isinstance(raw, Mapping):
            raise OnlineDataError("行情源返回的市值快照格式无效")
        caps: dict[str, float] = {}
        for symbol, value in raw.items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if isinstance(symbol, str) and symbol and number > 0:
                caps[symbol] = number
        if not caps:
            raise OnlineDataError("行情源没有返回有效市值快照")
        return caps

    def fetch_market_cap_history(
        self,
        trade_date: date,
        *,
        timeout: float = MARKET_CAP_FETCH_TIMEOUT_SECONDS,
        abort_check: AbortCheck | None = None,
    ) -> list[MarketCapDailyRecord]:
        """拉取指定交易日全市场历史市值记录。"""

        module = self._module_factory()
        fetcher = getattr(module, "fetch_market_cap_history", None)
        if not callable(fetcher):
            raise OnlineProviderUnavailable("当前行情源不支持历史市值")
        raw: object = fetcher(trade_date, timeout=timeout, abort_check=abort_check)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            raise OnlineDataError("行情源返回的历史市值格式无效")
        records: list[MarketCapDailyRecord] = []
        for item in raw:
            if not isinstance(item, MarketCapDailyRecord):
                raise OnlineDataError("行情源返回的历史市值包含无效记录")
            records.append(item)
        return records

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

    def _fetch_range_parts(
        self,
        module: OnlineModule,
        ranges: Sequence[tuple[date, date]],
        *,
        market: MarketCode,
        code: str,
        instrument_type: InstrumentType,
        board: InstrumentBoard,
        name: str | None,
        config: MarketSyncConfig,
        abort_check: AbortCheck | None,
        rate_gate: Any | None,
    ) -> tuple[
        list[pd.DataFrame],
        list[str],
        list[tuple[date, date]],
        list[tuple[date, date]],
        int,
    ]:
        """按请求区间逐个抓取并归一化，返回各部分与空区间统计。"""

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
        return normalized_parts, history_sources, empty_ranges, valid_empty_ranges, retries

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
        (
            normalized_parts,
            history_sources,
            empty_ranges,
            valid_empty_ranges,
            retries,
        ) = self._fetch_range_parts(
            module,
            ranges,
            market=market,
            code=code,
            instrument_type=instrument_type,
            board=board,
            name=name,
            config=config,
            abort_check=abort_check,
            rate_gate=rate_gate,
        )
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
        return _FetchedTarget(normalized, retries, _combine_history_sources(history_sources))

    def _fetch_source_with_retries(
        self,
        module: OnlineModule,
        source_name: str,
        method_name: str,
        kwargs: Mapping[str, object],
        *,
        abort_check: AbortCheck | None,
        rate_gate: Any | None,
    ) -> tuple[pd.DataFrame | None, int, list[str], bool, bool]:
        """按重试策略请求单个数据源，返回（帧, 重试数, 错误, 无数据标记, 是否可用）。"""

        method = getattr(module, method_name, None)
        if not callable(method):
            return None, 0, [], False, False
        retries = 0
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
                        return None, retries, [], True, True
                    return (
                        None,
                        retries,
                        [f"{source_name}: 空日线响应没有明确的无数据标记"],
                        False,
                        True,
                    )
                return frame, retries, [], False, True
            except OnlineDataError as exc:
                if rate_gate is not None:
                    rate_gate.report(success=False, provider=source_name)
                return None, retries, [f"{source_name}: {exc}"], False, True
            except Exception as exc:  # noqa: BLE001 - upstream errors are retriable
                if rate_gate is not None:
                    rate_gate.report(
                        success=False,
                        throttled=is_throttling_error(exc),
                        provider=source_name,
                    )
                if attempt == _MAX_RETRIES:
                    return None, retries, [f"{source_name}: {exc}"], False, True
                retries += 1
                self._sleep(_RETRY_BASE_SECONDS * (2**attempt))
        return None, retries, [f"{source_name}: 重试耗尽"], False, True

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
        source_requests = _source_requests(market, code, date_start, date_end, timeout)
        errors: list[str] = []
        no_data_sources: list[str] = []
        available = False
        retries = 0
        for source_name, method_name, kwargs in source_requests:
            frame, source_retries, source_errors, no_data, source_available = (
                self._fetch_source_with_retries(
                    module,
                    source_name,
                    method_name,
                    kwargs,
                    abort_check=abort_check,
                    rate_gate=rate_gate,
                )
            )
            retries += source_retries
            if not source_available:
                continue
            available = True
            errors.extend(source_errors)
            if frame is not None:
                return frame, retries, source_name
            if no_data:
                no_data_sources.append(source_name)
        if not available:
            raise OnlineProviderError("在线行情未提供可用的股票日线接口")
        if errors:
            detail = "; ".join(errors[-3:])
            raise OnlineProviderError(f"在线行情获取 {code} 日线失败: {detail}")
        if no_data_sources:
            return _valid_empty_frame(_EMPTY_COLUMNS), retries, "no_new_data"
        return pd.DataFrame(), retries, "empty"
