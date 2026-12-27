"""Strategy-pool focus list and focus-group routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from ._errors import store_guard
from .strategy_pool_models import (
    FocusGroupMembershipRequest,
    FocusGroupNameRequest,
    FocusMemberRequest,
)
from .strategy_pool_shared import CodePath, MarketPath, _pool_store

router = APIRouter()


@router.get("/focus")
def get_focus(request: Request) -> dict[str, object]:
    """特别关注名单；一只都没关注过时返回空列表。"""

    with store_guard("特别关注暂时无法读取", include_runtime=False):
        items = _pool_store(request).read_focus()
    return {"data": {"items": items}}


@router.post("/focus")
def add_focus_member(payload: FocusMemberRequest, request: Request) -> dict[str, object]:
    """关注一只标的；重复关注幂等，超过上限 422。"""

    try:
        with store_guard("特别关注暂时无法保存", include_runtime=False):
            items = _pool_store(request).add_focus(payload.market, payload.code, payload.name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"items": items}}


@router.delete("/focus/{market}/{code}")
def remove_focus_member(market: MarketPath, code: CodePath, request: Request) -> dict[str, object]:
    """取消关注；没有关注过的代码同样幂等返回当前名单。"""

    try:
        with store_guard("特别关注暂时无法保存", include_runtime=False):
            items = _pool_store(request).remove_focus(market.upper(), code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"items": items}}


@router.get("/focus-groups")
def get_focus_groups(request: Request) -> dict[str, object]:
    with store_guard("特别关注分组暂时无法读取", include_runtime=False):
        groups = _pool_store(request).read_focus_groups()
    return {"data": {"groups": groups}}


@router.post("/focus-groups")
def create_focus_group(payload: FocusGroupNameRequest, request: Request) -> dict[str, object]:
    try:
        with store_guard("特别关注分组暂时无法保存", include_runtime=False):
            _pool_store(request).create_focus_group(payload.name)
            groups = _pool_store(request).read_focus_groups()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"groups": groups}}


@router.put("/focus-groups/membership")
def set_focus_membership(
    payload: FocusGroupMembershipRequest, request: Request
) -> dict[str, object]:
    try:
        with store_guard("特别关注分组暂时无法保存", include_runtime=False):
            groups = _pool_store(request).set_focus_groups(
                payload.market, payload.code, payload.name, payload.group_ids
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"groups": groups}}


@router.put("/focus-groups/{group_id}")
def rename_focus_group(
    group_id: str, payload: FocusGroupNameRequest, request: Request
) -> dict[str, object]:
    try:
        with store_guard("特别关注分组暂时无法保存", include_runtime=False):
            _pool_store(request).rename_focus_group(group_id, payload.name)
            groups = _pool_store(request).read_focus_groups()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"groups": groups}}


@router.delete("/focus-groups/{group_id}")
def delete_focus_group(group_id: str, request: Request) -> dict[str, object]:
    try:
        with store_guard("特别关注分组暂时无法保存", include_runtime=False):
            _pool_store(request).delete_focus_group(group_id)
            groups = _pool_store(request).read_focus_groups()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"data": {"groups": groups}}
