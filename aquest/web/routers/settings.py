"""运行期业务设置读写接口。"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from aquest import runtime_settings

router = APIRouter(tags=["settings"])
logger = logging.getLogger(__name__)


class SettingsUpdateRequest(BaseModel):
    """批量提交需要保存的设置项（键为设置 key，值为页面展示口径）。"""

    model_config = ConfigDict(extra="forbid")

    values: dict[str, Any]


@router.get("/settings")
def get_settings() -> dict[str, object]:
    """返回按分组组织的设置定义、中文说明、当前值与来源。"""

    return {"data": {"sections": runtime_settings.describe_settings()}}


@router.put("/settings", response_model=None)
async def update_settings(
    payload: SettingsUpdateRequest, request: Request
) -> dict[str, object] | JSONResponse:
    """校验并保存设置；成功时同步刷新可热更新的后台调度器。"""

    try:
        result = runtime_settings.update_settings(payload.values)
    except ValueError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": {"code": "invalid_settings", "message": str(exc)}},
        )
    reconfigure = getattr(request.app.state, "reconfigure_background_schedulers", None)
    scheduler_reload_failed = False
    if callable(reconfigure):
        try:
            await reconfigure()
        except Exception:  # noqa: BLE001 - persisted settings and scheduler reload are separate
            logger.exception("设置已保存，但刷新后台调度失败")
            scheduler_reload_failed = True
    return {
        "data": {
            "saved": result["saved"],
            "restart_required": result["restart_required"],
            **({"scheduler_reload_failed": True} if scheduler_reload_failed else {}),
        }
    }
