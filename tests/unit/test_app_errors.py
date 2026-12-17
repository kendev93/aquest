"""任务失败文案白名单：可处理的错误保留细节，未知异常只给任务 ID。"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aquest.web.app_errors import TaskFailedError, install_error_handlers


def _response(exc: TaskFailedError) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise exc

    return TestClient(app)


def test_known_error_code_keeps_the_actionable_message() -> None:
    response = _response(
        TaskFailedError(
            "样本不足，请扩大日期范围",
            error_code="insufficient_history",
            job_id="job-1",
        )
    ).get("/boom")

    assert response.status_code == 409
    payload = response.json()["error"]
    assert payload["code"] == "insufficient_history"
    assert "样本不足" in payload["message"]


def test_message_hint_keeps_legacy_tasks_readable() -> None:
    response = _response(TaskFailedError("行情未同步，请先同步行情", job_id="job-2")).get("/boom")

    assert "行情未同步" in response.json()["error"]["message"]


def test_unknown_error_is_sanitized_and_carries_the_job_id() -> None:
    response = _response(
        TaskFailedError(
            "/private/postgres catalog SQL error: table missing",
            error_code="kernel_error",
            job_id="job-3",
        )
    ).get("/boom")

    assert response.status_code == 409
    payload = response.json()["error"]
    assert payload["code"] == "task_failed"
    assert "/private" not in response.text
    assert "SQL" not in response.text
    assert "job-3" in payload["message"]


def test_public_flag_can_force_a_message_through() -> None:
    response = _response(
        TaskFailedError("自定义业务提示", error_code="vendor_specific", public=True)
    ).get("/boom")

    assert response.json()["error"]["message"] == "自定义业务提示"
