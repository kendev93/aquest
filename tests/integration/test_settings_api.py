"""设置页接口：读取中文元数据、保存校验与热更新。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from aquest import runtime_settings
from aquest.market_data.store import MarketDataStore
from aquest.web.app import create_app


def _app(tmp_path: Path) -> tuple[TestClient, object]:
    store = MarketDataStore(tmp_path / "settings-api-db")
    app = create_app(market_data_store=store)
    return TestClient(app), app


def test_get_settings_returns_grouped_chinese_metadata(tmp_path: Path) -> None:
    client, _app_obj = _app(tmp_path)
    with client:
        response = client.get("/api/v1/settings")

    assert response.status_code == 200
    sections = response.json()["data"]["sections"]
    assert [section["key"] for section in sections] == [
        "market",
        "automation",
        "research",
        "update",
    ]
    market = sections[0]
    assert market["title"] == "行情与自动同步"
    auto_sync = next(item for item in market["items"] if item["key"] == "auto_sync_enabled")
    assert auto_sync["label"] == "自动同步行情"
    assert auto_sync["kind"] == "bool"
    assert auto_sync["source"] == "env"
    assert auto_sync["value"] is False
    assert auto_sync["restart_required"] is False


def test_update_settings_saves_and_applies_immediately(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AQUEST_POOL_TRACKING_ENABLED", raising=False)
    client, app = _app(tmp_path)
    with client:
        response = client.put(
            "/api/v1/settings",
            json={
                "values": {
                    "auto_sync_enabled": True,
                    "pool_tracking_enabled": True,
                    "discovery_workers": "auto",
                    "auto_sync_check_interval_seconds": 30,
                }
            },
        )
        after = client.get("/api/v1/settings").json()["data"]["sections"]

    assert response.status_code == 200
    data = response.json()["data"]
    assert data == {
        "saved": [
            "auto_sync_enabled",
            "pool_tracking_enabled",
            "discovery_workers",
            "auto_sync_check_interval_seconds",
        ],
        "restart_required": [],
    }
    assert runtime_settings.bool_setting("auto_sync_enabled") is True
    assert runtime_settings.bool_setting("pool_tracking_enabled") is True
    assert runtime_settings.auto_int_setting("discovery_workers") == "auto"
    assert getattr(app.state, "auto_sync_enabled") is True
    assert getattr(app.state, "auto_sync_interval_seconds") == 1800.0
    items = {item["key"]: item for section in after for item in section["items"]}
    assert items["auto_sync_enabled"]["source"] == "saved"
    assert items["auto_sync_check_interval_seconds"]["value"] == 30


def test_invalid_setting_returns_422_and_keeps_previous_value(tmp_path: Path) -> None:
    client, _app_obj = _app(tmp_path)
    with client:
        response = client.put(
            "/api/v1/settings",
            json={"values": {"auto_sync_check_interval_seconds": 0}},
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_settings"
    assert "不能小于" in response.json()["error"]["message"]
    assert runtime_settings.has_saved("auto_sync_check_interval_seconds") is False


def test_update_settings_rejects_unknown_keys(tmp_path: Path) -> None:
    client, _app_obj = _app(tmp_path)
    with client:
        response = client.put("/api/v1/settings", json={"values": {"foo": 1}})

    assert response.status_code == 422
    assert "未知的设置项" in response.json()["error"]["message"]


def test_strategy_pool_auto_research_endpoint_uses_unified_settings(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "auto-research-settings-db")
    app = create_app(
        market_data_store=store,
        auto_sync_enabled=False,
        pool_research_enabled=False,
    )
    url = "/api/v1/strategy-pool/auto-research"
    with TestClient(app) as client:
        assert client.get(url).json()["data"] == {"enabled": False}
        assert client.put(url, json={"enabled": True}).json()["data"] == {"enabled": True}
        assert runtime_settings.bool_setting("pool_research_enabled") is True
        assert client.get(url).json()["data"] == {"enabled": True}
    assert store.get_meta("pool_auto_incremental_enabled") is None
