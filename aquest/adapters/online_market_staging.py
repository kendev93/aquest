"""Process-safe staging plan construction and per-target fetching for online sync."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, cast

import pandas as pd

from aquest.market_data.models import InstrumentBoard, InstrumentType, MarketCode
from aquest.market_data.staging import (
    ProviderStagePlan,
    StageTarget,
    StageTargetResult,
    latest_frame_from_rows,
    serialize_latest_rows,
)
from aquest.market_data.sync_session import latest_completed_session, range_display_bound

from .market_sync import AbortCheck, MarketSyncConfig
from .online_market_bars import _FetchedTarget, _OnlineMarketSyncBase
from .online_market_selection import (
    _ExistingBars,
    _frame_date_range,
    _has_new_data,
    _requested_ranges,
    _sync_end_date,
    _unchanged_result,
)
from .online_provider import (
    OnlineDataError,
    _as_shanghai,
    _check_cancelled,
)


def _empty_stage_result(
    fetched: _FetchedTarget,
    existing: _ExistingBars,
    target: StageTarget,
) -> StageTargetResult:
    """处理抓取结果为空时的「未更新」判定与已有区间回填。"""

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
            target.existing_last_date.isoformat() if target.existing_last_date is not None else None
        ),
        retries=fetched.retries,
        history_source=fetched.history_source,
    )


def _no_change_stage_result(
    fetched: _FetchedTarget,
    existing: _ExistingBars,
) -> StageTargetResult:
    """已有行情覆盖了抓取结果时返回未更新结果。"""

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


class _OnlineStagingMixin(_OnlineMarketSyncBase):
    """Build immutable download plans in the parent and fetch one target at a time."""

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
            return _empty_stage_result(fetched, existing, target)
        if (
            not config.full_history
            and not existing.latest.empty
            and not _has_new_data(existing.latest, fetched.frame)
        ):
            return _no_change_stage_result(fetched, existing)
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
