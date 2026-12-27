"""TPE and optional LightGBM-assisted search over valid strategy candidates."""

from __future__ import annotations

import hashlib
import math
import os
import time as time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .candidates import build_random_candidate
from .models import DiscoveryRequest, StrategyCandidate

BatchEvaluator = Callable[[Sequence[StrategyCandidate], str], Sequence[Mapping[str, object]]]
CheckpointRetentionCallback = Callable[[Sequence[StrategyCandidate]], None]


def _metric(metrics: Mapping[str, object], key: str, default: float = float("-inf")) -> float:
    try:
        raw = metrics.get(key, default)
        value = float(raw) if isinstance(raw, (int, float)) else float(str(raw))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _flatten(value: object, prefix: str = "") -> dict[str, float]:
    if isinstance(value, Mapping):
        result: dict[str, float] = {}
        for key in sorted(value, key=str):
            child = f"{prefix}.{key}" if prefix else str(key)
            result.update(_flatten(value[key], child))
        return result
    if isinstance(value, (list, tuple)):
        result = {f"{prefix}.__len__": float(len(value))}
        for index, item in enumerate(value):
            result.update(_flatten(item, f"{prefix}[{index}]"))
        return result
    if isinstance(value, bool):
        return {prefix: 1.0 if value else 0.0}
    try:
        number = float(value) if isinstance(value, (int, float)) else float(str(value))
    except (TypeError, ValueError):
        number = float("nan")
    if math.isfinite(number):
        return {prefix: number}
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]
    return {prefix: int(digest, 16) / float(16**12)}


class _TrialAdapter:
    def __init__(self, trial: Any) -> None:
        self._trial = trial
        self._counter = 0

    def _name(self) -> str:
        name = f"candidate_choice_{self._counter}"
        self._counter += 1
        return name

    def choice(self, values: Sequence[object]) -> object:
        options = list(values)
        if not options:
            return None
        index = self._trial.suggest_int(self._name(), 0, len(options) - 1)
        return options[int(index)]


class _LightGBMSurrogate:
    """Predict search-period scores only; never replaces real backtests."""

    _REFIT_INTERVAL = 25

    def __init__(self, *, strict: bool = False) -> None:
        self._model: Any = None
        self._feature_names: list[str] = []
        self._models: dict[str, Any] = {}
        self._feature_names_by_objective: dict[str, tuple[str, ...]] = {}
        self._fitted_counts: dict[str, int] = {}
        self._feature_cache: dict[str, dict[str, float]] = {}
        self._fit_count = 0
        self._strict = strict
        self.status = "unavailable"
        self.reason = ""

    @property
    def fit_count(self) -> int:
        return self._fit_count

    @property
    def refit_interval(self) -> int:
        return self._REFIT_INTERVAL

    def _features(self, candidate: StrategyCandidate) -> dict[str, float]:
        cached = self._feature_cache.get(candidate.candidate_hash)
        if cached is not None:
            return cached
        features = _flatten(candidate.to_config())
        self._feature_cache[candidate.candidate_hash] = features
        return features

    def fit(self, candidates: Sequence[StrategyCandidate], objective: str) -> bool:
        # 先放下上一轮的模型：objective 是逐轮交替的，本轮任何一条失败分支退出时，
        # 留着上一个目标训出的模型会让 predict 拿它给候选排序——特征名相同就完全不
        # 报错，只是"谁拿到真实回测"悄悄换了人。清空后 predict 返回 -inf，按无建议处理。
        self._model = None
        if len(candidates) < 10:
            self.status = "warming_up"
            self.reason = "有效样本不足"
            return False
        try:
            import lightgbm as lgb
            import numpy as np
        except Exception as exc:
            if self._strict:
                raise RuntimeError(
                    "策略实验室需要 LightGBM；请重新构建 Docker 镜像安装完整依赖"
                ) from exc
            self.status = "fallback"
            self.reason = f"LightGBM 不可用: {exc}"
            return False
        objective = str(objective)
        rows = [self._features(candidate) for candidate in candidates]
        feature_names = tuple(sorted({key for row in rows for key in row}))
        if self._reuse_recent_model(candidates, objective, feature_names):
            return True
        self._feature_names = list(feature_names)
        targets = np.asarray(
            [
                _metric(candidate.metrics.get("search", {}), objective, 0.0)
                for candidate in candidates
            ],
            dtype=float,
        )
        if not self._feature_names or float(np.nanstd(targets)) <= 1e-12:
            self.status = "fallback"
            self.reason = "评分没有足够变化"
            return False
        matrix = np.asarray(
            [[row.get(key, 0.0) for key in self._feature_names] for row in rows], dtype=float
        )
        model = self._train_model(lgb, matrix, targets, feature_names)
        if model is None:
            return False
        self._model = model
        self._models[objective] = model
        self._feature_names_by_objective[objective] = feature_names
        self._fitted_counts[objective] = len(candidates)
        self._fit_count += 1
        self.status = "enabled"
        self.reason = ""
        return True

    def _reuse_recent_model(
        self,
        candidates: Sequence[StrategyCandidate],
        objective: str,
        feature_names: tuple[str, ...],
    ) -> bool:
        """特征未变且样本增量不足时复用上一轮模型。"""

        previous_model = self._models.get(objective)
        previous_names = self._feature_names_by_objective.get(objective, ())
        previous_count = self._fitted_counts.get(objective, 0)
        if (
            previous_model is not None
            and feature_names == previous_names
            and len(candidates) - previous_count < self._REFIT_INTERVAL
        ):
            self._model = previous_model
            self._feature_names = list(previous_names)
            self.status = "enabled"
            self.reason = "复用最近 surrogate 模型"
            return True
        return False

    def _train_model(
        self,
        lgb: Any,
        matrix: Any,
        targets: Any,
        feature_names: tuple[str, ...],
    ) -> Any | None:
        """训练 LightGBM 代理模型；失败时按严格模式抛错或降级返回 None。"""

        try:
            dataset = lgb.Dataset(
                matrix,
                label=targets,
                feature_name=[f"feature_{index}" for index in range(len(feature_names))],
                free_raw_data=True,
            )
            return lgb.train(
                {
                    "objective": "regression",
                    "verbosity": -1,
                    "num_leaves": 15,
                    "learning_rate": 0.05,
                    "feature_fraction": 0.9,
                    "bagging_fraction": 0.9,
                    "bagging_freq": 1,
                    "num_threads": 1,
                },
                dataset,
                num_boost_round=60,
            )
        except Exception as exc:
            self._model = None
            if self._strict:
                raise RuntimeError("LightGBM surrogate 训练失败") from exc
            self.status = "fallback"
            self.reason = f"LightGBM 训练失败: {exc}"
            return None

    def predict(self, candidates: Sequence[StrategyCandidate]) -> list[float]:
        if self._model is None or not self._feature_names:
            return [float("-inf") for _ in candidates]
        try:
            import numpy as np

            matrix = np.asarray(
                [
                    [self._features(candidate).get(key, 0.0) for key in self._feature_names]
                    for candidate in candidates
                ],
                dtype=float,
            )
            return [float(value) for value in self._model.predict(matrix)]
        except Exception:
            return [float("-inf") for _ in candidates]


@dataclass(frozen=True)
class SearchResult:
    results_by_sharpe: tuple[StrategyCandidate, ...]
    results_by_return: tuple[StrategyCandidate, ...]
    search_metadata: Mapping[str, object]
    shortlist_by_sharpe: tuple[StrategyCandidate, ...] = ()
    shortlist_by_return: tuple[StrategyCandidate, ...] = ()
    partial_by_sharpe: tuple[StrategyCandidate, ...] = ()
    partial_by_return: tuple[StrategyCandidate, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "results_by_sharpe": [candidate.to_dict() for candidate in self.results_by_sharpe],
            "results_by_return": [candidate.to_dict() for candidate in self.results_by_return],
            "shortlist_by_sharpe": [candidate.to_dict() for candidate in self.shortlist_by_sharpe],
            "shortlist_by_return": [candidate.to_dict() for candidate in self.shortlist_by_return],
            "partial_by_sharpe": [candidate.to_dict() for candidate in self.partial_by_sharpe],
            "partial_by_return": [candidate.to_dict() for candidate in self.partial_by_return],
            "search_metadata": dict(self.search_metadata),
        }


class HybridSearchEngine:
    """Bounded, cancellable, reproducible strategy candidate search."""

    def search(
        self,
        request: DiscoveryRequest,
        *,
        candidate_builder: Callable[
            [DiscoveryRequest, object], StrategyCandidate
        ] = build_random_candidate,
        evaluator: Callable[[StrategyCandidate, str], Mapping[str, object]],
        batch_evaluator: BatchEvaluator | None = None,
        fidelity_evaluator: Callable[[StrategyCandidate, str], Mapping[str, object]] | None = None,
        checkpoint_retention_callback: CheckpointRetentionCallback | None = None,
        batch_size: int = 1,
        evaluation_workers: int = 1,
        evaluation_mode: str | None = None,
        convergence_min_trials: int | None = None,
        convergence_patience: int | None = None,
        convergence_enabled: bool | None = None,
        max_trials: int | None = None,
        seed: int | None = None,
        validation_limit: int = 50,
        holdout_limit: int = 20,
        progress_callback: Callable[[int, int, str], None] | None = None,
        abort_check: Callable[[], bool] | None = None,
    ) -> SearchResult:
        from .search_run import HybridSearchRun

        return HybridSearchRun(
            request,
            candidate_builder=candidate_builder,
            evaluator=evaluator,
            batch_evaluator=batch_evaluator,
            fidelity_evaluator=fidelity_evaluator,
            checkpoint_retention_callback=checkpoint_retention_callback,
            batch_size=batch_size,
            evaluation_workers=evaluation_workers,
            evaluation_mode=evaluation_mode,
            convergence_min_trials=convergence_min_trials,
            convergence_patience=convergence_patience,
            convergence_enabled=convergence_enabled,
            max_trials=max_trials,
            seed=seed,
            validation_limit=validation_limit,
            holdout_limit=holdout_limit,
            progress_callback=progress_callback,
            abort_check=abort_check,
        ).run()


def _resolve_convergence_parameter(
    value: int | None,
    trial_limit: int,
    *,
    default_ratio: float,
    default_floor: int,
) -> int | None:
    if value is None and trial_limit < 400:
        return None
    if value is None:
        resolved = max(default_floor, math.ceil(trial_limit * default_ratio))
    else:
        resolved = int(value)
    if resolved <= 0:
        return None
    return min(trial_limit, resolved)


def _passes_constraints(
    metrics: Mapping[str, object],
    request: DiscoveryRequest,
    *,
    min_trades: int | None = None,
    enforce_max_drawdown: bool = True,
    allow_zero_execution: bool = False,
) -> bool:
    if metrics.get("error"):
        return False
    if not math.isfinite(_metric(metrics, "annual_return")):
        return False
    try:
        raw_trades = metrics.get("total_trades", 0)
        trades = (
            int(raw_trades) if isinstance(raw_trades, (int, float)) else int(str(raw_trades or 0))
        )
    except (TypeError, ValueError):
        trades = 0
    # 一单都没成交的候选不参与排名：它是一条纯现金曲线（年化、夏普、回撤全是 0），
    # ``min_trades`` 设成 0 时会在真实候选普遍为负时登顶，还会经 ``best_scores`` 把
    # "什么都不做"当成最优解喂给 Optuna。买了却没卖的候选不在此列——那条曲线有真实
    # 浮动盈亏，是合法结果。指标缺失时 ``_metric`` 返回 -inf，按"无法判定"放行。
    # ``allow_zero_execution``：粗筛只看训练段前 25%，一笔信号都没落进那段是常态而不是
    # 候选的问题，所以筛选阶段不能用这条做终判（终判在 medium/full 与榜单上照旧生效）。
    if not allow_zero_execution:
        executed = _metric(metrics, "executed_buy_orders") + _metric(
            metrics, "executed_sell_orders"
        )
        if math.isfinite(executed) and executed <= 0:
            return False
    if trades < (request.min_trades if min_trades is None else min_trades):
        return False
    if enforce_max_drawdown and request.max_drawdown is not None:
        drawdown = abs(_metric(metrics, "max_drawdown", float("inf")))
        if not math.isfinite(drawdown) or drawdown > request.max_drawdown:
            return False
    if (
        request.max_turnover is not None
        and _metric(metrics, "turnover", float("inf")) > request.max_turnover
    ):
        return False
    return True


def _fallback_enabled() -> bool:
    value = os.getenv("AQUEST_DISCOVERY_ALLOW_FALLBACK", "0")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _fidelity_min_trades(request: DiscoveryRequest, fidelity: str) -> int:
    fraction = {"coarse": 0.25, "medium": 0.5}.get(fidelity, 1.0)
    return min(request.min_trades, max(1, math.ceil(request.min_trades * fraction)))


def _assert_ml_dependencies() -> None:
    try:
        import lightgbm  # noqa: F401
        import optuna  # noqa: F401
    except Exception as exc:
        raise RuntimeError(
            "策略实验室需要 Optuna 和 LightGBM；请重新构建 Docker 镜像安装完整依赖"
        ) from exc


def _rank_candidates(
    candidates: Sequence[StrategyCandidate], stage: str
) -> list[StrategyCandidate]:
    return sorted(
        candidates,
        key=lambda item: (
            _metric(item.metrics.get(stage, {}), "sharpe"),
            _metric(item.metrics.get(stage, {}), "annual_return"),
            -item.complexity,
        ),
        reverse=True,
    )


def _balanced_candidates(
    candidates: Sequence[StrategyCandidate], stage: str, limit: int
) -> list[StrategyCandidate]:
    """Alternate objective boards, retaining deterministic unique identities."""
    boards = [
        sorted(
            candidates,
            key=lambda c: (
                -_metric(c.metrics.get(stage, {}), objective),
                -_metric(c.metrics.get(stage, {}), secondary),
                c.candidate_hash,
            ),
        )
        for objective, secondary in (("annual_return", "sharpe"), ("sharpe", "annual_return"))
    ]
    selected: list[StrategyCandidate] = []
    seen: set[str] = set()
    for pair in zip(*boards, strict=True):
        for candidate in pair:
            if candidate.candidate_hash not in seen:
                seen.add(candidate.candidate_hash)
                selected.append(candidate)
                if len(selected) >= limit:
                    return selected
    return selected
