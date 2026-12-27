"""Indicator precompute job, plus the warm-up step the write paths share.

同步/回填等写完行情之后都走 ``_with_indicator_precompute``，把派生指标补齐；
独立入口则允许手动触发一次全量预热。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from aquest.indicators.precompute import (
    DEFAULT_PRECOMPUTE_YEARS,
    PRECOMPUTE_MAX_BARS,
    PrecomputeCancelledError,
    should_defer_precompute,
)
from aquest.market_data.models import InstrumentBoard, InstrumentType
from aquest.market_data.store import MarketDataStoreError
from aquest.market_data.sync_call import supports_abort_check
from aquest.screening.jobs import (
    TaskCancelledError,
    TaskUserError,
    phased_progress_callback,
)

from ...schemas import MarketSyncRequest
from ._shared import (
    _invalidate_indicator_cache,
    _market_status,
    _precomputer,
    _runner,
    _storage_error_message,
    _stored_end_year,
)

router = APIRouter(tags=["market-data"])


def _with_indicator_precompute(
    request: Request,
    result: dict[str, object],
    *,
    vipdoc_path: str | None,
    universe: str,
    instrument_types: list[InstrumentType] | tuple[InstrumentType, ...] | None,
    boards: list[InstrumentBoard] | tuple[InstrumentBoard, ...] | None,
    progress_callback: Callable[[int, int], None] | None = None,
    abort_check: Callable[[], bool] | None = None,
    only_changed: bool = False,
    years: int | None = None,
) -> dict[str, object]:
    if abort_check is not None and abort_check():
        raise TaskCancelledError("行情任务已取消")
    # 调用方刚写完行情：先把进程内的指标缓存和版本号丢掉，否则下面的预计算
    # 会带着旧版本号入库，把新算出来的结果又存成旧键。
    _invalidate_indicator_cache(request)
    try:
        store_status = _market_status(request)
        if should_defer_precompute(store_status.bar_count):
            return {
                **result,
                "indicator_precompute": {
                    "status": "deferred",
                    "reason": "large_dataset",
                    "bar_count": store_status.bar_count,
                    "max_bars": PRECOMPUTE_MAX_BARS,
                    "message": (
                        f"行情数据量为 {store_status.bar_count:,} 根，超过指标预计算上限 "
                        f"{PRECOMPUTE_MAX_BARS:,} 根，已改为按需计算"
                    ),
                },
            }
        precomputer = _precomputer(request)
        progress_callback = phased_progress_callback(
            progress_callback,
            phase="precomputing",
            done_key="precompute_done",
            total_key="precompute_total",
        )
        if supports_abort_check(precomputer.run, accept_var_keyword=True):
            precomputed = precomputer.run(
                vipdoc_path=vipdoc_path or ".",
                universe=universe,
                instrument_types=tuple(instrument_types or ()),
                boards=tuple(boards or ()),
                years=years if years is not None else DEFAULT_PRECOMPUTE_YEARS,
                only_changed=only_changed,
                end_year=_stored_end_year(store_status),
                progress_callback=progress_callback,
                abort_check=abort_check,
            )
        else:
            precomputed = precomputer.run(
                vipdoc_path=vipdoc_path or ".",
                universe=universe,
                instrument_types=tuple(instrument_types or ()),
                boards=tuple(boards or ()),
                years=years if years is not None else DEFAULT_PRECOMPUTE_YEARS,
                only_changed=only_changed,
                end_year=_stored_end_year(store_status),
                progress_callback=progress_callback,
            )
        if abort_check is not None and abort_check():
            raise TaskCancelledError("行情任务已取消")
        return {**result, "indicator_precompute": precomputed.to_dict()}
    except PrecomputeCancelledError as exc:
        raise TaskCancelledError(str(exc)) from exc
    except (OSError, ValueError, MarketDataStoreError):
        # Indicator materialization is derived data. A source-data import or
        # sync remains successful if warming the optional cache is unavailable.
        return {
            **result,
            "indicator_precompute": {
                "status": "failed",
                "message": "指标预计算未完成，后续筛选或回测会按需重建",
            },
        }


def _run_precompute_job(
    request: Request,
    progress: Callable[[int, int], None],
    *,
    universe: str,
    instrument_types: Sequence[InstrumentType] | tuple[InstrumentType, ...] | None,
    boards: Sequence[InstrumentBoard] | tuple[InstrumentBoard, ...] | None,
    only_changed: bool,
    years: int | None,
    vipdoc_path: str | None,
    abort_check: Callable[[], bool],
) -> dict[str, object]:
    """执行预计算任务主体：资源闸门、阶段进度回调与异常映射。"""

    if abort_check():
        raise TaskCancelledError("指标预计算已取消")
    try:
        store_status = _market_status(request)
        if should_defer_precompute(store_status.bar_count):
            return {
                "status": "deferred",
                "reason": "large_dataset",
                "bar_count": store_status.bar_count,
                "max_bars": PRECOMPUTE_MAX_BARS,
                "message": (
                    f"行情数据量为 {store_status.bar_count:,} 根，超过指标预计算上限 "
                    f"{PRECOMPUTE_MAX_BARS:,} 根，已改为按需计算"
                ),
            }
        precomputer = _precomputer(request)
        callback = phased_progress_callback(
            progress,
            phase="precomputing",
            done_key="precompute_done",
            total_key="precompute_total",
        )
        resolved_years = years if years is not None else DEFAULT_PRECOMPUTE_YEARS
        end_year = _stored_end_year(store_status)
        if supports_abort_check(precomputer.run, accept_var_keyword=True):
            report = precomputer.run(
                vipdoc_path=vipdoc_path or ".",
                universe=universe,
                instrument_types=tuple(instrument_types or ()),
                boards=tuple(boards or ()),
                years=resolved_years,
                end_year=end_year,
                only_changed=only_changed,
                progress_callback=callback,
                abort_check=abort_check,
            )
        else:
            report = precomputer.run(
                vipdoc_path=vipdoc_path or ".",
                universe=universe,
                instrument_types=tuple(instrument_types or ()),
                boards=tuple(boards or ()),
                years=resolved_years,
                end_year=end_year,
                only_changed=only_changed,
                progress_callback=callback,
            )
    except PrecomputeCancelledError as exc:
        raise TaskCancelledError(str(exc)) from exc
    except (OSError, ValueError, MarketDataStoreError) as exc:
        raise TaskUserError(_storage_error_message(exc)) from exc
    return report.to_dict()


def submit_precompute_job(
    request: Request,
    *,
    universe: str,
    instrument_types: Sequence[InstrumentType] | tuple[InstrumentType, ...] | None,
    boards: Sequence[InstrumentBoard] | tuple[InstrumentBoard, ...] | None,
    only_changed: bool,
    years: int | None,
    vipdoc_path: str | None = None,
    description: str = "指标预计算",
) -> str:
    """把指标预热排成一个独立任务。

    同步任务收尾不再等它：行情写完之后页面立刻能看结果，指标在后台补。任务
    自己报「正在重算指标缓存」阶段，页面那条进度条换到这一条任务上照常显示。
    """

    job_id_holder = [""]

    def abort_check() -> bool:
        return bool(job_id_holder[0]) and _runner(request).is_cancel_requested(job_id_holder[0])

    def run_precompute(progress: Callable[[int, int], None]) -> dict[str, object]:
        return _run_precompute_job(
            request,
            progress,
            universe=universe,
            instrument_types=instrument_types,
            boards=boards,
            only_changed=only_changed,
            years=years,
            vipdoc_path=vipdoc_path,
            abort_check=abort_check,
        )

    try:
        job_id = _runner(request).submit_callable(run_precompute, description=description)
        job_id_holder[0] = job_id
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="任务执行器暂不可用") from exc
    return job_id


@router.post(
    "/indicator-cache/precompute",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=None,
)
def create_indicator_precompute_job(
    payload: MarketSyncRequest,
    request: Request,
) -> JSONResponse:
    job_id = submit_precompute_job(
        request,
        universe=payload.universe,
        instrument_types=payload.instrument_types,
        boards=payload.boards,
        only_changed=payload.precompute_only_changed,
        years=payload.precompute_years,
        vipdoc_path=payload.vipdoc_path,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"data": {"job_id": job_id, "status": "queued"}},
    )
