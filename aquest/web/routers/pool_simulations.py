"""榜单模拟盘接口。"""

from datetime import date
from typing import Literal, cast

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aquest.strategy_pool.simulations import DEFAULT_SLOTS, PoolSimulations

from ._errors import store_guard

router = APIRouter(prefix="/strategy-pool/simulations", tags=["strategy-pool"])

#: 一次对比允许的最少与最多模拟盘数量；与前端 6 色曲线配色一致。
COMPARE_MIN = 2
COMPARE_MAX = 6


class SimulationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    objective: Literal["annual_return", "sharpe"]
    ranking: Literal[
        "default",
        "win_rate",
        "payoff_ratio",
        "annual_return",
        "sharpe",
        "composite",
        "postLaunchReturn",
        "benchmark",
        "excess",
        "holdingReturn",
        "createdReturn",
    ]
    direction: Literal["asc", "desc"] = "desc"
    min_days: Literal[0, 5, 20, 60] = 0
    start_date: date
    max_positions: int = Field(default=DEFAULT_SLOTS, ge=1, le=100)
    initial_cash: float = Field(default=1_000_000, ge=1_000, le=100_000_000, allow_inf_nan=False)
    #: 再平衡阈值：单只权重偏离目标（1/持仓上限）超过多少个百分点时调仓，0 表示关闭。
    rebalance_band_pct: float = Field(default=5, ge=0, le=100, allow_inf_nan=False)
    #: 可选月份风控：空仓月清仓停买，降仓月按比例缩减目标仓位。
    empty_months: list[int] = Field(default_factory=list, max_length=12)
    reduced_months: list[int] = Field(default_factory=list, max_length=12)
    reduced_position_pct: int = Field(default=50, ge=1, le=100)

    @field_validator("empty_months", "reduced_months")
    @classmethod
    def _normalize_months(cls, values: list[int]) -> list[int]:
        months = sorted(set(values))
        if any(month < 1 or month > 12 for month in months):
            raise ValueError("月份必须在 1–12 之间")
        return months

    @model_validator(mode="after")
    def _validate_month_rules(self) -> "SimulationCreate":
        overlap = set(self.empty_months) & set(self.reduced_months)
        if overlap:
            raise ValueError("空仓月份与降仓月份不能重叠")
        return self


class SimulationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=80)
    paused: bool | None = None

    @model_validator(mode="after")
    def _require_change(self) -> "SimulationUpdate":
        if self.name is None and self.paused is None:
            raise ValueError("至少提供 name 或 paused")
        return self


def _service(request: Request) -> PoolSimulations:
    return cast(PoolSimulations, request.app.state.pool_simulations)


@router.get("")
def list_simulations(request: Request) -> dict[str, object]:
    with store_guard("暂时无法读取榜单模拟盘"):
        return {"data": _service(request).read()}


@router.get("/signal-days")
def list_simulation_signal_days(
    request: Request,
    objective: Literal["annual_return", "sharpe"] = "annual_return",
    ranking: str = "",
) -> dict[str, object]:
    with store_guard("暂时无法读取模拟盘信号日期"):
        return {"data": _service(request).signal_days(objective, ranking)}


@router.get("/compare")
def compare_simulations(
    request: Request,
    ids: list[str] = Query(default_factory=list),
) -> dict[str, object]:
    """批量读取选中模拟盘的列表字段与完整指标，供对比弹窗一次取齐。"""

    keys = list(
        dict.fromkeys(part.strip() for value in ids for part in value.split(",") if part.strip())
    )
    if not COMPARE_MIN <= len(keys) <= COMPARE_MAX:
        raise HTTPException(422, f"请选择 {COMPARE_MIN}–{COMPARE_MAX} 个模拟盘进行对比")
    with store_guard("暂时无法读取模拟盘对比数据"):
        try:
            rows = _service(request).compare(keys)
        except KeyError as exc:
            raise HTTPException(404, "模拟盘不存在") from exc
        return {"data": rows}


@router.post("", status_code=201)
def create_simulation(payload: SimulationCreate, request: Request) -> dict[str, object]:
    with store_guard("暂时无法创建榜单模拟盘"):
        try:
            key = _service(request).create(payload.model_dump(mode="json"))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"data": {"id": key}}


@router.get("/{simulation_id}")
def simulation_detail(
    simulation_id: str,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, object]:
    with store_guard("暂时无法读取榜单模拟盘详情"):
        rows = _service(request).read(simulation_id, offset=offset, limit=limit)
        if not rows:
            raise HTTPException(404, "模拟盘不存在")
        return {"data": rows[0]}


@router.patch("/{simulation_id}")
def update_simulation(
    simulation_id: str, payload: SimulationUpdate, request: Request
) -> dict[str, object]:
    with store_guard("暂时无法更新榜单模拟盘"):
        service = _service(request)
        try:
            if payload.name is not None:
                service.rename(simulation_id, payload.name)
            if payload.paused is not None:
                service.set_paused(simulation_id, payload.paused)
        except KeyError as exc:
            raise HTTPException(404, "模拟盘不存在") from exc
        return {"data": {"id": simulation_id, "name": payload.name, "paused": payload.paused}}


@router.post("/{simulation_id}/rebuild", status_code=201)
def rebuild_simulation(simulation_id: str, request: Request) -> dict[str, object]:
    """按原配置重建：删掉旧账本，从起始日按当前口径重新回放。"""

    with store_guard("暂时无法重建榜单模拟盘"):
        try:
            key = _service(request).rebuild(simulation_id)
        except KeyError as exc:
            raise HTTPException(404, "模拟盘不存在") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"data": {"id": key}}


@router.delete("/{simulation_id}")
def delete_simulation(simulation_id: str, request: Request) -> dict[str, object]:
    with store_guard("暂时无法删除榜单模拟盘"):
        try:
            _service(request).delete(simulation_id)
        except KeyError as exc:
            raise HTTPException(404, "模拟盘不存在") from exc
        return {"data": {"id": simulation_id}}
