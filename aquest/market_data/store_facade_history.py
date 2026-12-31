"""History, preset, strategy, group, candidate and tracking methods for the market store facade."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime

from .models import BacktestHistoryType
from .store_base import BACKTEST_HISTORY_LIMIT
from .store_history import STOCK_GROUP_SOURCE_MANUAL, HistoryStore


class _MarketDataStoreHistoryMixin:
    """Market store facade methods that delegate to the history store."""

    _history: HistoryStore

    def save_screen_history(
        self,
        history_id: str,
        *,
        results: Iterable[Mapping[str, object]],
        meta: Mapping[str, object],
        created_at: datetime | None = None,
    ) -> None:
        self._history.save_screen_history(
            history_id,
            results=results,
            meta=meta,
            created_at=created_at,
        )

    def list_screen_history(self) -> list[dict[str, object]]:
        return self._history.list_screen_history()

    def read_screen_history(self, history_id: str) -> dict[str, object] | None:
        return self._history.read_screen_history(history_id)

    def save_strategy_discovery_history(
        self,
        history_id: str,
        result: Mapping[str, object],
        *,
        created_at: datetime | None = None,
        started_at: datetime | str | None = None,
        finished_at: datetime | str | None = None,
    ) -> None:
        self._history.save_strategy_discovery_history(
            history_id,
            result,
            created_at=created_at,
            started_at=started_at,
            finished_at=finished_at,
        )

    def list_strategy_discovery_history(self) -> list[dict[str, object]]:
        return self._history.list_strategy_discovery_history()

    def read_strategy_discovery_history(self, history_id: str) -> dict[str, object] | None:
        return self._history.read_strategy_discovery_history(history_id)

    def delete_strategy_discovery_history(self, history_id: str) -> bool:
        return self._history.delete_strategy_discovery_history(history_id)

    def save_strategy_discovery_replay_history(
        self,
        replay_id: str,
        result: Mapping[str, object],
        *,
        started_at: datetime | str,
        finished_at: datetime | str,
        created_at: datetime | str | None = None,
        duration_seconds: float | None = None,
    ) -> None:
        self._history.save_strategy_discovery_replay_history(
            replay_id,
            result,
            started_at=started_at,
            finished_at=finished_at,
            created_at=created_at,
            duration_seconds=duration_seconds,
        )

    def read_strategy_discovery_replay_history(
        self, experiment_id: str, leaderboard: str
    ) -> dict[str, object] | None:
        return self._history.read_strategy_discovery_replay_history(experiment_id, leaderboard)

    def save_backtest_history(
        self,
        history_id: str,
        *,
        backtest_type: str,
        request: Mapping[str, object],
        result: Mapping[str, object],
        started_at: datetime | str,
        finished_at: datetime | str,
        created_at: datetime | str | None = None,
        duration_seconds: float | None = None,
    ) -> None:
        self._history.save_backtest_history(
            history_id,
            backtest_type=backtest_type,
            request=request,
            result=result,
            started_at=started_at,
            finished_at=finished_at,
            created_at=created_at,
            duration_seconds=duration_seconds,
        )

    def save_research_trial(
        self,
        history_id: str,
        *,
        data_fingerprint: str,
        start_date: str,
        end_date: str,
        tested_conditions: int,
        created_at: datetime | str | None = None,
    ) -> None:
        self._history.save_research_trial(
            history_id,
            data_fingerprint=data_fingerprint,
            start_date=start_date,
            end_date=end_date,
            tested_conditions=tested_conditions,
            created_at=created_at,
        )

    def list_research_trials(self) -> list[dict[str, object]]:
        return self._history.list_research_trials()

    def reset_research_trials(self) -> int:
        return self._history.reset_research_trials()

    def list_backtest_history(self, backtest_type: str) -> list[dict[str, object]]:
        return self._history.list_backtest_history(backtest_type)

    def list_backtest_history_all(
        self,
        *,
        limit_per_type: int = BACKTEST_HISTORY_LIMIT,
    ) -> list[dict[str, object]]:
        return self._history.list_backtest_history_all(limit_per_type=limit_per_type)

    def read_backtest_history(self, history_id: str) -> dict[str, object] | None:
        return self._history.read_backtest_history(history_id)

    def read_backtest_histories(
        self,
        history_ids: Iterable[str],
    ) -> list[dict[str, object]]:
        return self._history.read_backtest_histories(history_ids)

    def delete_backtest_history(
        self, history_id: str, *, backtest_type: BacktestHistoryType | None = None
    ) -> bool:
        return self._history.delete_backtest_history(history_id, backtest_type=backtest_type)

    def strategy_name_taken(self, name: str, *, exclude_strategy_id: str = "") -> bool:
        return self._history.strategy_name_taken(name, exclude_strategy_id=exclude_strategy_id)

    def save_strategy(
        self,
        strategy_id: str,
        *,
        name: str,
        request: Mapping[str, object],
        summary: Mapping[str, object],
        note: str = "",
        source_history_id: str | None = None,
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_strategy(
            strategy_id,
            name=name,
            request=request,
            summary=summary,
            note=note,
            source_history_id=source_history_id,
            created_at=created_at,
        )

    def publish_candidate_strategy(
        self,
        candidate_id: str,
        *,
        expected_updated_at: object,
        strategy_id: str,
        name: str,
        note: str,
        request: Mapping[str, object],
        summary: Mapping[str, object],
        source_history_id: str | None,
    ) -> tuple[dict[str, object], dict[str, object]]:
        return self._history.publish_candidate_strategy(
            candidate_id,
            expected_updated_at=expected_updated_at,
            strategy_id=strategy_id,
            name=name,
            note=note,
            request=request,
            summary=summary,
            source_history_id=source_history_id,
        )

    def list_strategies(self) -> list[dict[str, object]]:
        return self._history.list_strategies()

    def read_strategy(self, strategy_id: str) -> dict[str, object] | None:
        return self._history.read_strategy(strategy_id)

    def update_strategy(
        self,
        strategy_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
    ) -> dict[str, object] | None:
        return self._history.update_strategy(strategy_id, name=name, note=note)

    def delete_strategy(self, strategy_id: str) -> bool:
        return self._history.delete_strategy(strategy_id)

    def screen_preset_name_taken(self, name: str, *, exclude_preset_id: str = "") -> bool:
        return self._history.screen_preset_name_taken(name, exclude_preset_id=exclude_preset_id)

    def save_screen_preset(
        self,
        preset_id: str,
        *,
        name: str,
        payload: Mapping[str, object],
        note: str = "",
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_screen_preset(
            preset_id,
            name=name,
            payload=payload,
            note=note,
            created_at=created_at,
        )

    def list_screen_presets(self) -> list[dict[str, object]]:
        return self._history.list_screen_presets()

    def read_screen_preset(self, preset_id: str) -> dict[str, object] | None:
        return self._history.read_screen_preset(preset_id)

    def update_screen_preset(
        self,
        preset_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> dict[str, object] | None:
        return self._history.update_screen_preset(preset_id, name=name, note=note, payload=payload)

    def delete_screen_preset(self, preset_id: str) -> bool:
        return self._history.delete_screen_preset(preset_id)

    def research_preset_name_taken(self, name: str, *, exclude_preset_id: str = "") -> bool:
        return self._history.research_preset_name_taken(name, exclude_preset_id=exclude_preset_id)

    def save_research_preset(
        self,
        preset_id: str,
        *,
        name: str,
        payload: Mapping[str, object],
        note: str = "",
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_research_preset(
            preset_id,
            name=name,
            payload=payload,
            note=note,
            created_at=created_at,
        )

    def list_research_presets(self) -> list[dict[str, object]]:
        return self._history.list_research_presets()

    def read_research_preset(self, preset_id: str) -> dict[str, object] | None:
        return self._history.read_research_preset(preset_id)

    def update_research_preset(
        self,
        preset_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
        payload: Mapping[str, object] | None = None,
    ) -> dict[str, object] | None:
        return self._history.update_research_preset(
            preset_id, name=name, note=note, payload=payload
        )

    def delete_research_preset(self, preset_id: str) -> bool:
        return self._history.delete_research_preset(preset_id)

    def stock_group_name_taken(self, name: str, *, exclude_group_id: str = "") -> bool:
        return self._history.stock_group_name_taken(name, exclude_group_id=exclude_group_id)

    def save_stock_group(
        self,
        group_id: str,
        *,
        name: str,
        items: Sequence[Mapping[str, object]],
        note: str = "",
        source: str = STOCK_GROUP_SOURCE_MANUAL,
        source_history_id: str | None = None,
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_stock_group(
            group_id,
            name=name,
            items=items,
            note=note,
            source=source,
            source_history_id=source_history_id,
            created_at=created_at,
        )

    def list_stock_groups(self) -> list[dict[str, object]]:
        return self._history.list_stock_groups()

    def list_stock_groups_with_items(self) -> list[dict[str, object]]:
        return self._history.list_stock_groups_with_items()

    def save_stock_group_criteria(
        self,
        group_id: str,
        *,
        criteria: Mapping[str, object],
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_stock_group_criteria(
            group_id, criteria=criteria, created_at=created_at
        )

    def read_stock_group_criteria(
        self,
        group_ids: Sequence[str],
    ) -> dict[str, dict[str, object]]:
        return self._history.read_stock_group_criteria(group_ids)

    def read_stock_group(self, group_id: str) -> dict[str, object] | None:
        return self._history.read_stock_group(group_id)

    def update_stock_group(
        self,
        group_id: str,
        *,
        name: str | None = None,
        note: str | None = None,
        items: Sequence[Mapping[str, object]] | None = None,
    ) -> dict[str, object] | None:
        return self._history.update_stock_group(group_id, name=name, note=note, items=items)

    def delete_stock_group(self, group_id: str) -> bool:
        return self._history.delete_stock_group(group_id)

    def find_candidate_by_source(
        self,
        source_history_id: str,
        source_candidate_id: str,
    ) -> dict[str, object] | None:
        return self._history.find_candidate_by_source(source_history_id, source_candidate_id)

    def save_candidate(
        self,
        candidate_id: str,
        *,
        source: str,
        source_history_id: str,
        source_candidate_id: str,
        side: str,
        label: str,
        condition: Mapping[str, object],
        evidence: Mapping[str, object],
        status: str,
        note: str = "",
        published_strategy_id: str | None = None,
        created_at: datetime | str | None = None,
    ) -> dict[str, object]:
        return self._history.save_candidate(
            candidate_id,
            source=source,
            source_history_id=source_history_id,
            source_candidate_id=source_candidate_id,
            side=side,
            label=label,
            condition=condition,
            evidence=evidence,
            status=status,
            note=note,
            published_strategy_id=published_strategy_id,
            created_at=created_at,
        )

    def list_candidates(self, status: str | None = None) -> list[dict[str, object]]:
        return self._history.list_candidates(status)

    def read_candidate(self, candidate_id: str) -> dict[str, object] | None:
        return self._history.read_candidate(candidate_id)

    def update_candidate(
        self,
        candidate_id: str,
        *,
        status: str | None = None,
        note: str | None = None,
        published_strategy_id: str | None = None,
        publish: bool = False,
    ) -> dict[str, object] | None:
        return self._history.update_candidate(
            candidate_id,
            status=status,
            note=note,
            published_strategy_id=published_strategy_id,
            publish=publish,
        )

    def delete_candidate(self, candidate_id: str) -> bool:
        return self._history.delete_candidate(candidate_id)

    def start_strategy_tracking(
        self,
        strategy_id: str,
        *,
        launched_at: int,
        seed_points: Iterable[Mapping[str, object]] = (),
    ) -> dict[str, object] | None:
        return self._history.start_strategy_tracking(
            strategy_id,
            launched_at=launched_at,
            seed_points=seed_points,
        )

    def finish_strategy_tracking(
        self,
        strategy_id: str,
        *,
        last_tracked_date: int | None = None,
        error: str | None = None,
    ) -> dict[str, object] | None:
        return self._history.finish_strategy_tracking(
            strategy_id,
            last_tracked_date=last_tracked_date,
            error=error,
        )

    def stop_strategy_tracking(self, strategy_id: str) -> dict[str, object] | None:
        return self._history.stop_strategy_tracking(strategy_id)

    def save_tracking_points(
        self,
        strategy_id: str,
        points: Iterable[Mapping[str, object]],
        *,
        trades: Iterable[Mapping[str, object]] | None = None,
        plan: Mapping[str, object] | None = None,
        last_tracked_date: int | None = None,
        summary: Mapping[str, object] | None = None,
        tracking_state: Mapping[str, object] | None = None,
    ) -> int:
        """Save points alone, or atomically save a complete active refresh.

        ``last_tracked_date`` opts into the coordinated snapshot path. Its
        return value is then 1 for committed and 0 when the strategy was stopped
        or deleted; the legacy points-only form continues to return row count.
        """

        if last_tracked_date is not None:
            saved = self._history.save_strategy_tracking_snapshot(
                strategy_id,
                points=points,
                trades=trades or (),
                plan=plan,
                last_tracked_date=last_tracked_date,
                summary=summary,
                tracking_state=tracking_state,
            )
            return int(saved)
        if (
            trades is not None
            or plan is not None
            or summary is not None
            or tracking_state is not None
        ):
            raise ValueError("保存追踪明细时必须提供 last_tracked_date")
        return self._history.save_tracking_points(strategy_id, points)

    def save_strategy_tracking_snapshot(
        self,
        strategy_id: str,
        *,
        points: Iterable[Mapping[str, object]],
        trades: Iterable[Mapping[str, object]],
        plan: Mapping[str, object] | None,
        last_tracked_date: int,
        summary: Mapping[str, object] | None = None,
        tracking_state: Mapping[str, object] | None = None,
    ) -> bool:
        return self._history.save_strategy_tracking_snapshot(
            strategy_id,
            points=points,
            trades=trades,
            plan=plan,
            last_tracked_date=last_tracked_date,
            summary=summary,
            tracking_state=tracking_state,
        )

    def list_tracking_points(
        self,
        strategy_id: str,
        *,
        since: int | None = None,
    ) -> list[dict[str, object]]:
        return self._history.list_tracking_points(strategy_id, since=since)

    def save_tracking_trades(
        self,
        strategy_id: str,
        rows: Iterable[Mapping[str, object]],
    ) -> int:
        return self._history.save_tracking_trades(strategy_id, rows)

    def list_tracking_trades(self, strategy_id: str) -> list[dict[str, object]]:
        return self._history.list_tracking_trades(strategy_id)

    def page_tracking_trades(
        self,
        strategy_id: str,
        *,
        phase: str | None = None,
        date_from: int | None = None,
        date_to: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        return self._history.page_tracking_trades(
            strategy_id,
            phase=phase,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )

    def save_tracking_plan(
        self,
        strategy_id: str,
        payload: Mapping[str, object],
    ) -> None:
        self._history.save_tracking_plan(strategy_id, payload)

    def read_tracking_plan(self, strategy_id: str) -> dict[str, object] | None:
        return self._history.read_tracking_plan(strategy_id)

    def list_tracked_strategies(self) -> list[dict[str, object]]:
        return self._history.list_tracked_strategies()

    def history_table_columns(self, table: str) -> tuple[str, ...]:
        return self._history.history_table_columns(table)

    def iter_history_rows(
        self,
        table: str,
        *,
        batch_size: int = 200,
    ) -> Iterator[dict[str, object]]:
        return self._history.iter_history_rows(table, batch_size=batch_size)

    def insert_history_rows(
        self,
        table: str,
        rows: Iterable[Mapping[str, object]],
        *,
        batch_size: int = 200,
    ) -> tuple[int, int]:
        return self._history.insert_history_rows(table, rows, batch_size=batch_size)

    def count_history_rows(self, table: str) -> int:
        return self._history.count_history_rows(table)
