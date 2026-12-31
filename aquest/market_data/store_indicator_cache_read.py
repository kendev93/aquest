"""Read operations for persisted built-in and custom indicator caches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import cast

import pandas as pd

from .store_base import MarketDataStoreError, _StoreBase

_CHUNK_FINGERPRINT_MARKER = "|chunk:"
#: 复权事件版本后缀，插在标的级版本号与年度块指纹之间（见 ``indicators/cache.py``）。
_ADJUST_VERSION_MARKER = "~adj:"


def _fingerprint_matches_revision(fingerprint: str, revision: str) -> bool:
    """判断落库的指纹是否属于当前行情版本。

    分块条目的形态是 ``<版本号>~adj:<事件版本>|chunk:<摘要>`` —— 事件版本后缀夹在
    版本号和块摘要**之间**。直接拿 ``"<版本号>|chunk:"`` 做前缀比较会永远失败
    （``data_revisions()`` 给的批次版本号不带该后缀），于是只要有除权事件，所有
    标的都会被判成 stale，增量预计算退化为全量重算。比较前必须先把后缀剥掉。
    """

    if fingerprint == revision:
        return True
    base, separator, _digest = fingerprint.partition(_CHUNK_FINGERPRINT_MARKER)
    if not separator:
        return False
    return base == revision or base.startswith(f"{revision}{_ADJUST_VERSION_MARKER}")


class _IndicatorCacheStoreBase:
    """Shared repository handle for indicator cache store mixins."""

    _store: _StoreBase


def _revision_text(
    bar_count: object,
    last_date: object,
    updated_at: object,
    action_digest: object = "",
) -> str:
    """Render one instrument's data revision as a stable comparable string.

    ``action_digest`` 是该标的分红送转事件表的内容哈希。行情（raw）本身在事件
    补录或修正时一行都不会变，所以只靠 bar_count / last_date / updated_at 判断，
    指标缓存会被判定为仍然有效 —— 而实际上按除权校正后的价格算出来的指标已经
    完全不同了。把事件版本并进来，事件一变，缓存自动失效。
    """

    try:
        count = int(cast(int, bar_count))
    except (TypeError, ValueError):
        count = 0
    return f"{count}|{last_date}|{updated_at}|{action_digest or ''}"


def _corporate_action_digests(connection: object) -> dict[tuple[str, str], str]:
    """每只标的的事件表内容哈希；表不存在时返回空（旧库不该在这里崩）。"""

    try:
        rows = connection.execute(  # type: ignore[attr-defined]
            """
            SELECT market, code, md5(string_agg(
                CAST(ex_date AS VARCHAR) || '|' ||
                CAST(share_ratio AS VARCHAR) || '|' ||
                CAST(cash_per_share AS VARCHAR) || '|' ||
                CAST(factor_ratio AS VARCHAR),
                '\n' ORDER BY ex_date
            )) AS action_digest
            FROM corporate_actions
            GROUP BY market, code
            """
        ).fetchall()
    except MarketDataStoreError:
        return {}
    return {
        (str(market).strip().upper(), str(code).strip()): str(digest)
        for market, code, digest in rows
        if digest
    }


class _IndicatorCacheReadMixin(_IndicatorCacheStoreBase):
    """Data revisions and indicator cache read operations."""

    def bar_year_revisions(self) -> dict[tuple[str, str], list[tuple[int, int]]]:
        """Return the committed year generations recorded with bar writes."""
        with self._store.read_session() as connection:
            rows = connection.execute(
                "SELECT market, code, bar_year, generation FROM indicator_bar_year_revisions "
                "ORDER BY market, code, bar_year"
            ).fetchall()
        result: dict[tuple[str, str], list[tuple[int, int]]] = {}
        for market, code, year, generation in rows:
            result.setdefault((str(market), str(code)), []).append(
                (int(cast(int, year)), int(cast(int, generation)))
            )
        return result

    def data_revisions(
        self,
        refs: Iterable[tuple[str, str]] | None = None,
    ) -> dict[tuple[str, str], str]:
        """Per-instrument data revision used to invalidate cached indicators.

        A revision changes whenever the stored bar series for one instrument
        changes, which is exactly the granularity an indicator cache needs.  It
        deliberately ignores the requested window so a full-history cache entry
        can serve any shorter request.
        """

        wanted = (
            {(str(market).strip().upper(), str(code).strip()) for market, code in refs}
            if refs is not None
            else None
        )
        if wanted is not None and not wanted:
            return {}
        try:
            with self._store.read_session() as connection:
                rows = connection.execute(
                    """
                    SELECT market, code, bar_count, last_date, updated_at
                    FROM instruments
                    """
                ).fetchall()
                digests = _corporate_action_digests(connection)
        except MarketDataStoreError:
            return {}
        revisions: dict[tuple[str, str], str] = {}
        for market, code, bar_count, last_date, updated_at in rows:
            key = (str(market).strip().upper(), str(code).strip())
            if wanted is not None and key not in wanted:
                continue
            revisions[key] = _revision_text(bar_count, last_date, updated_at, digests.get(key, ""))
        return revisions

    def data_revision(self, market: str, code: str) -> str | None:
        """Return the data revision of a single instrument."""

        try:
            with self._store.read_session() as connection:
                row = connection.execute(
                    """
                    SELECT i.bar_count, i.last_date, i.updated_at,
                           COALESCE((
                               SELECT md5(string_agg(
                                   CAST(a.ex_date AS VARCHAR) || '|' ||
                                   CAST(a.share_ratio AS VARCHAR) || '|' ||
                                   CAST(a.cash_per_share AS VARCHAR) || '|' ||
                                   CAST(a.factor_ratio AS VARCHAR),
                                   '\n' ORDER BY a.ex_date
                               ))
                               FROM corporate_actions AS a
                               WHERE a.market = i.market AND a.code = i.code
                           ), '') AS action_digest
                    FROM instruments AS i
                    WHERE i.market = ? AND i.code = ?
                    """,
                    [str(market).strip().upper(), str(code).strip()],
                ).fetchone()
        except MarketDataStoreError:
            # 旧库里还没有 corporate_actions 表；返回 None 让调用方退化为帧指纹。
            return None
        if row is None:
            return None
        return _revision_text(row[0], row[1], row[2], row[3])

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
        """Read every stored chunk of one immutable, versioned indicator result."""

        try:
            with self._store.read_session() as connection:
                rows = connection.execute(
                    """
                    SELECT market, code, timeframe, price_basis, formula_id,
                           formula_version, data_fingerprint, bar_offset, data_start,
                           data_end, data_length, values_blob, signals_blob, computed_at
                    FROM indicator_cache
                    WHERE market = ?
                      AND code = ?
                      AND timeframe = ?
                      AND price_basis = ?
                      AND formula_id = ?
                      AND formula_version = ?
                      AND (
                          data_fingerprint = ?
                          OR substr(data_fingerprint, 1, length(? || '|chunk:'))
                             = ? || '|chunk:'
                      )
                    ORDER BY bar_offset
                    """,
                    [
                        market.strip().upper(),
                        code.strip(),
                        timeframe,
                        price_basis,
                        formula_id,
                        formula_version,
                        data_fingerprint,
                        data_fingerprint,
                        data_fingerprint,
                    ],
                ).fetchall()
        except MarketDataStoreError:
            # A read-only connection opened against a pre-cache database can
            # still serve source bars; treat the absent derived table as miss.
            return []
        if not rows:
            return []
        keys = [
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_id",
            "formula_version",
            "data_fingerprint",
            "bar_offset",
            "data_start",
            "data_end",
            "data_length",
            "values_blob",
            "signals_blob",
            "computed_at",
        ]
        return [dict(zip(keys, row, strict=True)) for row in rows]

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
        """Read several formula generations for one series in one connection.

        缓存按自然年分块存放，一个公式对应多行。`min_end_date` 让调用方只取覆盖
        请求窗口的那几块——读最近 250 根不必把 5 年的 blob 都读出来。这里按日期
        而不是按根数过滤：缓存可能只覆盖最近几年，块的下标基准和「全历史」并不
        一致，日期才是两边都能对齐的坐标。
        """

        if not formula_versions:
            return {}
        predicates: list[str] = []
        parameters: list[object] = [
            market.strip().upper(),
            code.strip(),
            timeframe,
            price_basis,
            data_fingerprint,
            data_fingerprint,
            data_fingerprint,
        ]
        for formula_id, formula_version in formula_versions.items():
            predicates.append("(formula_id = ? AND formula_version = ?)")
            parameters.extend([formula_id, formula_version])
        window = " AND data_end >= ?" if min_end_date is not None else ""
        if window:
            parameters.append(min_end_date)
        query = (
            "SELECT market, code, timeframe, price_basis, formula_id, formula_version, "
            "data_fingerprint, bar_offset, data_start, data_end, data_length, values_blob, "
            "signals_blob, computed_at FROM indicator_cache "
            "WHERE market = ? AND code = ? AND timeframe = ? AND price_basis = ? "
            "AND (data_fingerprint = ? OR substr(data_fingerprint, 1, "
            "length(? || '|chunk:')) = ? || '|chunk:') AND ("
            + " OR ".join(predicates)
            + ")"
            + window
            + " "
            "ORDER BY formula_id, bar_offset"
        )
        try:
            with self._store.read_session() as connection:
                rows = connection.execute(query, parameters).fetchall()
        except MarketDataStoreError:
            return {}
        keys = [
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_id",
            "formula_version",
            "data_fingerprint",
            "bar_offset",
            "data_start",
            "data_end",
            "data_length",
            "values_blob",
            "signals_blob",
            "computed_at",
        ]
        grouped: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            grouped.setdefault(str(row[4]), []).append(dict(zip(keys, row, strict=True)))
        return grouped

    def read_indicator_caches_batch(
        self,
        keys: Iterable[Mapping[str, str]],
    ) -> list[dict[str, object]]:
        """Read cache rows for many instruments with one query."""

        pending = list(keys)
        if not pending:
            return []
        lookup_columns = [
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_id",
            "formula_version",
            "data_fingerprint",
        ]
        lookup_frame = pd.DataFrame(pending, columns=lookup_columns).drop_duplicates()
        try:
            with self._store.read_session() as connection:
                connection.register("_indicator_cache_keys", lookup_frame)
                try:
                    rows = connection.execute(
                        """
                        SELECT cache.market, cache.code, cache.timeframe,
                               cache.price_basis, cache.formula_id,
                               cache.formula_version, cache.data_fingerprint,
                               cache.bar_offset, cache.data_start, cache.data_end,
                               cache.data_length, cache.values_blob, cache.signals_blob,
                               cache.computed_at
                        FROM indicator_cache AS cache
                        INNER JOIN _indicator_cache_keys AS keys
                          ON cache.market = keys.market
                         AND cache.code = keys.code
                         AND cache.timeframe = keys.timeframe
                         AND cache.price_basis = keys.price_basis
                         AND cache.formula_id = keys.formula_id
                         AND cache.formula_version = keys.formula_version
                         AND (
                             cache.data_fingerprint = keys.data_fingerprint
                             OR substr(
                                 cache.data_fingerprint,
                                 1,
                                 length(keys.data_fingerprint || '|chunk:')
                             ) = keys.data_fingerprint || '|chunk:'
                         )
                        ORDER BY cache.market, cache.code, cache.formula_id, cache.bar_offset
                        """
                    ).fetchall()
                finally:
                    connection.unregister("_indicator_cache_keys")
        except MarketDataStoreError:
            return []
        columns = [
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_id",
            "formula_version",
            "data_fingerprint",
            "bar_offset",
            "data_start",
            "data_end",
            "data_length",
            "values_blob",
            "signals_blob",
            "computed_at",
        ]
        return [dict(zip(columns, row, strict=True)) for row in rows]

    def indicator_cache_chunk_index(
        self,
        keys: Iterable[Mapping[str, str]],
    ) -> list[dict[str, object]]:
        """Read cache chunk metadata without loading the indicator blobs."""

        pending = list(keys)
        if not pending:
            return []
        lookup_frame = pd.DataFrame(
            pending,
            columns=["market", "code", "timeframe", "price_basis", "formula_id", "formula_version"],
        ).drop_duplicates()
        try:
            with self._store.read_session() as connection:
                connection.register("_indicator_cache_index_keys", lookup_frame)
                try:
                    rows = connection.execute(
                        """
                        SELECT cache.market, cache.code, cache.timeframe,
                               cache.price_basis, cache.formula_id,
                               cache.formula_version, cache.data_fingerprint,
                               cache.bar_offset, cache.data_start, cache.data_end,
                               cache.data_length
                        FROM indicator_cache AS cache
                        INNER JOIN _indicator_cache_index_keys AS keys
                          ON cache.market = keys.market
                         AND cache.code = keys.code
                         AND cache.timeframe = keys.timeframe
                         AND cache.price_basis = keys.price_basis
                         AND cache.formula_id = keys.formula_id
                         AND cache.formula_version = keys.formula_version
                        ORDER BY cache.market, cache.code, cache.formula_id,
                                 cache.bar_offset, cache.computed_at DESC
                        """
                    ).fetchall()
                finally:
                    connection.unregister("_indicator_cache_index_keys")
        except MarketDataStoreError:
            return []
        names = (
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_id",
            "formula_version",
            "data_fingerprint",
            "bar_offset",
            "data_start",
            "data_end",
            "data_length",
        )
        return [dict(zip(names, row, strict=True)) for row in rows]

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
        """Read one parameterized custom-formula result from the database."""

        try:
            with self._store.read_session() as connection:
                row = connection.execute(
                    """
                    SELECT market, code, timeframe, price_basis, formula_hash,
                           parameter_hash, engine_version, parameter_json,
                           value_names_json, signal_names_json, data_fingerprint,
                           data_start, data_end, data_length, minimum_bars,
                           recommended_bars, values_blob, signals_blob, computed_at
                    FROM custom_indicator_cache
                    WHERE market = ?
                      AND code = ?
                      AND timeframe = ?
                      AND price_basis = ?
                      AND formula_hash = ?
                      AND parameter_hash = ?
                      AND engine_version = ?
                      AND data_fingerprint = ?
                    """,
                    [
                        market.strip().upper(),
                        code.strip(),
                        timeframe,
                        price_basis,
                        formula_hash,
                        parameter_hash,
                        engine_version,
                        data_fingerprint,
                    ],
                ).fetchone()
        except MarketDataStoreError:
            return None
        if row is None:
            return None
        keys = [
            "market",
            "code",
            "timeframe",
            "price_basis",
            "formula_hash",
            "parameter_hash",
            "engine_version",
            "parameter_json",
            "value_names_json",
            "signal_names_json",
            "data_fingerprint",
            "data_start",
            "data_end",
            "data_length",
            "minimum_bars",
            "recommended_bars",
            "values_blob",
            "signals_blob",
            "computed_at",
        ]
        return dict(zip(keys, row, strict=True))

    def stale_symbols(self, formula_versions: Mapping[str, str]) -> set[tuple[str, str]]:
        """Instruments whose cached indicators are missing or out of date.

        增量预计算按标的缩小范围：每个公式的当前版本都必须有一条从偏移 0 开始
        连续覆盖的缓存序列，并包含当前行情版本下的年度块。年度块指纹还会校验实际
        输入行情，因此同一标的的其他年度可以保留旧指纹并在预计算时直接复用。
        """

        wanted = {(str(fid), str(version)) for fid, version in formula_versions.items()}
        if not wanted:
            return set()
        revisions = self.data_revisions()
        if not revisions:
            return set()
        try:
            with self._store.read_session() as connection:
                rows = connection.execute(
                    "SELECT market, code, data_fingerprint, formula_id, formula_version, "
                    "bar_offset, data_length "
                    "FROM indicator_cache"
                ).fetchall()
        except MarketDataStoreError:
            return set(revisions)
        covered: dict[tuple[str, str], dict[tuple[str, str], set[tuple[int, int]]]] = {}
        for market, code, fingerprint, formula_id, formula_version, offset, length in rows:
            key = (str(market).strip().upper(), str(code).strip())
            revision = revisions.get(key)
            if revision is None or not _fingerprint_matches_revision(str(fingerprint), revision):
                continue
            pair = (str(formula_id), str(formula_version))
            if pair not in wanted:
                continue
            try:
                chunk = (int(cast(int, offset)), int(cast(int, length)))
            except (TypeError, ValueError):
                continue
            if chunk[0] >= 0 and chunk[1] > 0:
                covered.setdefault(key, {}).setdefault(pair, set()).add(chunk)
        stale: set[tuple[str, str]] = set()
        for key, revision in revisions.items():
            complete = True
            for formula_id, formula_version in wanted:
                chunks = covered.get(key, {}).get((formula_id, formula_version))
                if not chunks:
                    complete = False
                    break
                ordered = sorted(chunks)
                if ordered[0][0] != 0:
                    complete = False
                    break
                cursor = 0
                for offset, length in ordered:
                    if offset != cursor:
                        complete = False
                        break
                    cursor += length
                if not complete:
                    break
            if not complete:
                stale.add(key)
        return stale
