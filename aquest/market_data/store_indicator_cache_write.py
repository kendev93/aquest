"""Write, prune and status operations for persisted indicator caches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import cast

from .store_base import MarketDataStoreError, _now, _timestamp_text
from .store_indicator_cache_common import (
    _CHUNK_FINGERPRINT_MARKER,
    _IndicatorCacheStoreBase,
)


class _IndicatorCacheWriteMixin(_IndicatorCacheStoreBase):
    """Indicator cache writes, chunk retagging, pruning and status."""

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
        self.write_indicator_caches(
            [
                {
                    "market": market,
                    "code": code,
                    "timeframe": timeframe,
                    "price_basis": price_basis,
                    "formula_id": formula_id,
                    "formula_version": formula_version,
                    "data_fingerprint": data_fingerprint,
                    "bar_offset": bar_offset,
                    "data_start": data_start,
                    "data_end": data_end,
                    "data_length": data_length,
                    "values_blob": values_blob,
                    "signals_blob": signals_blob,
                }
            ]
        )

    def write_indicator_caches(
        self,
        entries: Iterable[Mapping[str, object]],
        *,
        preserve_other_chunks: bool = False,
    ) -> None:
        """Atomically replace several formula cache generations in one transaction."""

        pending = list(entries)
        if not pending:
            return

        self._store._require_writer()
        # 同一个公式的多个分块共用一次清理：先按公式身份去重删除过期版本，
        # 再逐块写入，避免每一块都重复扫一遍表。
        stale: dict[tuple[str, str, str, str, str], tuple[str, str]] = {}
        stale_chunks: dict[tuple[str, str, str, str, str, object], tuple[str, str]] = {}
        legacy_revisions: dict[tuple[str, str, str, str, str], str] = {}
        for entry in pending:
            identity = (
                str(entry["market"]).strip().upper(),
                str(entry["code"]).strip(),
                str(entry["timeframe"]),
                str(entry["price_basis"]),
                str(entry["formula_id"]),
            )
            version_and_fingerprint = (
                str(entry["formula_version"]),
                str(entry["data_fingerprint"]),
            )
            if preserve_other_chunks:
                stale_chunks[(*identity, entry.get("data_start"))] = version_and_fingerprint
                revision, marker, _digest = str(entry["data_fingerprint"]).partition(
                    _CHUNK_FINGERPRINT_MARKER
                )
                if marker:
                    legacy_revisions[identity] = revision
            else:
                stale[identity] = version_and_fingerprint
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                for (
                    market,
                    code,
                    timeframe,
                    price_basis,
                    formula_id,
                ), (formula_version, data_fingerprint) in stale.items():
                    # Only the current data generation is useful. Keeping stale
                    # generations would make this derived table grow forever.
                    connection.execute(
                        """
                        DELETE FROM indicator_cache
                        WHERE market = ?
                          AND code = ?
                          AND timeframe = ?
                          AND price_basis = ?
                          AND formula_id = ?
                          AND (formula_version <> ? OR data_fingerprint <> ?)
                        """,
                        [
                            market,
                            code,
                            timeframe,
                            price_basis,
                            formula_id,
                            formula_version,
                            data_fingerprint,
                        ],
                    )
                if preserve_other_chunks:
                    for (
                        market,
                        code,
                        timeframe,
                        price_basis,
                        formula_id,
                    ), revision in legacy_revisions.items():
                        # A previous whole-series cache with this same current
                        # revision overlaps the annual offsets but has no chunk
                        # source hash. Retire it before publishing annual rows.
                        connection.execute(
                            """
                            DELETE FROM indicator_cache
                            WHERE market = ? AND code = ? AND timeframe = ?
                              AND price_basis = ? AND formula_id = ?
                              AND data_fingerprint = ?
                            """,
                            [market, code, timeframe, price_basis, formula_id, revision],
                        )
                    for (
                        market,
                        code,
                        timeframe,
                        price_basis,
                        formula_id,
                        data_start,
                    ), (formula_version, data_fingerprint) in stale_chunks.items():
                        connection.execute(
                            """
                            DELETE FROM indicator_cache
                            WHERE market = ? AND code = ? AND timeframe = ?
                              AND price_basis = ? AND formula_id = ?
                              AND data_start >= date_trunc('year', CAST(? AS DATE))
                              AND data_start < date_trunc('year', CAST(? AS DATE))
                                                + INTERVAL '1 year'
                              AND (formula_version <> ? OR data_fingerprint <> ?)
                            """,
                            [
                                market,
                                code,
                                timeframe,
                                price_basis,
                                formula_id,
                                data_start,
                                data_start,
                                formula_version,
                                data_fingerprint,
                            ],
                        )
                for entry in pending:
                    connection.execute(
                        """
                        INSERT INTO indicator_cache (
                            market, code, timeframe, price_basis, formula_id,
                            formula_version, data_fingerprint, bar_offset, data_start,
                            data_end, data_length, values_blob, signals_blob, computed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (
                            market, code, timeframe, price_basis, formula_id,
                            formula_version, data_fingerprint, bar_offset
                        ) DO UPDATE SET
                            data_start = excluded.data_start,
                            data_end = excluded.data_end,
                            data_length = excluded.data_length,
                            values_blob = excluded.values_blob,
                            signals_blob = excluded.signals_blob,
                            computed_at = excluded.computed_at
                        """,
                        [
                            str(entry["market"]).strip().upper(),
                            str(entry["code"]).strip(),
                            str(entry["timeframe"]),
                            str(entry["price_basis"]),
                            str(entry["formula_id"]),
                            str(entry["formula_version"]),
                            str(entry["data_fingerprint"]),
                            int(cast(int, entry["bar_offset"])),
                            entry["data_start"],
                            entry["data_end"],
                            int(cast(int, entry["data_length"])),
                            entry["values_blob"],
                            entry["signals_blob"],
                            _now(),
                        ],
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def retag_indicator_cache_chunks(
        self,
        entries: Iterable[Mapping[str, object]],
    ) -> None:
        """Refresh chunk revision metadata without rewriting cached value blobs."""

        pending = list(entries)
        if not pending:
            return
        self._store._require_writer()
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                for entry in pending:
                    identity = [
                        str(entry["market"]).strip().upper(),
                        str(entry["code"]).strip(),
                        str(entry["timeframe"]),
                        str(entry["price_basis"]),
                        str(entry["formula_id"]),
                        str(entry["formula_version"]),
                    ]
                    old_fingerprint = str(entry["old_data_fingerprint"])
                    old_offset = int(cast(int, entry["old_bar_offset"]))
                    new_fingerprint = str(entry["data_fingerprint"])
                    new_offset = int(cast(int, entry["bar_offset"]))
                    data_start = entry.get("data_start")
                    if old_fingerprint == new_fingerprint and old_offset == new_offset:
                        continue
                    target = connection.execute(
                        """
                        SELECT 1 FROM indicator_cache
                        WHERE market = ? AND code = ? AND timeframe = ?
                          AND price_basis = ? AND formula_id = ?
                          AND formula_version = ? AND data_fingerprint = ?
                          AND bar_offset = ?
                        LIMIT 1
                        """,
                        [*identity, new_fingerprint, new_offset],
                    ).fetchone()
                    old_key = [*identity, old_fingerprint, old_offset]
                    if target is not None:
                        connection.execute(
                            """
                            DELETE FROM indicator_cache
                            WHERE market = ? AND code = ? AND timeframe = ?
                              AND price_basis = ? AND formula_id = ?
                              AND formula_version = ? AND data_fingerprint = ?
                              AND bar_offset = ? AND data_start IS NOT DISTINCT FROM ?
                            """,
                            [*old_key, data_start],
                        )
                        continue
                    connection.execute(
                        """
                        UPDATE indicator_cache
                        SET data_fingerprint = ?, bar_offset = ?
                        WHERE market = ? AND code = ? AND timeframe = ?
                          AND price_basis = ? AND formula_id = ?
                          AND formula_version = ? AND data_fingerprint = ?
                          AND bar_offset = ? AND data_start IS NOT DISTINCT FROM ?
                        """,
                        [new_fingerprint, new_offset, *old_key, data_start],
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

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
        """Atomically replace the current custom-formula cache generation."""

        self._store._require_writer()
        normalized_market = market.strip().upper()
        normalized_code = code.strip()
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.execute(
                    """
                    DELETE FROM custom_indicator_cache
                    WHERE market = ?
                      AND code = ?
                      AND timeframe = ?
                      AND price_basis = ?
                      AND formula_hash = ?
                      AND parameter_hash = ?
                      AND (engine_version <> ? OR data_fingerprint <> ?)
                    """,
                    [
                        normalized_market,
                        normalized_code,
                        timeframe,
                        price_basis,
                        formula_hash,
                        parameter_hash,
                        engine_version,
                        data_fingerprint,
                    ],
                )
                connection.execute(
                    """
                    INSERT INTO custom_indicator_cache (
                        market, code, timeframe, price_basis, formula_hash,
                        parameter_hash, engine_version, parameter_json,
                        value_names_json, signal_names_json, data_fingerprint,
                        data_start, data_end, data_length, minimum_bars,
                        recommended_bars, values_blob, signals_blob, computed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (
                        market, code, timeframe, price_basis, formula_hash,
                        parameter_hash, engine_version, data_fingerprint
                    ) DO UPDATE SET
                        parameter_json = excluded.parameter_json,
                        value_names_json = excluded.value_names_json,
                        signal_names_json = excluded.signal_names_json,
                        data_start = excluded.data_start,
                        data_end = excluded.data_end,
                        data_length = excluded.data_length,
                        minimum_bars = excluded.minimum_bars,
                        recommended_bars = excluded.recommended_bars,
                        values_blob = excluded.values_blob,
                        signals_blob = excluded.signals_blob,
                        computed_at = excluded.computed_at
                    """,
                    [
                        normalized_market,
                        normalized_code,
                        timeframe,
                        price_basis,
                        formula_hash,
                        parameter_hash,
                        engine_version,
                        parameter_json,
                        value_names_json,
                        signal_names_json,
                        data_fingerprint,
                        data_start,
                        data_end,
                        int(data_length),
                        int(minimum_bars),
                        int(recommended_bars),
                        values_blob,
                        signals_blob,
                        _now(),
                    ],
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def clear_indicator_caches(self) -> dict[str, int]:
        """Drop every persisted derived result so later requests recompute it.

        Required whenever the cache key semantics change: rows written under the
        old scheme can never match again, so they only occupy store space.
        """

        self._store._require_writer()
        removed = {"builtin_entries": 0, "custom_entries": 0}
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                for table, key in (
                    ("indicator_cache", "builtin_entries"),
                    ("custom_indicator_cache", "custom_entries"),
                ):
                    try:
                        row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                    except MarketDataStoreError:
                        continue
                    removed[key] = int(row[0]) if row else 0
                    connection.execute(f"DELETE FROM {table}")
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
        return removed

    def indicator_cache_status(self) -> dict[str, int | str | None]:
        """Return persistent cache size and freshness metadata."""

        try:
            with self._store.read_session() as connection:
                built_in = connection.execute(
                    """
                    SELECT COUNT(*),
                           COALESCE(
                               SUM(octet_length(values_blob) + octet_length(signals_blob)),
                               0
                           ),
                           MIN(computed_at), MAX(computed_at)
                    FROM indicator_cache
                    """
                ).fetchone()
                try:
                    custom = connection.execute(
                        """
                        SELECT COUNT(*),
                               COALESCE(
                                   SUM(octet_length(values_blob) + octet_length(signals_blob)),
                                   0
                               ),
                               MIN(computed_at), MAX(computed_at)
                        FROM custom_indicator_cache
                        """
                    ).fetchone()
                except MarketDataStoreError:
                    custom = (0, 0, None, None)
        except MarketDataStoreError:
            built_in = (0, 0, None, None)
            custom = (0, 0, None, None)
        built_in = built_in or (0, 0, None, None)
        custom = custom or (0, 0, None, None)
        total_entries = int(built_in[0]) + int(custom[0])
        return {
            "builtin_entries": int(built_in[0]),
            "custom_entries": int(custom[0]),
            "total_entries": total_entries,
            "bytes": int(built_in[1]) + int(custom[1]),
            "oldest_computed_at": _timestamp_text(
                min(
                    (value for value in (built_in[2], custom[2]) if value is not None),
                    default=None,
                )
            ),
            "latest_computed_at": _timestamp_text(
                max(
                    (value for value in (built_in[3], custom[3]) if value is not None),
                    default=None,
                )
            ),
        }
