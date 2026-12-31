"""Batch strategy suitability evaluation endpoints."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Protocol, cast

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from aquest.concurrency import HEAVY_RESEARCH_EXCLUSIVE_GROUP
from aquest.market_data.models import DataStoreStatus
from aquest.screening.jobs import (
    ActiveJobConflictError,
    JobState,
    TaskCancelledError,
    TaskUserError,
)
from aquest.strategy_fitness.models import StrategyFitnessConfig, StrategyFitnessReport
from aquest.strategy_fitness.service import (
    StrategyFitnessProgressCallback,
    StrategyFitnessService,
)
from aquest.web.app_errors import TaskFailedError

from ..backtest_history import save_completed_backtest_history, utc_now
from ..date_ranges import resolve_date_range
from ..market_source import resolve_market_status
from ..schemas import StrategyFitnessRequest
from ._deps import job_runner as _runner
from ._deps import market_store as _store
from ._deps import require_universe_file
from ._errors import store_guard

router = APIRouter(prefix="/strategy-fitness", tags=["strategy-fitness"])


class StrategyFitnessServiceLike(Protocol):
    def run(
        self,
        config: StrategyFitnessConfig,
        progress_callback: StrategyFitnessProgressCallback | None = None,
    ) -> StrategyFitnessReport | dict[str, object]: ...


def _service(request: Request) -> StrategyFitnessServiceLike:
    return cast(
        StrategyFitnessService | StrategyFitnessServiceLike,
        request.app.state.strategy_fitness_service,
    )


def _resolve_payload_dates(
    payload: StrategyFitnessRequest,
    status_snapshot: DataStoreStatus,
) -> StrategyFitnessRequest:
    if payload.start_date is not None or payload.end_date is not None:
        return payload.model_copy(update={"date_mode": "custom"})
    start_date, end_date = resolve_date_range(
        mode=payload.date_mode,
        requested_start=payload.start_date,
        requested_end=payload.end_date,
        available_start=status_snapshot.data_start,
        available_end=status_snapshot.data_end,
    )
    return payload.model_copy(update={"start_date": start_date, "end_date": end_date})


def _state_or_404(job_id: str, request: Request) -> JobState:
    state = _runner(request).get(job_id)
    if state is None or state.description != "策略适配性评估":
        raise HTTPException(status_code=404, detail="策略适配性评估任务不存在或已过期")
    return state


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def create_strategy_fitness(
    payload: StrategyFitnessRequest,
    request: Request,
) -> JSONResponse:
    try:
        if payload.universe == "custom" and payload.universe_file:
            require_universe_file(payload.universe_file)
        resolved_payload = (
            payload.model_copy(update={"date_mode": "custom"})
            if payload.start_date is not None and payload.end_date is not None
            else _resolve_payload_dates(payload, resolve_market_status(request))
        )
        config = resolved_payload.to_fitness_config()
        request_snapshot = cast(dict[str, object], resolved_payload.model_dump(mode="json"))
        job_id = uuid.uuid4().hex

        def run_fitness(progress: Callable[[int, int], None]) -> dict[str, object]:
            started_at = utc_now()

            def check_cancelled() -> None:
                if _runner(request).is_cancel_requested(job_id):
                    raise TaskCancelledError("策略适配性评估已取消")

            def report_progress(current: int, total: int) -> None:
                check_cancelled()
                progress(current, total)

            try:
                check_cancelled()
                service = _service(request)
                result = (
                    service.run(config, report_progress, check_cancelled=check_cancelled)
                    if isinstance(service, StrategyFitnessService)
                    else service.run(config, report_progress)
                )
            except ValueError as exc:
                raise TaskUserError(str(exc)) from exc
            result_payload = (
                result.to_dict() if isinstance(result, StrategyFitnessReport) else dict(result)
            )
            if not _runner(request).begin_result_save(job_id):
                raise TaskCancelledError("策略适配性评估已取消")
            finished_at = utc_now()
            save_completed_backtest_history(
                _store(request),
                history_id=job_id,
                backtest_type="strategy_fitness",
                request=request_snapshot,
                result=result_payload,
                started_at=started_at,
                finished_at=finished_at,
            )
            return result_payload

        job_id = _runner(request).submit_callable(
            run_fitness,
            description="策略适配性评估",
            job_id=job_id,
            exclusive_group=HEAVY_RESEARCH_EXCLUSIVE_GROUP,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": {"code": "validation_error", "message": str(exc)}},
        )
    except ActiveJobConflictError as exc:
        # 它是 RuntimeError 的子类，落到下面的兜底会变成 503「执行器暂不可用」；
        # 重活排队冲突要回 409，和其他路由保持一致。
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="任务执行器暂不可用") from exc
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"data": {"job_id": job_id, "status": "queued"}},
    )


@router.get("/history")
def strategy_fitness_history(request: Request) -> dict[str, object]:
    with store_guard("策略适配性历史暂不可用", include_runtime=False):
        return {"data": _store(request).list_backtest_history("strategy_fitness")}


@router.get("/history/{history_id}")
def strategy_fitness_history_detail(history_id: str, request: Request) -> dict[str, object]:
    with store_guard("策略适配性历史暂不可用", include_runtime=False):
        record = _store(request).read_backtest_history(history_id)
    if record is None or record.get("backtest_type") != "strategy_fitness":
        raise HTTPException(status_code=404, detail="策略适配性历史不存在")
    return {"data": record}


@router.delete("/history/{history_id}")
def delete_strategy_fitness_history(history_id: str, request: Request) -> dict[str, object]:
    with store_guard("策略适配性历史暂不可用", include_runtime=True):
        deleted = _store(request).delete_backtest_history(
            history_id, backtest_type="strategy_fitness"
        )
    return {"data": {"deleted": deleted}}


@router.get("/{job_id}")
def strategy_fitness_status(job_id: str, request: Request) -> dict[str, object]:
    state = _state_or_404(job_id, request)
    snapshot = state.snapshot()
    snapshot["result"] = None
    return {"data": snapshot}


@router.post("/{job_id}/cancel")
def cancel_strategy_fitness(job_id: str, request: Request) -> dict[str, object]:
    _state_or_404(job_id, request)
    return {"data": {"cancelled": _runner(request).request_cancel(job_id)}}


@router.get("/{job_id}/results")
def strategy_fitness_results(job_id: str, request: Request) -> dict[str, object]:
    state = _state_or_404(job_id, request)
    if state.status == "failed":
        raise TaskFailedError(state.error or "策略适配性评估任务失败", job_id=job_id)
    if state.status != "completed" or state.result_payload is None:
        raise HTTPException(status_code=409, detail="策略适配性评估尚未完成")
    return {"data": state.result_payload}
