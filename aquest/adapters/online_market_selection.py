"""Target selection, frame normalization, and range planning for online sync."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import cast

import numpy as np
import pandas as pd

from aquest.market_data.classification import classify_board, classify_instrument
from aquest.market_data.models import (
    InstrumentBoard,
    InstrumentRef,
    InstrumentType,
    MarketCode,
)
from aquest.market_data.scope import InstrumentScope

from .market_sync import MarketSyncConfig
from .online_provider import (
    _EMPTY_COLUMNS,
    _FULL_HISTORY_START,
    _INCREMENTAL_OVERLAP_DAYS,
    _MARKET_CLOSE,
    _STOCK_BOARDS,
    OnlineDataError,
    OnlineTarget,
    _as_shanghai,
    _clean_code,
    _clean_market,
    _clean_name,
    _find_column,
    _market_for_stock_code,
)


@dataclass(frozen=True)
class _TargetSelection:
    targets: list[OnlineTarget]
    listed_instruments: int
    filtered_instruments: int
    target_source: str
    fingerprint: str | None = None


@dataclass(frozen=True)
class _SyncResult:
    written_bars: int = 0
    bar_count: int = 0
    range_start: str | None = None
    range_end: str | None = None
    retries: int = 0
    history_source: str = "eastmoney"
    bar_provider: str = "unknown"


@dataclass(frozen=True)
class _ExistingBars:
    """Bounded latest rows plus persisted coverage metadata for one target."""

    latest: pd.DataFrame
    first_date: date | None = None
    last_date: date | None = None
    bar_count: int = 0


def _requested_ranges(
    existing: _ExistingBars,
    config: MarketSyncConfig,
    end_date: date,
) -> list[tuple[date, date]]:
    """Build only the date ranges that are absent from the local store."""

    if config.replace_history:
        return [(_FULL_HISTORY_START, end_date)]

    if not config.full_history:
        latest_date = _latest_date(existing.latest)
        if latest_date is None:
            return [(_FULL_HISTORY_START, end_date)]
        start_date = max(
            _FULL_HISTORY_START,
            latest_date - timedelta(days=_INCREMENTAL_OVERLAP_DAYS),
        )
        return [(start_date, end_date)] if start_date <= end_date else []

    if existing.first_date is None or existing.last_date is None:
        return [(_FULL_HISTORY_START, end_date)]

    ranges: list[tuple[date, date]] = []
    if existing.first_date > _FULL_HISTORY_START:
        ranges.append((_FULL_HISTORY_START, existing.first_date - timedelta(days=1)))
    if existing.last_date < end_date:
        ranges.append((existing.last_date + timedelta(days=1), end_date))
    return ranges


def _sync_end_date(config: MarketSyncConfig, as_of: date) -> date:
    """Honor an automatic session bound without allowing requests into the future."""

    return min(as_of, config.end_date) if config.end_date is not None else as_of


def _clip_to_range(frame: pd.DataFrame, start_date: date, end_date: date) -> pd.DataFrame:
    if frame.empty:
        return frame
    dates = pd.to_datetime(frame["date"], errors="coerce").dt.date
    return frame.loc[(dates >= start_date) & (dates <= end_date)].reset_index(drop=True)


def _unchanged_result(
    existing: _ExistingBars,
    *,
    retries: int = 0,
    history_source: str,
) -> _SyncResult:
    first_date = existing.first_date or _first_date(existing.latest)
    last_date = existing.last_date or _latest_date(existing.latest)
    return _SyncResult(
        bar_count=existing.bar_count or len(existing.latest),
        range_start=first_date.isoformat() if first_date is not None else None,
        range_end=last_date.isoformat() if last_date is not None else None,
        retries=retries,
        history_source=history_source,
    )


def _combine_history_sources(sources: list[str]) -> str:
    unique = list(dict.fromkeys(sources))
    return "+".join(unique) if unique else "empty"


def _scope_can_include(
    config: MarketSyncConfig,
    *,
    instrument_type: InstrumentType,
    boards: frozenset[str],
) -> bool:
    """Whether the requested scope still overlaps one provider capability."""

    if config.instrument_types is not None and instrument_type not in config.instrument_types:
        return False
    return config.boards is None or bool(set(config.boards) & boards)


# Only stocks are researched here: ETFs tracking the same index are redundant
# and indices cannot be traded, so neither is downloadable.
_ONLINE_SUPPORTED_TYPES: tuple[tuple[InstrumentType, frozenset[str]], ...] = (
    ("stock", _STOCK_BOARDS),
)


def _online_supported_types(config: MarketSyncConfig) -> tuple[InstrumentType, ...]:
    if config.instrument_types is None:
        # An unscoped request keeps resolving to stocks only. Funds live behind
        # a second catalog request, so folding them into every unscoped run
        # would silently multiply the download volume for callers that never
        # asked for ETFs.
        return ("stock",)
    return tuple(
        instrument_type
        for instrument_type, boards in _ONLINE_SUPPORTED_TYPES
        if _scope_can_include(config, instrument_type=instrument_type, boards=boards)
    )


def _restrict_to_codes(
    selection: _TargetSelection,
    codes: tuple[str, ...],
) -> _TargetSelection:
    """Keep only the requested codes, counting the rest as filtered out."""

    if not codes:
        return selection
    wanted = set(codes)
    kept = [target for target in selection.targets if target[1] in wanted]
    return replace(
        selection,
        targets=kept,
        filtered_instruments=selection.filtered_instruments + (len(selection.targets) - len(kept)),
    )


def _empty_selection(target_source: str) -> _TargetSelection:
    return _TargetSelection([], 0, 0, target_source)


def _selection_from_stored(
    stored: list[InstrumentRef],
    *,
    instrument_types: tuple[InstrumentType, ...],
) -> _TargetSelection:
    allowed = set(instrument_types)
    targets: list[OnlineTarget] = [
        (ref.market, ref.code, ref.instrument_type, ref.board, ref.name)
        for ref in stored
        if ref.instrument_type in allowed
    ]
    return _TargetSelection(
        targets=targets,
        listed_instruments=len(targets),
        filtered_instruments=0,
        target_source="eastmoney_store",
    )


def _selection_from_online_list(
    frame: pd.DataFrame,
    config: MarketSyncConfig,
    *,
    instrument_type: InstrumentType,
    provider: str = "eastmoney",
) -> _TargetSelection:
    """Turn one catalog frame into download targets of a single kind.

    ``instrument_type`` is the kind the caller asked this frame for. Fund codes
    live in ranges the stock helper rejects (51xxxx/15xxxx), so the market has
    to be resolved with the matching helper before classification.

    The catalog no longer comes from East Money alone (baostock leads, see
    ``_fetch_catalog_frame``), so ``provider`` only decides the provenance label.
    """

    if not isinstance(frame, pd.DataFrame):
        raise OnlineDataError("在线行情证券列表响应不是 DataFrame")
    if frame.empty:
        raise OnlineDataError("在线行情证券列表为空")
    code_column = _find_column(frame, ("代码", "code", "证券代码"))
    name_column = _find_column(frame, ("名称", "name", "证券简称"))
    # baostock 这类目录会直接给出交易所；它能区分代码完全相同但分属两市的两只
    # 标的（sh.000001 上证指数 / sz.000001 平安银行），比按代码猜可靠。
    market_column = _find_column(frame, ("市场", "market", "交易所"))
    if code_column is None:
        raise OnlineDataError("在线行情证券列表缺少代码字段")
    scope = InstrumentScope.from_values(
        universe=config.universe,
        instrument_types=(instrument_type,),
        boards=config.boards,
    )
    seen: set[tuple[MarketCode, str]] = set()
    listed: set[tuple[MarketCode, str]] = set()
    targets: list[OnlineTarget] = []
    # Keep the per-kind board gate: the East Money stock catalog also lists
    # B shares, which this channel does not serve.
    allowed_boards = _STOCK_BOARDS
    for row in frame.to_dict(orient="records"):
        code = _clean_code(row.get(code_column))
        if code is None:
            continue
        stated = _clean_market(row.get(market_column)) if market_column is not None else None
        market = stated or _market_for_stock_code(code)
        if market is None:
            continue
        classified_type = classify_instrument(market, code)
        board = classify_board(market, code)
        if classified_type != instrument_type or board not in allowed_boards:
            continue
        key = (market, code)
        listed.add(key)
        name = _clean_name(row.get(name_column)) if name_column is not None else None
        if key in seen or not scope.matches(market, classified_type, board):
            continue
        seen.add(key)
        targets.append((market, code, classified_type, board, name))
    return _TargetSelection(
        targets=targets,
        listed_instruments=len(listed),
        filtered_instruments=max(len(listed) - len(targets), 0),
        target_source=f"{provider}_{instrument_type}_list",
    )


def _merge_selections(
    selections: list[_TargetSelection],
    *,
    provider: str = "eastmoney",
) -> _TargetSelection:
    """Merge per-kind catalog selections, de-duplicating by (market, code)."""

    if not selections:
        return _empty_selection(f"{provider}_list")
    if len(selections) == 1:
        return selections[0]
    targets: list[OnlineTarget] = []
    seen: set[tuple[MarketCode, str]] = set()
    for selection in selections:
        for target in selection.targets:
            key = (target[0], target[1])
            if key in seen:
                continue
            seen.add(key)
            targets.append(target)
    return _TargetSelection(
        targets=targets,
        listed_instruments=sum(item.listed_instruments for item in selections),
        filtered_instruments=sum(item.filtered_instruments for item in selections),
        target_source=f"{provider}_mixed_list",
    )


def _fingerprint_targets(targets: list[OnlineTarget]) -> str:
    canonical = "\n".join(
        f"{market}|{code}|{instrument_type}|{board}|{name or ''}"
        for market, code, instrument_type, board, name in sorted(targets)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_online_frame(
    frame: pd.DataFrame,
    *,
    market: MarketCode,
    code: str,
    instrument_type: InstrumentType,
    board: InstrumentBoard,
    name: str | None,
    now: datetime,
    provider: str = "eastmoney",
) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise OnlineDataError("在线行情日线响应不是 DataFrame")
    if frame.empty:
        return pd.DataFrame(
            columns=[
                *_EMPTY_COLUMNS,
                "market",
                "code",
                "name",
                "instrument_type",
                "board",
                "provider",
            ]
        )
    aliases = {
        "date": ("日期", "date"),
        "open": ("开盘", "open"),
        "high": ("最高", "high"),
        "low": ("最低", "low"),
        "close": ("收盘", "close"),
        "volume": ("成交量", "成交量(手)", "volume", "vol"),
        "amount": ("成交额", "amount"),
    }
    columns = {key: _find_column(frame, candidates) for key, candidates in aliases.items()}
    missing = [key for key, value in columns.items() if value is None]
    if missing:
        raise OnlineDataError(f"在线行情日线响应缺少字段: {', '.join(missing)}")
    normalized = frame.loc[:, [cast(str, columns[key]) for key in aliases]].copy()
    normalized.columns = list(aliases)
    normalized["date"] = pd.to_datetime(normalized["date"], errors="coerce")
    if normalized["date"].isna().any():
        raise OnlineDataError("在线行情日线响应包含无效日期")
    for column in ("open", "high", "low", "close", "volume", "amount"):
        normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
    values = normalized[["open", "high", "low", "close", "volume", "amount"]].to_numpy(dtype=float)
    if not np.isfinite(values).all():
        raise OnlineDataError("在线行情日线响应包含无效数值")
    if (normalized[["open", "high", "low", "close"]] <= 0).any().any():
        raise OnlineDataError("在线行情日线响应包含非正价格")
    if (normalized[["volume", "amount"]] < 0).any().any():
        raise OnlineDataError("在线行情日线响应包含负成交数据")
    if (
        (normalized["low"] > normalized[["open", "close"]].min(axis=1))
        | (normalized["high"] < normalized[["open", "close"]].max(axis=1))
    ).any():
        raise OnlineDataError("在线行情日线响应的高低价无法覆盖开收盘价")
    current = _as_shanghai(now)
    if (normalized["date"].dt.date > current.date()).any():
        raise OnlineDataError("在线行情日线响应包含未来日期")
    normalized["bar_status"] = normalized["date"].map(
        lambda value: (
            "provisional"
            if value.date() == current.date() and (current.hour, current.minute) < _MARKET_CLOSE
            else "completed"
        )
    )
    normalized = normalized.sort_values("date", kind="stable").drop_duplicates(
        subset=["date"], keep="last"
    )
    normalized["market"] = market
    normalized["code"] = code
    normalized["name"] = name
    normalized["instrument_type"] = instrument_type
    normalized["board"] = board
    normalized["provider"] = provider
    return normalized.reset_index(drop=True)


def _latest_date(frame: pd.DataFrame) -> date | None:
    if frame.empty or "date" not in frame.columns:
        return None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    return pd.Timestamp(dates.max()).date() if not dates.empty else None


def _first_date(frame: pd.DataFrame) -> date | None:
    if frame.empty or "date" not in frame.columns:
        return None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    return pd.Timestamp(dates.min()).date() if not dates.empty else None


#: 用于「有无变化」比对的现有行情快照行数。
#:
#: 增量同步取回的是一段回补窗口（默认最近十来个自然日），而 ``_has_new_data`` 是
#: 逐行比对的：只要帧里有一个日期不在快照里就判「有变化」。快照只取最后 2 根时，
#: 窗口里靠前的日期必然不在其中 ⇒ 判定恒为真 ⇒ 每轮全库重写、报表里
#: ``unchanged_files`` 恒为 0。快照要覆盖住回补窗口，留足余量。
_EXISTING_SNAPSHOT_BARS = 40


def _has_new_data(existing: pd.DataFrame, latest: pd.DataFrame) -> bool:
    if latest.empty:
        return False
    if existing.empty:
        return True
    existing_by_date = {
        pd.Timestamp(row.date).date(): row for row in existing.itertuples(index=False)
    }
    for row in latest.itertuples(index=False):
        current_date = pd.Timestamp(row.date).date()
        previous = existing_by_date.get(current_date)
        if previous is None:
            return True
        if row.bar_status != previous.bar_status:
            return True
        # Provider corrections are meaningful only when both rows have known
        # provenance. Older rows without this column remain unknown rather than
        # being guessed from the current provider preference.
        current_provider = getattr(row, "provider", None)
        previous_provider = getattr(previous, "provider", None)
        if (
            getattr(previous, "source", None) != "local"
            and current_provider in {"tencent", "eastmoney"}
            and previous_provider in {"tencent", "eastmoney"}
            and current_provider != previous_provider
        ):
            return True
        for column in ("open", "high", "low", "close", "volume", "amount"):
            if float(getattr(row, column)) != float(getattr(previous, column)):
                return True
    return False


def _frame_provider(frame: pd.DataFrame) -> str:
    if "provider" not in frame.columns:
        return "unknown"
    providers = list(dict.fromkeys(str(item) for item in frame["provider"].dropna()))
    if not providers:
        return "unknown"
    return providers[0] if len(providers) == 1 else "mixed"


def _frame_date_range(frame: pd.DataFrame) -> tuple[str | None, str | None]:
    if frame.empty or "date" not in frame.columns:
        return None, None
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    if dates.empty:
        return None, None
    return (
        pd.Timestamp(dates.iloc[0]).strftime("%Y-%m-%d"),
        pd.Timestamp(dates.iloc[-1]).strftime("%Y-%m-%d"),
    )


def _partition_targets(targets: list[OnlineTarget], worker_count: int) -> list[list[OnlineTarget]]:
    batch_count = min(max(worker_count, 1), len(targets))
    return [targets[index::batch_count] for index in range(batch_count)]
