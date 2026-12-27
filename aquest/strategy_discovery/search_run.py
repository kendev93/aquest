"""Search-run state machine for the hybrid strategy discovery engine."""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from aquest.individual_research.search_policy import (
    CONVERGENCE_MIN_TRIALS,
    CONVERGENCE_PATIENCE,
    FULL_LIMIT,
    IMPROVEMENT_ABSOLUTE,
    IMPROVEMENT_RELATIVE,
    MEDIUM_LIMIT,
)

from .models import DiscoveryRequest, StrategyCandidate
from .search import (
    BatchEvaluator,
    CheckpointRetentionCallback,
    SearchResult,
    _balanced_candidates,
    _fallback_enabled,
    _fidelity_min_trades,
    _LightGBMSurrogate,
    _metric,
    _passes_constraints,
    _rank_candidates,
    _resolve_convergence_parameter,
    _TrialAdapter,
)


def _ranked_by(
    candidates: Sequence[StrategyCandidate],
    *,
    metrics: Callable[[StrategyCandidate], Mapping[str, object]],
    primary: str,
    secondary: str,
) -> tuple[StrategyCandidate, ...]:
    """按主/次目标指标与复杂度排序候选。"""

    return tuple(
        sorted(
            candidates,
            key=lambda item: (
                _metric(metrics(item), primary),
                _metric(metrics(item), secondary),
                -item.complexity,
            ),
            reverse=True,
        )
    )


class HybridSearchRun:
    """一次策略搜索的参数解析、采样循环、多精度精筛与结果汇总。"""

    def __init__(
        self,
        request: DiscoveryRequest,
        *,
        candidate_builder: Callable[[DiscoveryRequest, object], StrategyCandidate],
        evaluator: Callable[[StrategyCandidate, str], Mapping[str, object]],
        batch_evaluator: BatchEvaluator | None,
        fidelity_evaluator: Callable[[StrategyCandidate, str], Mapping[str, object]] | None,
        checkpoint_retention_callback: CheckpointRetentionCallback | None,
        batch_size: int,
        evaluation_workers: int,
        evaluation_mode: str | None,
        convergence_min_trials: int | None,
        convergence_patience: int | None,
        convergence_enabled: bool | None,
        max_trials: int | None,
        seed: int | None,
        validation_limit: int,
        holdout_limit: int,
        progress_callback: Callable[[int, int, str], None] | None,
        abort_check: Callable[[], bool] | None,
    ) -> None:
        self.request = request
        self.candidate_builder = candidate_builder
        self.evaluator = evaluator
        self.batch_evaluator = batch_evaluator
        self.fidelity_evaluator = fidelity_evaluator
        self.checkpoint_retention_callback = checkpoint_retention_callback
        self.batch_size = batch_size
        self.evaluation_workers = evaluation_workers
        self.evaluation_mode = evaluation_mode
        self.convergence_min_trials = convergence_min_trials
        self.convergence_patience = convergence_patience
        self.convergence_enabled = convergence_enabled
        self.max_trials = max_trials
        self.seed = seed
        self.validation_limit = validation_limit
        self.holdout_limit = holdout_limit
        self.progress_callback = progress_callback
        self.abort_check = abort_check
        self._init_defaults()

    def _init_defaults(self) -> None:
        """初始化搜索运行状态，稍后在 _prepare 阶段解析或覆盖。"""

        self.trial_limit = 0
        self.resolved_batch_size = 1
        self.resolved_evaluation_workers = 1
        self.resolved_seed = 0
        self.adaptive = False
        self.resolved_convergence_min_trials: int | None = None
        self.resolved_convergence_patience: int | None = None
        self.rng = random.Random(0)
        self.risk_only_sampling = False
        self.use_fidelity = False
        self.allow_fallback = False
        self.surrogate = _LightGBMSurrogate()
        self.optuna_module: Any = None
        self.studies: dict[str, Any] = {}
        self.observed: list[StrategyCandidate] = []
        self.seen: set[str] = set()
        self.started = 0.0
        self.warmup = 0
        self.attempt_limit = 0
        self.evaluated = 0
        self.attempts = 0
        self.duplicates = 0
        self.direct_trials = 0
        self.surrogate_trials = 0
        self.stop_reason = "completed"
        self.best_scores = {"sharpe": float("-inf"), "annual_return": float("-inf")}
        self.last_improvement = 0
        self.fidelity_counts: dict[str, int] = {"coarse": 0, "medium": 0, "full": 0}
        self.stage_durations: dict[str, float] = {
            "search": 0.0,
            "coarse": 0.0,
            "medium": 0.0,
            "full": 0.0,
        }
        self.evaluation_seconds: dict[str, float] = {
            "search": 0.0,
            "medium": 0.0,
            "full": 0.0,
        }
        self.candidate_generation_seconds = 0.0
        self.surrogate_seconds = 0.0
        self.proposal_attempts = 0
        self.complexity_rejections = 0
        self.preflight_skipped = 0
        self.max_proposal_multiplier = 1
        self.final_observed: list[StrategyCandidate] = []
        self.partial_observed: list[StrategyCandidate] = []

    def run(self) -> SearchResult:
        """执行一次完整搜索并返回最终候选与元数据。"""

        self._prepare()
        self._search_loop()
        self._refine_fidelity()
        by_sharpe, by_return, partial_by_sharpe, partial_by_return = self._rank_results()
        metadata = self._build_metadata()
        return SearchResult(
            results_by_sharpe=by_sharpe[:10],
            results_by_return=by_return[:10],
            search_metadata=metadata,
            shortlist_by_sharpe=by_sharpe[: max(10, self.validation_limit)],
            shortlist_by_return=by_return[: max(10, self.validation_limit)],
            partial_by_sharpe=partial_by_sharpe[:10],
            partial_by_return=partial_by_return[:10],
        )

    def _prepare(self) -> None:
        self._resolve_parameters()
        self._init_sampling()
        self._init_counters()

    def _resolve_parameters(self) -> None:
        request = self.request
        self.trial_limit = max(1, min(5_000, int(self.max_trials or request.max_trials)))
        self.resolved_batch_size = max(1, min(8, int(self.batch_size)))
        self.resolved_evaluation_workers = max(1, min(8, int(self.evaluation_workers)))
        self.resolved_seed = request.seed if self.seed is None else int(self.seed)
        convergence_enabled = self.convergence_enabled
        if convergence_enabled is None:
            convergence_enabled = request.convergence_enabled or (
                self.convergence_min_trials is not None or self.convergence_patience is not None
            )
        if not isinstance(convergence_enabled, bool):
            raise ValueError("提前收敛开关必须是布尔值")
        self.convergence_enabled = convergence_enabled
        self.adaptive = request.research_search_policy == "adaptive-v1"
        self.resolved_convergence_min_trials = (
            _resolve_convergence_parameter(
                self.convergence_min_trials
                if self.convergence_min_trials is not None
                else CONVERGENCE_MIN_TRIALS
                if self.adaptive
                else None,
                self.trial_limit,
                default_ratio=0.25,
                default_floor=200,
            )
            if convergence_enabled
            else None
        )
        self.resolved_convergence_patience = (
            _resolve_convergence_parameter(
                self.convergence_patience
                if self.convergence_patience is not None
                else CONVERGENCE_PATIENCE
                if self.adaptive
                else None,
                self.trial_limit,
                default_ratio=0.2,
                default_floor=100,
            )
            if convergence_enabled
            else None
        )
        self.rng = random.Random(self.resolved_seed)

    def _init_sampling(self) -> None:
        request = self.request
        self.risk_only_sampling = request.candidate_mode == "risk_only"
        # 风控寻优不做多精度粗筛：它只搜止损 / 止盈 / 移动止盈三组参数，空间本来就小
        # （代理模型因此被停用，见下面 surrogate.reason），粗筛省不下多少时间；而粗筛窗口
        # 只取训练段前 25%，买入信号没落进那一段的标的会在筛选上被整批判成"零成交"，
        # 一路走到"没有找到满足约束的策略候选"，最后把整只标的记成无可用策略
        # （2026-10-16 实测 SH600067：最早一笔买入在第 28%，六对规则全部白跑）。
        self.use_fidelity = (
            self.fidelity_evaluator is not None
            and request.multifidelity_enabled
            and not self.risk_only_sampling
        )
        self.allow_fallback = _fallback_enabled()
        if not self.allow_fallback and not self.risk_only_sampling:
            from . import search as search_module

            search_module._assert_ml_dependencies()
        self.surrogate = _LightGBMSurrogate(
            strict=not self.allow_fallback and not self.risk_only_sampling
        )
        self.optuna_module = None
        self.studies = {}
        if self.risk_only_sampling:
            self.surrogate.status = "disabled"
            self.surrogate.reason = "风险参数空间有限，使用固定种子的随机候选采样"
        elif self.allow_fallback:
            self.surrogate.status = "fallback"
            self.surrogate.reason = "显式启用本地确定性回退"
        else:
            try:
                import optuna as optuna_module

                optuna_module.logging.set_verbosity(optuna_module.logging.WARNING)
                self.studies = {
                    objective: optuna_module.create_study(
                        direction="maximize",
                        sampler=optuna_module.samplers.TPESampler(seed=self.resolved_seed + index),
                    )
                    for index, objective in enumerate(("sharpe", "annual_return"))
                }
                self.optuna_module = optuna_module
            except Exception as exc:
                raise RuntimeError(
                    "策略实验室需要 Optuna；请重新构建 Docker 镜像安装完整依赖"
                ) from exc

    def _init_counters(self) -> None:
        self.observed = []
        self.seen = set()
        self.started = time.monotonic()
        self.warmup = min(50, max(10, self.trial_limit))
        self.attempt_limit = max(20, math.ceil(self.trial_limit / self.resolved_batch_size) * 2)
        self.evaluated = 0
        self.attempts = 0
        self.duplicates = 0
        self.direct_trials = 0
        self.surrogate_trials = 0
        self.stop_reason = "completed"
        self.best_scores = {"sharpe": float("-inf"), "annual_return": float("-inf")}
        self.last_improvement = 0
        self.fidelity_counts = {"coarse": 0, "medium": 0, "full": 0}
        self.stage_durations = {"search": 0.0, "coarse": 0.0, "medium": 0.0, "full": 0.0}
        self.evaluation_seconds = {"search": 0.0, "medium": 0.0, "full": 0.0}
        self.candidate_generation_seconds = 0.0
        self.surrogate_seconds = 0.0
        self.proposal_attempts = 0
        self.complexity_rejections = 0
        self.preflight_skipped = 0
        self.max_proposal_multiplier = 1

    def _proposal_multiplier(self) -> int:
        """Adapt proposal oversampling to the observed duplicate rate."""

        if self.proposal_attempts < 20:
            return 4
        duplicate_rate = self.duplicates / self.proposal_attempts
        if duplicate_rate < 0.25:
            return 4
        if duplicate_rate < 0.5:
            return 5
        if duplicate_rate < 0.75:
            return 6
        if duplicate_rate < 0.9:
            return 6
        return 8

    def _proposal_attempt_budget(self, target: int) -> int:
        multiplier = self._proposal_multiplier()
        self.max_proposal_multiplier = max(self.max_proposal_multiplier, multiplier)
        return max(target + 8, target * multiplier)

    def _build_candidate(self, generator: object) -> StrategyCandidate:
        candidate_started = time.perf_counter()
        try:
            return self.candidate_builder(self.request, generator)
        finally:
            self.candidate_generation_seconds += time.perf_counter() - candidate_started

    def _propose_optuna_candidates(
        self, objective_name: str, target: int
    ) -> list[tuple[Any, StrategyCandidate]]:
        proposals: list[tuple[Any, StrategyCandidate]] = []
        proposal_hashes: set[str] = set()
        max_attempts = self._proposal_attempt_budget(target)
        local_attempts = 0
        while len(proposals) < target and local_attempts < max_attempts:
            trial = self.studies[objective_name].ask()
            local_attempts += 1
            self.proposal_attempts += 1
            try:
                candidate = self._build_candidate(_TrialAdapter(trial))
            except Exception:
                self.studies[objective_name].tell(
                    trial,
                    state=self.optuna_module.trial.TrialState.PRUNED,
                )
                continue
            digest = candidate.candidate_hash
            if digest in self.seen or digest in proposal_hashes:
                self.duplicates += 1
                self.studies[objective_name].tell(
                    trial,
                    state=self.optuna_module.trial.TrialState.PRUNED,
                )
                continue
            if candidate.complexity > self.request.max_complexity:
                self.complexity_rejections += 1
                self.studies[objective_name].tell(
                    trial,
                    state=self.optuna_module.trial.TrialState.PRUNED,
                )
                continue
            proposal_hashes.add(digest)
            proposals.append((trial, candidate))
        return proposals

    def _propose_random_candidates(self, target: int) -> list[tuple[Any, StrategyCandidate]]:
        proposals: list[tuple[Any, StrategyCandidate]] = []
        proposal_hashes: set[str] = set()
        local_attempts = 0
        max_attempts = self._proposal_attempt_budget(target)
        while len(proposals) < target and local_attempts < max_attempts:
            local_attempts += 1
            self.proposal_attempts += 1
            candidate = self._build_candidate(self.rng)
            digest = candidate.candidate_hash
            if digest in self.seen or digest in proposal_hashes:
                self.duplicates += 1
                continue
            if candidate.complexity > self.request.max_complexity:
                self.complexity_rejections += 1
                continue
            proposal_hashes.add(digest)
            proposals.append((None, candidate))
        return proposals

    def _rank_proposals(
        self,
        objective: str,
        proposals: list[tuple[Any, StrategyCandidate]],
        desired: int,
    ) -> list[tuple[Any, StrategyCandidate]]:
        predictions = self.surrogate.predict([candidate for _, candidate in proposals])
        ranked_indexes = sorted(
            range(len(proposals)),
            key=lambda index: (predictions[index], -index),
            reverse=True,
        )
        selected_indexes = ranked_indexes[:desired]
        if len(ranked_indexes) > desired and self.rng.random() < 0.2:
            selected_indexes[-1] = self.rng.choice(ranked_indexes[desired:])
        selected_set = set(selected_indexes)
        for index, (trial, _candidate) in enumerate(proposals):
            if index not in selected_set:
                self.studies[objective].tell(
                    trial, state=self.optuna_module.trial.TrialState.PRUNED
                )
        self.surrogate_trials += len(selected_indexes)
        return [proposals[index] for index in selected_indexes]

    def _propose_batch(self, objective: str, desired: int) -> list[tuple[Any, StrategyCandidate]]:
        proposals: list[tuple[Any, StrategyCandidate]] = []
        if self.optuna_module is not None and self.evaluated >= self.warmup:
            surrogate_started = time.perf_counter()
            self.surrogate.fit(self.observed, objective)
            self.surrogate_seconds += time.perf_counter() - surrogate_started
            proposal_count = max(8, desired * self._proposal_multiplier())
            proposals = self._propose_optuna_candidates(objective, proposal_count)
            if proposals:
                proposals = self._rank_proposals(objective, proposals, desired)
        if not proposals:
            self.direct_trials += desired
            proposals = (
                self._propose_optuna_candidates(objective, desired)
                if self.optuna_module is not None
                else self._propose_random_candidates(desired)
            )
        return proposals

    def _accept_proposals(
        self,
        objective: str,
        proposals: list[tuple[Any, StrategyCandidate]],
    ) -> list[tuple[Any, StrategyCandidate]]:
        accepted: list[tuple[Any, StrategyCandidate]] = []
        for trial, candidate in proposals:
            digest = candidate.candidate_hash
            if digest in self.seen:
                self.duplicates += 1
                if trial is not None and self.optuna_module is not None:
                    self.studies[objective].tell(
                        trial, state=self.optuna_module.trial.TrialState.PRUNED
                    )
                continue
            self.seen.add(digest)
            if candidate.complexity > self.request.max_complexity:
                if trial is not None and self.optuna_module is not None:
                    self.studies[objective].tell(
                        trial, state=self.optuna_module.trial.TrialState.PRUNED
                    )
                continue
            accepted.append((trial, candidate))
        return accepted

    def _evaluate_stage_batch(
        self, candidates: Sequence[StrategyCandidate], stage: str
    ) -> list[Mapping[str, object]]:
        evaluation_started = time.perf_counter()
        try:
            if self.batch_evaluator is not None:
                metrics = list(self.batch_evaluator(candidates, stage))
            elif stage in {"coarse", "medium", "full"} and self.fidelity_evaluator is not None:
                metrics = [self.fidelity_evaluator(candidate, stage) for candidate in candidates]
            else:
                metrics = [self.evaluator(candidate, stage) for candidate in candidates]
        finally:
            stage_key = stage if stage in self.evaluation_seconds else "search"
            self.evaluation_seconds[stage_key] += time.perf_counter() - evaluation_started
        if len(metrics) != len(candidates):
            raise RuntimeError("批量候选评估返回数量不一致")
        return [dict(item) for item in metrics]

    def _record_batch(
        self,
        objective: str,
        accepted: list[tuple[Any, StrategyCandidate]],
        metrics_batch: list[Mapping[str, object]],
        evaluation_stage: str,
    ) -> None:
        for (trial, candidate), raw_metrics in zip(accepted, metrics_batch, strict=True):
            candidate = candidate.with_metrics("search", raw_metrics)
            if evaluation_stage == "coarse":
                candidate = candidate.with_metrics("coarse", raw_metrics)
            self.evaluated += 1
            if raw_metrics.get("preflight_skipped") is True:
                self.preflight_skipped += 1
            if trial is not None and self.optuna_module is not None:
                self.studies[objective].tell(
                    trial,
                    _metric(raw_metrics, objective, -1e9),
                )
            passes_constraints = _passes_constraints(
                raw_metrics,
                self.request,
                min_trades=(
                    _fidelity_min_trades(self.request, "coarse") if self.use_fidelity else None
                ),
                enforce_max_drawdown=self.request.candidate_mode != "risk_only",
                allow_zero_execution=self.use_fidelity,
            )
            if passes_constraints:
                self.observed.append(candidate)
            improved = False
            eligible = not self.adaptive or passes_constraints
            for metric_name in self.best_scores:
                score = _metric(raw_metrics, metric_name)
                baseline = self.best_scores[metric_name]
                threshold = (
                    max(IMPROVEMENT_ABSOLUTE, abs(baseline) * IMPROVEMENT_RELATIVE)
                    if self.adaptive
                    else 1e-9
                )
                if (
                    eligible
                    and math.isfinite(score)
                    and (not math.isfinite(baseline) or score > baseline + threshold)
                ):
                    self.best_scores[metric_name] = score
                    improved = True
            if improved:
                self.last_improvement = self.evaluated
            if self.progress_callback is not None:
                self.progress_callback(self.evaluated, self.trial_limit, "searching")

    def _converged(self) -> bool:
        return (
            self.resolved_convergence_min_trials is not None
            and self.resolved_convergence_patience is not None
            and (not self.adaptive or bool(self.observed))
            and self.evaluated >= self.resolved_convergence_min_trials
            and self.evaluated - self.last_improvement >= self.resolved_convergence_patience
        )

    def _search_loop(self) -> None:
        search_started = time.perf_counter()
        while self.evaluated < self.trial_limit and self.attempts < self.attempt_limit:
            self.attempts += 1
            if self.abort_check is not None and self.abort_check():
                self.stop_reason = "cancelled"
                break
            if time.monotonic() - self.started >= self.request.timeout_seconds:
                self.stop_reason = "timeout"
                break
            objective = "sharpe" if self.evaluated % 2 == 0 else "annual_return"
            desired = min(self.resolved_batch_size, self.trial_limit - self.evaluated)
            proposals = self._propose_batch(objective, desired)
            accepted = self._accept_proposals(objective, proposals)
            if not accepted:
                continue
            evaluation_stage = "coarse" if self.use_fidelity else "search"
            metrics_batch = self._evaluate_stage_batch(
                [candidate for _, candidate in accepted], evaluation_stage
            )
            if evaluation_stage == "coarse":
                self.fidelity_counts["coarse"] += len(accepted)
            self._record_batch(objective, accepted, metrics_batch, evaluation_stage)
            if self._converged():
                self.stop_reason = "converged"
                if self.progress_callback is not None:
                    self.progress_callback(self.evaluated, self.trial_limit, "converged")
                break
        self.stage_durations["search"] = time.perf_counter() - search_started
        if self.use_fidelity:
            self.stage_durations["coarse"] = self.stage_durations["search"]
        if self.evaluated < self.trial_limit and self.stop_reason == "completed":
            self.stop_reason = "attempt_limit"

    def _refine_fidelity(self) -> None:
        self.final_observed = self.observed
        self.partial_observed = []
        if not (self.use_fidelity and self.observed):
            return
        medium_source, medium_observed = self._refine_medium()
        self._refine_full(medium_source, medium_observed)

    def _refine_medium(
        self,
    ) -> tuple[list[StrategyCandidate], list[StrategyCandidate]]:
        medium_limit = max(1, min(len(self.observed), math.ceil(len(self.observed) * 0.35)))
        if self.adaptive:
            medium_limit = min(medium_limit, MEDIUM_LIMIT)
        medium_source = (
            _balanced_candidates(self.observed, "search", medium_limit)
            if self.adaptive
            else _rank_candidates(self.observed, "search")[:medium_limit]
        )
        if self.checkpoint_retention_callback is not None:
            self.checkpoint_retention_callback(medium_source)
        medium_observed: list[StrategyCandidate] = []
        medium_started = time.perf_counter()
        for offset in range(0, len(medium_source), self.resolved_batch_size):
            chunk = medium_source[offset : offset + self.resolved_batch_size]
            if self.abort_check is not None and self.abort_check():
                self.stop_reason = "cancelled"
                break
            if time.monotonic() - self.started >= self.request.timeout_seconds:
                self.stop_reason = "timeout"
                break
            metrics_batch = self._evaluate_stage_batch(chunk, "medium")
            self.fidelity_counts["medium"] += len(chunk)
            for index, (candidate, metrics) in enumerate(
                zip(chunk, metrics_batch, strict=True), start=offset + 1
            ):
                enriched = candidate.with_metrics("medium", metrics)
                if _passes_constraints(
                    metrics,
                    self.request,
                    min_trades=_fidelity_min_trades(self.request, "medium"),
                    enforce_max_drawdown=self.request.candidate_mode != "risk_only",
                ):
                    medium_observed.append(enriched)
                if self.progress_callback is not None:
                    self.progress_callback(index, len(medium_source), "refining_medium")
        self.stage_durations["medium"] = time.perf_counter() - medium_started
        return medium_source, medium_observed

    def _refine_full(
        self,
        medium_source: list[StrategyCandidate],
        medium_observed: list[StrategyCandidate],
    ) -> None:
        full_source = medium_observed or medium_source
        full_limit = max(1, min(len(full_source), math.ceil(len(self.observed) * 0.15)))
        full_stage = "medium" if medium_observed else "search"
        if self.adaptive:
            full_limit = min(full_limit, FULL_LIMIT)
        full_candidates = (
            _balanced_candidates(full_source, full_stage, full_limit)
            if self.adaptive
            else _rank_candidates(full_source, full_stage)[:full_limit]
        )
        if self.checkpoint_retention_callback is not None:
            self.checkpoint_retention_callback(full_candidates)
        full_observed: list[StrategyCandidate] = []
        full_evaluated_count = 0
        full_started = time.perf_counter()
        for offset in range(0, len(full_candidates), self.resolved_batch_size):
            chunk = full_candidates[offset : offset + self.resolved_batch_size]
            if self.abort_check is not None and self.abort_check():
                self.stop_reason = "cancelled"
                break
            if time.monotonic() - self.started >= self.request.timeout_seconds:
                self.stop_reason = "timeout"
                break
            metrics_batch = self._evaluate_stage_batch(chunk, "full")
            self.fidelity_counts["full"] += len(chunk)
            full_evaluated_count += len(chunk)
            for index, (candidate, metrics) in enumerate(
                zip(chunk, metrics_batch, strict=True), start=offset + 1
            ):
                enriched = candidate.with_metrics("full", metrics)
                if _passes_constraints(
                    metrics,
                    self.request,
                    enforce_max_drawdown=self.request.candidate_mode != "risk_only",
                ):
                    full_observed.append(enriched)
                if self.progress_callback is not None:
                    self.progress_callback(index, len(full_candidates), "refining_full")
        self.stage_durations["full"] = time.perf_counter() - full_started
        self.final_observed = full_observed
        if self.stop_reason == "timeout" and full_evaluated_count < len(full_candidates):
            self.partial_observed = full_candidates[full_evaluated_count:]

    @staticmethod
    def _ranking_metrics(candidate: StrategyCandidate) -> Mapping[str, object]:
        return (
            candidate.metrics.get("full")
            or candidate.metrics.get("medium")
            or candidate.metrics.get("search", {})
        )

    @staticmethod
    def _partial_metrics(candidate: StrategyCandidate) -> Mapping[str, object]:
        return (
            candidate.metrics.get("medium")
            or candidate.metrics.get("coarse")
            or candidate.metrics.get("search", {})
        )

    def _rank_results(
        self,
    ) -> tuple[
        tuple[StrategyCandidate, ...],
        tuple[StrategyCandidate, ...],
        tuple[StrategyCandidate, ...],
        tuple[StrategyCandidate, ...],
    ]:
        by_sharpe = _ranked_by(
            self.final_observed,
            metrics=self._ranking_metrics,
            primary="sharpe",
            secondary="annual_return",
        )
        by_return = _ranked_by(
            self.final_observed,
            metrics=self._ranking_metrics,
            primary="annual_return",
            secondary="sharpe",
        )
        partial_by_sharpe = _ranked_by(
            self.partial_observed,
            metrics=self._partial_metrics,
            primary="sharpe",
            secondary="annual_return",
        )
        partial_by_return = _ranked_by(
            self.partial_observed,
            metrics=self._partial_metrics,
            primary="annual_return",
            secondary="sharpe",
        )
        return by_sharpe, by_return, partial_by_sharpe, partial_by_return

    def _stage_throughput(self) -> dict[str, float]:
        return {
            key: (
                float(
                    self.evaluated
                    if key == "search" and not self.use_fidelity
                    else self.fidelity_counts["coarse"]
                    if key == "search" and self.use_fidelity
                    else self.fidelity_counts.get(key, 0)
                )
                / duration
                if duration > 0
                else 0.0
            )
            for key, duration in self.stage_durations.items()
        }

    def _build_metadata(self) -> dict[str, object]:
        return {
            "algorithm": (
                "risk_only_seeded_random"
                if self.risk_only_sampling
                else "optuna_tpe_lightgbm_surrogate"
                if self.optuna_module is not None
                else "seeded_random_fallback"
            ),
            "algorithm_version": "1",
            "seed": self.resolved_seed,
            "fallback_enabled": self.allow_fallback,
            "risk_only_sampling": self.risk_only_sampling,
            "evaluation_workers": self.resolved_evaluation_workers,
            "evaluation_batch_size": self.resolved_batch_size,
            "evaluation_mode": self.evaluation_mode
            or ("batch" if self.batch_evaluator is not None else "serial"),
            "research_search_policy": self.request.research_search_policy,
            "max_trials": self.trial_limit,
            "attempts": self.attempts,
            "attempt_limit": self.attempt_limit,
            "requested_trials": self.trial_limit,
            "evaluated_trials": self.evaluated,
            "unique_evaluated_trials": self.evaluated,
            "valid_candidates": len(self.observed),
            "duplicate_trials": self.duplicates,
            "direct_trials": self.direct_trials,
            "surrogate_trials": self.surrogate_trials,
            "surrogate_fit_count": self.surrogate.fit_count,
            "surrogate_status": self.surrogate.status,
            "surrogate_enabled": self.surrogate.status == "enabled",
            "surrogate_reason": self.surrogate.reason,
            "validation_candidates": self.validation_limit,
            "holdout_candidates": self.holdout_limit,
            "convergence_enabled": bool(self.convergence_enabled),
            "convergence_min_trials": self.resolved_convergence_min_trials,
            "convergence_patience": self.resolved_convergence_patience,
            "multifidelity_plan": [
                {"name": "coarse", "data_fraction": 0.25, "keep_ratio": None},
                {"name": "medium", "data_fraction": 0.5, "keep_ratio": 0.35},
                {"name": "full", "data_fraction": 1.0, "keep_ratio": 0.15},
            ],
            "stop_reason": self.stop_reason,
            "fidelity_evaluations": self.fidelity_counts,
            "promoted_to_medium": self.fidelity_counts["medium"],
            "promoted_to_full": self.fidelity_counts["full"],
            "final_valid_candidates": len(self.final_observed),
            "partial_candidate_count": len(self.partial_observed),
            "partial_candidates_qualified": False,
            "stage_durations_seconds": self.stage_durations,
            "coarse_seconds": self.stage_durations["coarse"],
            "candidate_generation_seconds": self.candidate_generation_seconds,
            "proposal_attempts": self.proposal_attempts,
            "unique_proposal_rate": (
                self.evaluated / self.proposal_attempts if self.proposal_attempts > 0 else 0.0
            ),
            "complexity_rejections": self.complexity_rejections,
            "max_proposal_multiplier": self.max_proposal_multiplier,
            "preflight_skipped": self.preflight_skipped,
            "surrogate_refit_interval": self.surrogate.refit_interval,
            "surrogate_seconds": self.surrogate_seconds,
            "evaluation_durations_seconds": self.evaluation_seconds,
            "stage_throughput_per_second": self._stage_throughput(),
        }
