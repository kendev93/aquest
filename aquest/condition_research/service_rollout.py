"""Per-phase execution, candidate mining and rolling replay for condition research."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Mapping, MutableMapping, Sequence
from concurrent.futures import FIRST_COMPLETED, wait
from concurrent.futures.process import BrokenProcessPool
from itertools import islice
from typing import cast

from aquest.market_data.models import StockRef
from aquest.screening.jobs import TaskCancelledError, TaskUserError, report_progress_detail
from aquest.screening.models import ScreenCondition

from . import parallel
from .metrics import summarize_backtests
from .mining import MinedCondition
from .models import ConditionResearchConfig
from .parallel import CandidateWindowPayload
from .reporting import (
    _mine_sample_sets,
    _rule_condition_signatures,
    _top_n_context,
)
from .samples import MiningSamples
from .service_reporting import (
    CancelCheck,
    OutcomeT,
    ProgressCallback,
    _ConditionServiceBase,
)
from .time_split import DateWindow
from .windows import (
    build_baseline_window_payload,
    build_consistency,
    build_window_payload,
)
from .worker_tasks import _candidate_window_task, _symbol_key


class _ConditionRolloutMixin(_ConditionServiceBase):
    """Rolling holdout replay, per-stock phases and condition mining."""

    def _rolling_windows(
        self,
        config: ConditionResearchConfig,
        windows: Sequence[DateWindow],
        *,
        refs: Sequence[StockRef],
        feature_ids: tuple[str, ...],
        fingerprints: Mapping[str, str],
        holdout_ids: Collection[str],
        holdout_specs: tuple[tuple[str, str, ScreenCondition], ...],
        results: Sequence[dict[str, object]],
        failures: Counter[str],
        progress_callback: ProgressCallback | None,
        cancel_check: CancelCheck | None,
        executor: parallel.ResearchExecutor | None,
        work_total: int,
    ) -> list[dict[str, object]]:
        """Replay the same candidates on each slice of the holdout window.

        挖掘只在训练段做一次，所以各窗用的是同一批条件——这才谈得上"同一个条件
        在几个窗口里的表现"。真 walk-forward（每窗重挖）要等能判定跨窗条件是否
        同义之后再说，见 docs/archive/rolling-validation-plan.md。
        """

        per_window_candidates: list[dict[str, list[Mapping[str, object]]]] = [
            {candidate_id: [] for candidate_id in holdout_ids} for _ in windows
        ]
        per_window_baseline: list[list[Mapping[str, object]]] = [[] for _ in windows]
        for index, window in enumerate(windows):
            for outcome in self._run_phase(
                CandidateWindowPayload(
                    config=config,
                    feature_ids=feature_ids,
                    start_date=window.start_date,
                    end_date=window.end_date,
                    fingerprints=dict(fingerprints),
                    candidates=holdout_specs,
                ),
                refs,
                _candidate_window_task,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
                progress_offset=len(refs) * (3 + index),
                work_total=work_total,
                phase_label=f"复验第 {index + 1}/{len(windows)} 个窗口",
                executor=executor,
            ):
                if outcome.failure is not None:
                    failures[outcome.failure] += 1
                    continue
                per_window_baseline[index].append(cast(Mapping[str, object], outcome.baseline))
                for candidate_id, report in outcome.candidates:
                    per_window_candidates[index][candidate_id].append(report)

        baseline_summaries = [summarize_backtests(reports) for reports in per_window_baseline]
        baseline_payloads = [
            build_baseline_window_payload(
                index=index + 1,
                window=window,
                baseline_summary=baseline_summaries[index],
            )
            for index, window in enumerate(windows)
        ]
        self._attach_window_payloads(
            results,
            windows=windows,
            holdout_ids=holdout_ids,
            per_window_candidates=per_window_candidates,
            per_window_baseline=per_window_baseline,
            baseline_summaries=baseline_summaries,
            config=config,
        )
        return baseline_payloads

    def _attach_window_payloads(
        self,
        results: Sequence[dict[str, object]],
        *,
        windows: Sequence[DateWindow],
        holdout_ids: Collection[str],
        per_window_candidates: Sequence[Mapping[str, list[Mapping[str, object]]]],
        per_window_baseline: Sequence[list[Mapping[str, object]]],
        baseline_summaries: Sequence[dict[str, object]],
        config: ConditionResearchConfig,
    ) -> None:
        """为每个候选附上逐窗口复验 payload 与一致性结论。"""

        for result in results:
            candidate_id = cast(str, result["candidate_id"])
            if candidate_id not in holdout_ids:
                continue
            payloads = [
                build_window_payload(
                    index=index + 1,
                    window=window,
                    summary=summarize_backtests(
                        per_window_candidates[index][candidate_id],
                        baseline_reports=per_window_baseline[index],
                    ),
                    baseline_summary=baseline_summaries[index],
                    min_trades=config.min_trades,
                )
                for index, window in enumerate(windows)
            ]
            result["windows"] = payloads
            result["consistency"] = build_consistency(
                payloads,
                requested=config.walk_forward_windows,
                used=len(windows),
                min_trades=config.min_trades,
            )

    def _run_phase(
        self,
        payload: object,
        refs: Sequence[StockRef],
        task: Callable[[StockRef], OutcomeT],
        *,
        progress_callback: ProgressCallback | None,
        cancel_check: CancelCheck | None,
        progress_offset: int,
        work_total: int,
        phase_label: str,
        executor: parallel.ResearchExecutor | None,
    ) -> list[OutcomeT]:
        """Run one per-stock phase, in worker processes when parallel is enabled.

        Outcomes come back in universe order so summaries stay reproducible
        regardless of completion order.
        """

        order = {_symbol_key(ref): index for index, ref in enumerate(refs)}
        outcomes: list[OutcomeT] = []
        if executor is None:
            parallel.init_local_worker(self._backtest_service, payload)
            for index, ref in enumerate(refs):
                self._raise_if_cancelled(cancel_check)
                outcomes.append(task(ref))
                self._progress(
                    progress_callback,
                    progress_offset + index + 1,
                    work_total,
                    phase_label,
                    index + 1,
                    len(refs),
                )
        else:
            try:
                self._raise_if_cancelled(cancel_check)
                with executor.submit_phase(payload, task) as submit:
                    remaining = iter(refs)
                    pending = {submit(ref) for ref in islice(remaining, executor.max_pending)}
                    completed = 0
                    while pending:
                        if cancel_check is not None and cancel_check():
                            for future in pending:
                                future.cancel()
                            self._raise_if_cancelled(cancel_check)
                        done, pending = wait(
                            pending,
                            timeout=0.25,
                            return_when=FIRST_COMPLETED,
                        )
                        if not done:
                            continue
                        for future in done:
                            outcomes.append(future.result())
                            completed += 1
                            self._progress(
                                progress_callback,
                                progress_offset + completed,
                                work_total,
                                phase_label,
                                completed,
                                len(refs),
                            )
                        self._raise_if_cancelled(cancel_check)
                        pending.update(submit(ref) for ref in islice(remaining, len(done)))
            except BrokenProcessPool as exc:
                raise TaskUserError("买卖条件研究工作进程意外退出，请重试或减少并发数") from exc
        outcomes.sort(key=lambda outcome: order.get(outcome.key, len(order)))
        return outcomes

    def _mine_candidates(
        self,
        config: ConditionResearchConfig,
        buy_samples: Sequence[MiningSamples],
        sell_samples: Sequence[MiningSamples],
        *,
        ranking_value: str | None,
        rank_order: str,
        stats: MutableMapping[str, int] | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> list[tuple[str, str, MinedCondition]]:
        # Slots are competed for on entry only, so the top-N diagnostic is
        # meaningful for buy candidates and meaningless for sell triggers.
        buy_context = (
            _top_n_context(buy_samples, ranking_value, rank_order, config.ranking_top_n)
            if config.search_sides in {"buy", "both"}
            else None
        )
        results: list[tuple[str, str, MinedCondition]] = []
        side_stats: dict[str, int] = {}
        if config.search_sides in {"buy", "both"}:
            results.extend(
                (f"buy-{index + 1}", "buy", candidate)
                for index, candidate in enumerate(
                    _mine_sample_sets(
                        buy_samples,
                        min_support=config.min_trades,
                        min_instruments=config.min_instruments,
                        limit=config.candidate_limit,
                        excluded=_rule_condition_signatures(config.buy_rule),
                        top_n_context=buy_context,
                        permutations=config.significance_permutations,
                        significance_quantile=config.significance_quantile,
                        duplicate_correlation=config.duplicate_correlation,
                        stats=side_stats,
                        abort_check=cancel_check,
                    )
                )
            )
        if config.search_sides in {"sell", "both"}:
            sell_stats: dict[str, int] = {}
            results.extend(
                (f"sell-{index + 1}", "sell", candidate)
                for index, candidate in enumerate(
                    _mine_sample_sets(
                        sell_samples,
                        min_support=config.min_trades,
                        min_instruments=config.min_instruments,
                        limit=config.candidate_limit,
                        excluded=_rule_condition_signatures(config.sell_rule),
                        permutations=config.significance_permutations,
                        significance_quantile=config.significance_quantile,
                        duplicate_correlation=config.duplicate_correlation,
                        stats=sell_stats,
                        abort_check=cancel_check,
                    )
                )
            )
            side_stats["tested_conditions"] = side_stats.get(
                "tested_conditions", 0
            ) + sell_stats.get("tested_conditions", 0)
        if stats is not None:
            # 两侧分别挖，各自枚举一遍候选池，所以累计试验数要把两侧加起来。
            stats["tested_conditions"] = side_stats.get("tested_conditions", 0)
        return results

    @staticmethod
    def _progress(
        callback: ProgressCallback | None,
        current: int,
        total: int,
        phase: str,
        phase_current: int,
        phase_total: int,
    ) -> None:
        if callback is not None:
            callback(current, total)
            report_progress_detail(
                callback,
                {
                    "phase": phase,
                    "phase_current": phase_current,
                    "phase_total": phase_total,
                },
            )

    @staticmethod
    def _raise_if_cancelled(cancel_check: CancelCheck | None) -> None:
        if cancel_check is not None and cancel_check():
            raise TaskCancelledError("买卖条件研究任务已取消")
