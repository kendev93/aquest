"""运行期业务设置的默认值、环境变量回退、页面覆盖与校验。"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from aquest import runtime_settings


def test_defaults_are_exposed_with_chinese_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AQUEST_AUTO_SYNC_ENABLED",
        "AQUEST_DISCOVERY_WORKERS",
        "AQUEST_STRATEGY_POOL_MAX_WORKERS",
        "FACTOR_PANEL_MAX_MEMORY_BYTES",
        "AQUEST_UPDATE_CHECK",
    ):
        monkeypatch.delenv(name, raising=False)

    sections = runtime_settings.describe_settings()
    by_key = {item["key"]: item for section in sections for item in section["items"]}

    assert sections[0]["title"] == "行情与自动同步"
    assert by_key["auto_sync_enabled"]["label"] == "自动同步行情"
    assert by_key["auto_sync_enabled"]["value"] is True
    assert by_key["auto_sync_enabled"]["source"] == "default"
    assert by_key["auto_sync_check_interval_seconds"]["value"] == 15
    assert by_key["auto_sync_check_interval_seconds"]["unit"] == "分钟"
    assert by_key["discovery_workers"]["value"] == "auto"
    assert by_key["strategy_pool_max_workers"]["value"] == "auto"
    assert by_key["discovery_memory_budget_mb"]["value"] == "auto"


def test_environment_variables_are_fallback_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AQUEST_AUTO_SYNC_ENABLED", "0")
    monkeypatch.setenv("AQUEST_AUTO_SYNC_CHECK_INTERVAL_SECONDS", "1800")
    monkeypatch.setenv("AQUEST_DISCOVERY_WORKERS", "auto")
    monkeypatch.setenv("FACTOR_PANEL_MAX_MEMORY_BYTES", str(4096 * 1024**2))

    assert runtime_settings.bool_setting("auto_sync_enabled") is False
    assert runtime_settings.int_setting("auto_sync_check_interval_seconds") == 1800
    assert runtime_settings.auto_int_setting("discovery_workers") == "auto"
    assert runtime_settings.auto_int_setting("factor_panel_max_memory_mb") == 4096


def test_saved_values_override_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AQUEST_AUTO_SYNC_ENABLED", "0")
    monkeypatch.setenv("AQUEST_DISCOVERY_WORKERS", "2")

    result = runtime_settings.update_settings(
        {
            "auto_sync_enabled": True,
            "discovery_workers": "auto",
            "auto_sync_check_interval_seconds": 5,
        }
    )

    assert result == {
        "saved": [
            "auto_sync_enabled",
            "discovery_workers",
            "auto_sync_check_interval_seconds",
        ],
        "restart_required": [],
        "effective": [
            "auto_sync_enabled",
            "discovery_workers",
            "auto_sync_check_interval_seconds",
        ],
    }
    assert runtime_settings.bool_setting("auto_sync_enabled") is True
    assert runtime_settings.auto_int_setting("discovery_workers") == "auto"
    assert runtime_settings.int_setting("auto_sync_check_interval_seconds") == 300
    saved_path = tmp_path / "default-aquest" / "settings.json"
    assert saved_path.is_file()
    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
    assert (
        json.loads(saved_path.read_text(encoding="utf-8"))["auto_sync_check_interval_seconds"]
        == 300
    )


def test_invalid_input_is_rejected_without_changing_saved_file() -> None:
    runtime_settings.update_settings({"auto_sync_enabled": False})

    with pytest.raises(ValueError, match="不能小于"):
        runtime_settings.update_settings({"auto_sync_check_interval_seconds": 0})
    with pytest.raises(ValueError, match="未知的设置项"):
        runtime_settings.update_settings({"not_a_setting": 1})
    with pytest.raises(ValueError, match="布尔开关"):
        runtime_settings.update_settings({"auto_sync_enabled": "yes"})
    with pytest.raises(ValueError, match="auto 或整数"):
        runtime_settings.update_settings({"discovery_workers": "many"})

    assert runtime_settings.bool_setting("auto_sync_enabled") is False


def test_invalid_environment_value_falls_back_in_describing_but_raises_for_getter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AQUEST_DISCOVERY_WORKERS", "0")

    with pytest.raises(ValueError, match="不能小于 1"):
        runtime_settings.auto_int_setting("discovery_workers")
    item = next(
        item
        for section in runtime_settings.describe_settings()
        for item in section["items"]
        if item["key"] == "discovery_workers"
    )
    assert item["source"] == "default"
    assert item["value"] == "auto"


def test_settings_path_uses_aquest_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured = tmp_path / "custom-data"
    monkeypatch.setenv("AQUEST_DATA_DIR", str(configured))
    assert runtime_settings.settings_path() == configured / "settings.json"
    assert os.path.isdir(configured) is False


def test_saved_settings_are_reported_when_scheduler_reload_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    from fastapi import FastAPI, Request

    from aquest.web.routers.settings import SettingsUpdateRequest, update_settings

    monkeypatch.setenv("AQUEST_DATA_DIR", str(tmp_path))
    app = FastAPI()

    async def failing_reload() -> None:
        raise RuntimeError("scheduler unavailable")

    app.state.reconfigure_background_schedulers = failing_reload
    response = asyncio.run(
        update_settings(
            SettingsUpdateRequest(values={"auto_sync_enabled": False}),
            Request({"type": "http", "app": app}),
        )
    )
    assert isinstance(response, dict)
    assert response["data"]["saved"] == ["auto_sync_enabled"]
    assert response["data"]["scheduler_reload_failed"] is True
    assert runtime_settings.bool_setting("auto_sync_enabled") is False
