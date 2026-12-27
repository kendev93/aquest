"""Shared constants, base handle and revision helpers for indicator cache storage."""

from __future__ import annotations

from typing import cast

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
