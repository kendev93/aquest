"""Per-candidate config building and portfolio evaluation for strategy discovery."""

from __future__ import annotations

import pickle
from collections.abc import Mapping
from dataclasses import replace
from typing import Protocol

from aquest.portfolio_backtest.models import (
    PortfolioBacktestConfig,
    PortfolioBacktestReport,
)
from aquest.portfolio_backtest.service import (
    PortfolioBacktestService,
    SimulationCheckpoint,
)
from aquest.web.schemas import PortfolioBacktestRequest
from aquest.web.schemas.portfolio import PortfolioRiskParameters

from .discovery_support import _fidelity_end, _number, _turnover
from .fingerprints import trade_fingerprint
from .models import DiscoveryRequest, StrategyCandidate
from .snapshot import DiscoverySnapshot

_RISK_PARAMETER_FIELDS = frozenset(PortfolioRiskParameters.model_fields)
_PERFORMANCE_METRIC_KEYS = (
    "total_return",
    "annual_return",
    "sharpe",
    "sortino",
    "calmar",
    "max_drawdown",
    "max_dd_duration",
    "total_trades",
    "win_rate",
    "win_trades",
    "lose_trades",
    "rejected_trades",
    "payoff_ratio",
    "profit_factor",
    "avg_win",
    "avg_loss",
    "max_win",
    "max_loss",
    "avg_holding_days",
    "volatility",
    "executed_buy_orders",
    "executed_sell_orders",
    "rejected_buy_orders",
    "rejected_sell_orders",
    "buy_turnover",
    "sell_turnover",
    "buy_transaction_costs",
    "sell_transaction_costs",
)


def _resolve_checkpoint(
    checkpoint: Mapping[str, object] | SimulationCheckpoint | None,
) -> tuple[SimulationCheckpoint | None, bool, bool]:
    """解析传入的检查点，返回（检查点, 是否尝试续跑, 解析失败是否降级）。"""

    resume_attempted = checkpoint is not None
    try:
        if isinstance(checkpoint, Mapping):
            return SimulationCheckpoint.from_dict(checkpoint), resume_attempted, False
        if isinstance(checkpoint, SimulationCheckpoint):
            return checkpoint, resume_attempted, False
    except Exception:
        return None, resume_attempted, resume_attempted
    return None, resume_attempted, False


def _normalize_candidate_report(
    report: object,
) -> tuple[Mapping[str, object], str] | None:
    """统一两种回测返回形态，提取业绩字典与数据指纹。"""

    if isinstance(report, dict):
        performance_value = report.get("performance")
        performance: Mapping[str, object] = (
            performance_value if isinstance(performance_value, Mapping) else report
        )
        return performance, str(report.get("data_fingerprint") or "")
    if isinstance(report, PortfolioBacktestReport):
        return report.performance, report.data_fingerprint
    return None


def _collect_candidate_metrics(
    report: object,
    performance: Mapping[str, object],
    config: PortfolioBacktestConfig,
    *,
    captured_checkpoint: SimulationCheckpoint | None,
    checkpoint_resume_attempted: bool,
    checkpoint_fallback: bool,
    data_fingerprint: str,
) -> dict[str, object]:
    """把回测报告整理成候选指标字典，并记录检查点与指纹元信息。"""

    metrics: dict[str, object] = {key: performance.get(key) for key in _PERFORMANCE_METRIC_KEYS}
    if isinstance(report, PortfolioBacktestReport):
        metrics["turnover"] = _turnover(report, config.initial_cash)
        trades: object = report.trades
        diagnostic: object = report.diagnostic
    elif isinstance(report, dict):
        metrics["turnover"] = _number(report.get("turnover"))
        trades = report.get("trades")
        diagnostic = report.get("diagnostic")
    else:
        raise TypeError("组合回测返回结果无效")
    metrics["trade_fingerprint"] = trade_fingerprint(trades)
    metrics["preflight_skipped"] = diagnostic == "预检无可交易候选"
    if captured_checkpoint is not None:
        metrics["_simulation_checkpoint"] = captured_checkpoint.to_dict()
    if checkpoint_resume_attempted:
        metrics["_checkpoint_resume_attempted"] = True
    if checkpoint_fallback:
        metrics["_checkpoint_fallback"] = True
    metrics["data_fingerprint"] = data_fingerprint
    return metrics


class PortfolioServiceLike(Protocol):
    def run(
        self, config: PortfolioBacktestConfig
    ) -> PortfolioBacktestReport | dict[str, object]: ...


class _DiscoveryEvaluationMixin:
    """Shared evaluation pipeline used by the strategy discovery service."""

    _portfolio_service: PortfolioServiceLike
    _discovery_snapshot: DiscoverySnapshot | None
    _risk_config_template: tuple[bytes, PortfolioBacktestConfig] | None

    def _candidate_config(
        self, payload: dict[str, object], *, reuse_risk_template: bool
    ) -> PortfolioBacktestConfig:
        if not reuse_risk_template:
            return PortfolioBacktestRequest.model_validate(payload).to_config()

        try:
            # Preserve input types in the key rather than letting JSON coerce mapping keys.
            fixed_key = pickle.dumps(
                {k: v for k, v in payload.items() if k not in _RISK_PARAMETER_FIELDS},
                protocol=pickle.HIGHEST_PROTOCOL,
            )
        except (pickle.PickleError, TypeError, ValueError):
            return PortfolioBacktestRequest.model_validate(payload).to_config()

        template = self._risk_config_template
        if template is not None and template[0] == fixed_key:
            try:
                risk = PortfolioRiskParameters.model_validate(
                    {k: v for k, v in payload.items() if k in _RISK_PARAMETER_FIELDS}
                )
                # The dataclass still enforces the relationships between risk fields.
                return replace(template[1], **risk.model_dump())
            except ValueError:
                # Preserve the full request's validation and error contract.
                pass

        config = PortfolioBacktestRequest.model_validate(payload).to_config()
        # With an independent sell rule, changing risk cannot remove the last exit.
        if config.sell_rule is not None:
            self._risk_config_template = fixed_key, config
        return config

    def _run_candidate_report(
        self,
        config: PortfolioBacktestConfig,
        request: DiscoveryRequest,
        *,
        fidelity: str | None,
        checkpoint_value: SimulationCheckpoint | None,
    ) -> tuple[PortfolioBacktestReport | dict[str, object], SimulationCheckpoint | None, bool]:
        """运行组合回测，返回（报告, 捕获的检查点, 是否触发检查点降级）。"""

        captured_checkpoint: SimulationCheckpoint | None = None
        checkpoint_fallback = False
        report: PortfolioBacktestReport | dict[str, object]
        if self._discovery_snapshot is not None and isinstance(
            self._portfolio_service, PortfolioBacktestService
        ):
            reuse_candidate_contexts = request.candidate_mode == "risk_only"
            contexts = self._discovery_snapshot.contexts_for_config(
                config,
                reuse_candidate_contexts=reuse_candidate_contexts,
            )

            def capture_checkpoint(value: SimulationCheckpoint) -> None:
                nonlocal captured_checkpoint
                captured_checkpoint = value

            checkpoint_callback = (
                capture_checkpoint if fidelity in {"coarse", "medium", "full"} else None
            )
            try:
                report = self._portfolio_service.run_prepared_metrics(
                    config,
                    contexts,
                    total_candidates=self._discovery_snapshot.total_candidates,
                    checkpoint=checkpoint_value,
                    precompute_ranked_candidates=reuse_candidate_contexts,
                    checkpoint_callback=checkpoint_callback,
                )
            except Exception:
                if checkpoint_value is None:
                    raise
                checkpoint_fallback = True
                captured_checkpoint = None
                report = self._portfolio_service.run_prepared_metrics(
                    config,
                    contexts,
                    total_candidates=self._discovery_snapshot.total_candidates,
                    checkpoint=None,
                    precompute_ranked_candidates=reuse_candidate_contexts,
                    checkpoint_callback=checkpoint_callback,
                )
        else:
            report = self._portfolio_service.run(config)
        return report, captured_checkpoint, checkpoint_fallback

    def _evaluate_candidate(
        self,
        candidate: StrategyCandidate,
        request: DiscoveryRequest,
        split: str,
        *,
        fidelity: str | None = None,
        checkpoint: Mapping[str, object] | SimulationCheckpoint | None = None,
        data_fingerprint_holder: list[str] | None = None,
    ) -> Mapping[str, object]:
        split_config = request.splits.get(split)
        if not split_config:
            return {"error": f"缺少 {split} 时间区间", "annual_return": float("nan")}
        start_text = str(split_config.get("start_date") or "")
        end_text = str(split_config.get("end_date") or "")
        if split == "search" and fidelity in {"coarse", "medium"}:
            end_text = _fidelity_end(start_text, end_text, fidelity)
        payload = candidate.to_config()
        payload["start_date"] = start_text
        payload["end_date"] = end_text
        checkpoint_value, checkpoint_resume_attempted, checkpoint_fallback = _resolve_checkpoint(
            checkpoint
        )
        try:
            config = self._candidate_config(
                payload,
                reuse_risk_template=(
                    request.candidate_mode == "risk_only" and candidate.preserve_base_config
                ),
            )
            report, captured_checkpoint, run_fallback = self._run_candidate_report(
                config,
                request,
                fidelity=fidelity,
                checkpoint_value=checkpoint_value,
            )
            checkpoint_fallback = checkpoint_fallback or run_fallback
        except Exception as exc:  # noqa: BLE001 - isolate one candidate
            return {
                "error": str(exc),
                "annual_return": float("nan"),
                "total_return": float("nan"),
                "sharpe": float("nan"),
                "total_trades": 0,
            }
        normalized = _normalize_candidate_report(report)
        if normalized is None:
            return {"error": "组合回测返回结果无效", "annual_return": float("nan")}
        performance, data_fingerprint = normalized
        if data_fingerprint and data_fingerprint_holder is not None:
            data_fingerprint_holder[0] = data_fingerprint
        return _collect_candidate_metrics(
            report,
            performance,
            config,
            captured_checkpoint=captured_checkpoint,
            checkpoint_resume_attempted=checkpoint_resume_attempted,
            checkpoint_fallback=checkpoint_fallback,
            data_fingerprint=data_fingerprint,
        )
