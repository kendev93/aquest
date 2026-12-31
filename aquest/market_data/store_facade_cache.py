"""Indicator cache methods for the market store facade."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date

from .store_indicator_cache import IndicatorCacheStore


class _MarketDataStoreIndicatorCacheMixin:
    """Market store facade methods that delegate to the indicator cache store."""

    _indicator_cache: IndicatorCacheStore

    def read_indicator_cache(
        self,
        *,
        market: str,
        code: str,
        timeframe: str,
        price_basis: str,
        formula_id: str,
        formula_version: str,
        data_fingerprint: str,
    ) -> list[dict[str, object]]:
        return self._indicator_cache.read_indicator_cache(
            market=market,
            code=code,
            timeframe=timeframe,
            price_basis=price_basis,
            formula_id=formula_id,
            formula_version=formula_version,
            data_fingerprint=data_fingerprint,
        )

    def read_indicator_caches(
        self,
        *,
        market: str,
        code: str,
        timeframe: str,
        price_basis: str,
        data_fingerprint: str,
        formula_versions: Mapping[str, str],
        min_end_date: date | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        return self._indicator_cache.read_indicator_caches(
            market=market,
            code=code,
            timeframe=timeframe,
            price_basis=price_basis,
            data_fingerprint=data_fingerprint,
            formula_versions=formula_versions,
            min_end_date=min_end_date,
        )

    def stale_indicator_symbols(
        self,
        formula_versions: Mapping[str, str],
    ) -> set[tuple[str, str]]:
        return self._indicator_cache.stale_symbols(formula_versions)

    def read_indicator_caches_batch(
        self,
        keys: Iterable[Mapping[str, str]],
    ) -> list[dict[str, object]]:
        return self._indicator_cache.read_indicator_caches_batch(keys)

    def indicator_cache_chunk_index(
        self,
        keys: Iterable[Mapping[str, str]],
    ) -> list[dict[str, object]]:
        return self._indicator_cache.indicator_cache_chunk_index(keys)

    def bar_year_revisions(self) -> dict[tuple[str, str], list[tuple[int, int]]]:
        return self._indicator_cache.bar_year_revisions()

    def data_revisions(
        self,
        refs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], str]:
        return self._indicator_cache.data_revisions(refs)

    def data_revision(self, market: str, code: str) -> str | None:
        return self._indicator_cache.data_revision(market, code)

    def read_custom_indicator_cache(
        self,
        *,
        market: str,
        code: str,
        timeframe: str,
        price_basis: str,
        formula_hash: str,
        parameter_hash: str,
        engine_version: str,
        data_fingerprint: str,
    ) -> dict[str, object] | None:
        return self._indicator_cache.read_custom_indicator_cache(
            market=market,
            code=code,
            timeframe=timeframe,
            price_basis=price_basis,
            formula_hash=formula_hash,
            parameter_hash=parameter_hash,
            engine_version=engine_version,
            data_fingerprint=data_fingerprint,
        )

    def write_indicator_cache(
        self,
        *,
        market: str,
        code: str,
        timeframe: str,
        price_basis: str,
        formula_id: str,
        formula_version: str,
        data_fingerprint: str,
        data_start: date | None,
        data_end: date | None,
        data_length: int,
        values_blob: bytes,
        signals_blob: bytes,
        bar_offset: int = 0,
    ) -> None:
        self._indicator_cache.write_indicator_cache(
            market=market,
            code=code,
            timeframe=timeframe,
            price_basis=price_basis,
            formula_id=formula_id,
            formula_version=formula_version,
            data_fingerprint=data_fingerprint,
            data_start=data_start,
            data_end=data_end,
            data_length=data_length,
            values_blob=values_blob,
            signals_blob=signals_blob,
            bar_offset=bar_offset,
        )

    def write_indicator_caches(
        self,
        entries: Iterable[Mapping[str, object]],
        *,
        preserve_other_chunks: bool = False,
    ) -> None:
        self._indicator_cache.write_indicator_caches(
            entries, preserve_other_chunks=preserve_other_chunks
        )

    def retag_indicator_cache_chunks(
        self,
        entries: Iterable[Mapping[str, object]],
    ) -> None:
        self._indicator_cache.retag_indicator_cache_chunks(entries)

    def write_custom_indicator_cache(
        self,
        *,
        market: str,
        code: str,
        timeframe: str,
        price_basis: str,
        formula_hash: str,
        parameter_hash: str,
        engine_version: str,
        parameter_json: str,
        value_names_json: str,
        signal_names_json: str,
        data_fingerprint: str,
        data_start: date | None,
        data_end: date | None,
        data_length: int,
        minimum_bars: int,
        recommended_bars: int,
        values_blob: bytes,
        signals_blob: bytes,
    ) -> None:
        self._indicator_cache.write_custom_indicator_cache(
            market=market,
            code=code,
            timeframe=timeframe,
            price_basis=price_basis,
            formula_hash=formula_hash,
            parameter_hash=parameter_hash,
            engine_version=engine_version,
            parameter_json=parameter_json,
            value_names_json=value_names_json,
            signal_names_json=signal_names_json,
            data_fingerprint=data_fingerprint,
            data_start=data_start,
            data_end=data_end,
            data_length=data_length,
            minimum_bars=minimum_bars,
            recommended_bars=recommended_bars,
            values_blob=values_blob,
            signals_blob=signals_blob,
        )

    def indicator_cache_status(self) -> dict[str, int | str | None]:
        return self._indicator_cache.indicator_cache_status()

    def clear_indicator_caches(self) -> dict[str, int]:
        return self._indicator_cache.clear_indicator_caches()
