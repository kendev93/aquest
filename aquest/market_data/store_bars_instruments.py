"""Instrument metadata write operations for the daily-bar repository."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

import pandas as pd

from .models import InstrumentRef
from .store_bars_common import _BarsStoreBase
from .store_base import _clean_name, _now


class _BarsInstrumentMixin(_BarsStoreBase):
    """Instrument metadata reads and upserts used by the write paths."""

    def update_instrument_names(self, names: Mapping[tuple[str, str], str | None]) -> int:
        """Update names for instruments already present in the repository."""

        self._store._require_writer()
        rows = [
            {
                "market": market.strip().upper(),
                "code": code.strip(),
                "name": _clean_name(name),
            }
            for (market, code), name in names.items()
            if _clean_name(name) is not None
        ]
        if not rows:
            return 0
        frame = pd.DataFrame(rows, columns=["market", "code", "name"])
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_instrument_names", frame)
                matched = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM instruments AS instruments
                    INNER JOIN _instrument_names AS names
                      ON instruments.market = names.market
                     AND instruments.code = names.code
                    """
                ).fetchone()
                connection.execute(
                    """
                    UPDATE instruments
                    SET name = names.name, updated_at = ?
                    FROM _instrument_names AS names
                    WHERE instruments.market = names.market
                      AND instruments.code = names.code
                      AND instruments.name IS DISTINCT FROM names.name
                    """,
                    [_now()],
                )
                connection.unregister("_instrument_names")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return int(matched[0] if matched else 0)

    def instrument_names(self, refs: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """按 ``(market, code)`` 批量取证券简称，只查传进来的这几只。

        模拟盘成交记录这类只存了代码的地方要在读取时补名字；不走
        ``list_instruments``，那条 SQL 会为全表聚合最新收盘价，为几十个代码付
        整个 daily_bars 的代价不划算。
        """

        keys = tuple(dict.fromkeys((str(m).upper(), str(c)) for m, c in refs))
        if not keys:
            return {}
        placeholders = ", ".join("(?, ?)" for _ in keys)
        parameters = [value for key in keys for value in key]
        with self._store.locked_read_session() as connection:
            rows = connection.execute(
                f"""
                SELECT market, code, name FROM instruments
                WHERE (market, code) IN ({placeholders}) AND name IS NOT NULL
                """,
                parameters,
            ).fetchall()
        return {
            (str(market), str(code)): str(name) for market, code, name in rows if str(name).strip()
        }

    def ensure_instruments(self, instruments: Iterable[InstrumentRef]) -> int:
        """Register discovered online instruments without discarding existing bars."""

        self._store._require_writer()
        rows = [
            {
                "market": ref.market,
                "code": ref.code,
                "name": _clean_name(ref.name),
                "instrument_type": ref.instrument_type,
                "board": ref.board,
            }
            for ref in instruments
        ]
        if not rows:
            return 0
        frame = pd.DataFrame(rows).drop_duplicates(subset=["market", "code"], keep="last")
        with self._store.locked_write_connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.register("_discovered_instruments", frame)
                matched = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM instruments AS instruments
                    INNER JOIN _discovered_instruments AS discovered
                      ON instruments.market = discovered.market
                     AND instruments.code = discovered.code
                    """
                ).fetchone()
                connection.execute(
                    """
                    INSERT INTO instruments (
                        market, code, name, instrument_type, board, source_path,
                        first_date, last_date, bar_count, source_state, updated_at
                    )
                    SELECT market, code, name, instrument_type, board, NULL,
                           NULL, NULL, 0, 'active', ?
                    FROM _discovered_instruments
                    ON CONFLICT (market, code) DO UPDATE SET
                        name = COALESCE(excluded.name, instruments.name),
                        instrument_type = excluded.instrument_type,
                        board = excluded.board,
                        source_state = 'active',
                        updated_at = CASE
                            WHEN instruments.name IS DISTINCT FROM
                                     COALESCE(excluded.name, instruments.name)
                              OR instruments.instrument_type IS DISTINCT FROM
                                     excluded.instrument_type
                              OR instruments.board IS DISTINCT FROM excluded.board
                              OR instruments.source_state IS DISTINCT FROM 'active'
                            THEN excluded.updated_at
                            ELSE instruments.updated_at
                        END
                    """,
                    [_now()],
                )
                connection.unregister("_discovered_instruments")
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        matched_count = int(matched[0] if matched else 0)
        return max(len(frame) - matched_count, 0)
