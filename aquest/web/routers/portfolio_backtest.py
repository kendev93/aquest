"""Dynamic ranked-slot portfolio backtest endpoints."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Protocol, cast

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from aquest.concurrency import HEAVY_RESEARCH_EXCLUSIVE_GROUP
from aquest.market_data.auto_sync import MARKET_SYNC_JOB_DESCRIPTIONS
from aquest.market_data.models import DataStoreStatus
from aquest.market_data.store import MarketDataStoreError
from aquest.portfolio_backtest.models import (
    PortfolioBacktestConfig,
    PortfolioBacktestReport,
)
from aquest.portfolio_backtest.service import (
    PortfolioBacktestProgressCallback,
    PortfolioBacktestService,
)
from aquest.screening.jobs import (
    ActiveJobConflictError,
    JobState,
    ProgressReporter,
    TaskCancelledError,
    TaskUserError,
)
from aquest.web.app_errors import TaskFailedError

from ..backtest_history import save_completed_backtest_history, utc_now
from ..date_ranges import resolve_date_range
from ..market_source import resolve_market_status
from ..schemas import PortfolioBacktestRequest
from ._deps import job_runner as _runner
from ._deps import market_store as _store
from ._deps import require_universe_file
from ._errors import store_guard

router = APIRouter(prefix="/portfolio-backtests", tags=["portfolio-backtests"])


class PortfolioBacktestServiceLike(Protocol):
    def run(
        self,
        config: PortfolioBacktestConfig,
        progress_callback: PortfolioBacktestProgressCallback | None = None,
    ) -> PortfolioBacktestReport | dict[str, object]: ...


def _service(request: Request) -> PortfolioBacktestServiceLike:
    return cast(
        PortfolioBacktestService | PortfolioBacktestServiceLike,
        request.app.state.portfolio_backtest_service,
    )


def _market_data_merge_in_progress(request: Request) -> bool:
    for job in _runner(request).active_snapshots(MARKET_SYNC_JOB_DESCRIPTIONS):
        metadata = job.get("metadata")
        details = metadata if isinstance(metadata, Mapping) else {}
        phase = str(details.get("phase") or job.get("phase") or "").lower()
        current_status = str(details.get("current_status") or "").lower()
        if phase in {"merging", "cleanup", "completed"} or current_status in {
            "merging",
            "completed",
        }:
            return True
    return False


def _resolve_payload_dates(
    payload: PortfolioBacktestRequest,
    status_snapshot: DataStoreStatus,
) -> PortfolioBacktestRequest:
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
    if state is None or state.description != "组合回测":
        raise HTTPException(status_code=404, detail="组合回测任务不存在或已过期")
    return state


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def create_portfolio_backtest(
    payload: PortfolioBacktestRequest,
    request: Request,
) -> JSONResponse:
    if _market_data_merge_in_progress(request):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="行情同步正在写入本地数据库，请等待同步完成后再运行组合回测。",
        )
    try:
        if payload.universe == "custom" and payload.universe_file:
            require_universe_file(payload.universe_file)
        resolved_payload = (
            payload.model_copy(update={"date_mode": "custom"})
            if payload.start_date is not None and payload.end_date is not None
            else _resolve_payload_dates(payload, resolve_market_status(request))
        )
        config = resolved_payload.to_config()
        request_snapshot = cast(dict[str, object], resolved_payload.model_dump(mode="json"))
        job_id = uuid.uuid4().hex

        def run_backtest(_progress: ProgressReporter) -> dict[str, object]:
            started_at = utc_now()

            def check_cancelled() -> None:
                if _runner(request).is_cancel_requested(job_id):
                    raise TaskCancelledError("组合回测已取消")

            def report_progress(current: int, total: int) -> None:
                check_cancelled()
                _runner(request).update_callable_state(
                    job_id,
                    total_candidates=total,
                    total_scanned=current,
                    progress=current / total * 0.8 if total else 0,
                )

            def report_phase(phase: str) -> None:
                check_cancelled()
                progress_by_phase = {
                    "loading": 0.0,
                    "fitness": 0.8,
                    "simulation": 0.85,
                    "report": 0.95,
                }
                _runner(request).update_callable_state(
                    job_id, phase=phase, progress=progress_by_phase[phase]
                )

            try:
                check_cancelled()
                service = _service(request)
                result = (
                    service.run(
                        config,
                        report_progress,
                        abort_check=lambda: _runner(request).is_cancel_requested(job_id),
                        phase_callback=report_phase,
                    )
                    if isinstance(service, PortfolioBacktestService)
                    else service.run(config, report_progress)
                )
                check_cancelled()
            except ValueError as exc:
                raise TaskUserError(str(exc)) from exc
            except MarketDataStoreError as exc:
                raise TaskUserError("读取行情数据库失败，请检查本地 PostgreSQL 后重试。") from exc
            result_payload = (
                result.to_dict() if isinstance(result, PortfolioBacktestReport) else dict(result)
            )
            if not _runner(request).begin_result_save(job_id):
                raise TaskCancelledError("组合回测已取消")
            finished_at = utc_now()
            save_completed_backtest_history(
                _store(request),
                history_id=job_id,
                backtest_type="portfolio",
                request=request_snapshot,
                result=result_payload,
                started_at=started_at,
                finished_at=finished_at,
            )
            return result_payload

        job_id = _runner(request).submit_callable(
            run_backtest,
            description="组合回测",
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


@router.post("/{job_id}/cancel")
def cancel_portfolio_backtest(job_id: str, request: Request) -> dict[str, object]:
    _state_or_404(job_id, request)
    if not _runner(request).request_cancel(job_id):
        state = _runner(request).get(job_id)
        return {
            "data": {
                "job_id": job_id,
                "status": state.status if state is not None else "unknown",
                "cancel_requested": False,
            }
        }
    return {"data": {"job_id": job_id, "status": "cancelling", "cancel_requested": True}}


@router.get("/history")
def portfolio_backtest_history(request: Request) -> dict[str, object]:
    with store_guard("组合回测历史暂不可用", include_runtime=False):
        return {"data": _store(request).list_backtest_history("portfolio")}


@router.get("/history/{history_id}")
def portfolio_backtest_history_detail(history_id: str, request: Request) -> dict[str, object]:
    with store_guard("组合回测历史暂不可用", include_runtime=False):
        record = _store(request).read_backtest_history(history_id)
    if record is None or record.get("backtest_type") != "portfolio":
        raise HTTPException(status_code=404, detail="组合回测历史不存在")
    return {"data": record}


@router.delete("/history/{history_id}")
def delete_portfolio_backtest_history(history_id: str, request: Request) -> dict[str, object]:
    with store_guard("组合回测历史暂不可用", include_runtime=True):
        record = _store(request).read_backtest_history(history_id)
        if record is None or record.get("backtest_type") != "portfolio":
            return {"data": {"deleted": False}}
        deleted = _store(request).delete_backtest_history(history_id)
    return {"data": {"deleted": deleted}}


@router.get("/{job_id}")
def portfolio_backtest_status(job_id: str, request: Request) -> dict[str, object]:
    state = _state_or_404(job_id, request)
    snapshot = state.snapshot()
    snapshot["result"] = None
    return {"data": snapshot}


@router.get("/{job_id}/results")
def portfolio_backtest_results(job_id: str, request: Request) -> dict[str, object]:
    state = _runner(request).get(job_id)
    if state is None:
        with store_guard("组合回测历史暂不可用", include_runtime=False):
            record = _store(request).read_backtest_history(job_id)
        if record is not None and record.get("backtest_type") == "portfolio":
            return {"data": record["result"]}
        raise HTTPException(status_code=404, detail="组合回测任务不存在或已过期")
    if state.description != "组合回测":
        raise HTTPException(status_code=404, detail="组合回测任务不存在或已过期")
    if state.status == "failed":
        raise TaskFailedError(state.error or "组合回测任务失败", job_id=job_id)
    if state.status != "completed" or state.result_payload is None:
        raise HTTPException(status_code=409, detail="组合回测尚未完成")
    return {"data": state.result_payload}
