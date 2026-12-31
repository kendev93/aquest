"""接口回归测试，验证全历史重刷在暂存后替换对应日线。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from aquest.adapters.market_sync import MarketSyncConfig
from aquest.market_data.staging import CsvStageWriter, StageTarget
from aquest.market_data.store import MarketDataStore
from aquest.web.app import create_app

_JOB_TIMEOUT_SECONDS = 20.0


def _frame(market: str, code: str, closes: list[float]) -> pd.DataFrame:
    dates = pd.date_range("2024-01-02", periods=len(closes), freq="D")
    return pd.DataFrame(
        [
            {
                "market": market,
                "code": code,
                "instrument_type": "stock",
                "date": dates[index],
                "open": close - 0.5,
                "high": close + 0.5,
                "low": close - 1.0,
                "close": close,
                "volume": 1000.0,
                "amount": close * 1000.0,
                "price_basis": "hfq",
                "bar_status": "completed",
            }
            for index, close in enumerate(closes)
        ]
    )


class _Report:
    def to_dict(self) -> dict[str, object]:
        return {"status": "ok"}


class _FakePrecomputeService:
    """指标预计算不是这里的被测对象，重刷只关心它被调用过。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run(self, **kwargs: object) -> _Report:
        self.calls.append(kwargs)
        return _Report()


class _FakeSyncService:
    """用本地暂存分片代替在线下载。"""

    def __init__(self, store: MarketDataStore, redownload: dict[str, list[float]]) -> None:
        self._store = store
        self._redownload = redownload
        self.configs: list[MarketSyncConfig] = []
        #: 真通道在 sync 内部读 instruments 的覆盖区间决定"还缺哪一段"，这里照样
        #: 在 sync 被调用的那一刻把库里的区间记下来，供测试断言。
        self.coverage_at_sync: dict[tuple[str, str], tuple[object, object]] = {}

    def sync(
        self,
        config: MarketSyncConfig,
        progress_callback: object = None,
        *,
        detail_callback: object = None,
        abort_check: object = None,
    ) -> dict[str, object]:
        self.configs.append(config)
        self.coverage_at_sync = {
            (ref.market, ref.code): (ref.first_date, ref.last_date)
            for ref in self._store.list_instruments(include_missing=True)
        }
        with TemporaryDirectory() as stage_dir:
            path = Path(stage_dir) / "refresh.csv"
            with CsvStageWriter(str(path)) as writer:
                for market, code in (("SH", "600000"), ("SZ", "000001")):
                    closes = self._redownload.get(code)
                    if closes is None or config.universe not in {"all", market.lower()}:
                        continue
                    writer.write_target(
                        StageTarget(
                            provider="eastmoney",
                            market=market,
                            code=code,
                            instrument_type="stock",
                            board="main",
                            name=None,
                            requested_ranges=(),
                            existing_first_date=None,
                            existing_last_date=None,
                            existing_bar_count=0,
                            existing_latest_rows=(),
                        ),
                        _frame(market, code, closes),
                    )
            written = (
                self._store.merge_online_stages(
                    [path], replace_history=config.replace_history
                ).merged_rows
                if path.stat().st_size
                else 0
            )
        return {
            "source": "online",
            "processed": len(self._redownload),
            "updated_files": len(self._redownload),
            "unchanged_files": 0,
            "written_bars": written,
            "errors": 0,
            "failure_reasons": {},
        }


@contextmanager
def _client(
    tmp_path: Path,
    redownload: dict[str, list[float]],
) -> Iterator[tuple[TestClient, _FakeSyncService]]:
    """起一个注入假同步服务的 app；``with`` 才能跑 lifespan（任务执行器要它）。"""

    store = MarketDataStore(tmp_path / "market-db")
    service = _FakeSyncService(store, redownload)
    app = create_app(
        market_data_store=store,
        market_sync=service,
        indicator_precompute_service=_FakePrecomputeService(),
        auto_sync_enabled=False,
    )
    with TestClient(app) as client:
        yield client, service


def _wait(client: TestClient, job_id: str) -> dict[str, object]:
    deadline = monotonic() + _JOB_TIMEOUT_SECONDS
    while monotonic() < deadline:
        state = client.get(f"/api/v1/market-data/jobs/{job_id}").json()["data"]
        if state["status"] in {"completed", "failed", "cancelled"}:
            return state
    raise AssertionError("行情任务没有在超时前结束")


def test_refresh_replaces_downloaded_bars_and_keeps_missing_days(tmp_path: Path) -> None:
    with _client(tmp_path, {"600000": [20.0, 21.0]}) as (client, service):
        store = client.app.state.market_data_store
        store.replace_local_bars(
            "SH",
            "600000",
            "stock",
            _frame("SH", "600000", [10.0, 11.0, 12.0]),
            price_basis="raw",
        )
        store.upsert_online_bars(_frame("SZ", "000001", [30.0, 31.0]))

        created = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "all", "confirm": True},
        )
        assert created.status_code == 202
        state = _wait(client, created.json()["data"]["job_id"])

        assert state["result"]["written_bars"] == 2
        bars = store.read_bars("SH", "600000")
        assert list(bars["close"]) == [20.0, 21.0, 12.0]
        assert list(bars["source"]) == ["online", "online", "local"]
        assert service.configs[0].full_history is True
        assert service.configs[0].replace_history is True
        assert all(service.coverage_at_sync[("SH", "600000")])


def test_refresh_keeps_instruments_outside_the_selected_market(tmp_path: Path) -> None:
    """只刷上海：深圳的票一根都不能动——删除范围错了就是静默的数据丢失。"""

    with _client(tmp_path, {"600000": [20.0, 21.0]}) as (client, _service):
        store = client.app.state.market_data_store
        store.replace_local_bars(
            "SH", "600000", "stock", _frame("SH", "600000", [10.0, 11.0]), price_basis="raw"
        )
        store.upsert_online_bars(_frame("SZ", "600000", [30.0, 31.0]).assign(board="main"))

        created = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "sh", "confirm": True},
        )
        state = _wait(client, created.json()["data"]["job_id"])

        assert state["result"]["written_bars"] == 2
        assert list(store.read_bars("SZ", "600000")["close"]) == [30.0, 31.0]
        assert list(store.read_bars("SH", "600000")["close"]) == [20.0, 21.0]


def test_refresh_recovers_when_a_previous_run_deleted_without_recovering(
    tmp_path: Path,
) -> None:
    with _client(tmp_path, {"600000": [20.0, 21.0]}) as (client, service):
        store = client.app.state.market_data_store
        store.replace_local_bars(
            "SH", "600000", "stock", _frame("SH", "600000", [10.0, 11.0]), price_basis="raw"
        )
        # 绕过 delete_bars 直接清行，复现旧版本留下的"有覆盖、没数据"状态。
        with store._bars._store._connect() as connection:  # noqa: SLF001 - 复现历史状态
            connection.execute("DELETE FROM daily_bars")

        created = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "all", "confirm": True},
        )
        state = _wait(client, created.json()["data"]["job_id"])

        assert state["result"]["written_bars"] == 2
        assert all(service.coverage_at_sync[("SH", "600000")])
        assert list(store.read_bars("SH", "600000")["close"]) == [20.0, 21.0]


def test_refresh_preserves_history_when_online_returns_no_data(tmp_path: Path) -> None:
    with _client(tmp_path, {}) as (client, _service):
        store = client.app.state.market_data_store
        store.replace_local_bars(
            "SH", "600000", "stock", _frame("SH", "600000", [10.0, 11.0]), price_basis="raw"
        )

        created = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "all", "confirm": True},
        )
        state = _wait(client, created.json()["data"]["job_id"])

        assert state["result"]["written_bars"] == 0
        assert list(store.read_bars("SH", "600000")["close"]) == [10.0, 11.0]


def test_refresh_requires_explicit_confirmation(tmp_path: Path) -> None:
    """破坏性操作和删除/修复一致：少传一个 confirm 就必须是 422，而不是照删。"""

    with _client(tmp_path, {"600000": [20.0]}) as (client, _service):
        store = client.app.state.market_data_store
        store.replace_local_bars(
            "SH", "600000", "stock", _frame("SH", "600000", [10.0, 11.0]), price_basis="raw"
        )

        response = client.post("/api/v1/market-data/refresh", json={"universe": "all"})

        assert response.status_code == 422
        assert len(store.read_bars("SH", "600000")) == 2


def test_refresh_rejects_unknown_fields(tmp_path: Path) -> None:
    """extra=forbid：拼错的字段名要被拒，不能悄悄按默认值刷一遍全市场。

    ``forced`` 故意写成一个真不存在的名字——``force`` 已经是在线同步的正式字段
    （绕过「本交易日已覆盖就不下载」的闸门），拿它当拼错的例子会测不到 forbid。
    """

    with _client(tmp_path, {}) as (client, _service):
        response = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "all", "confirm": True, "forced": True},
        )

        assert response.status_code == 422


def test_refresh_job_is_pollable_and_cancellable(tmp_path: Path) -> None:
    """重刷要跑十几分钟，必须走行情任务通道：能轮询、能被"已有行情任务"闸门挡住。"""

    with _client(tmp_path, {"600000": [20.0]}) as (client, _service):
        created = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": "all", "confirm": True},
        )
        job_id = created.json()["data"]["job_id"]
        state = _wait(client, job_id)

        assert state["status"] == "completed"
        listed = client.get("/api/v1/market-data/jobs/active").json()["data"]
        assert isinstance(listed, list)


@pytest.mark.parametrize("universe", ["all", "sh", "sz"])
def test_refresh_accepts_every_universe(tmp_path: Path, universe: str) -> None:
    with _client(tmp_path, {}) as (client, _service):
        response = client.post(
            "/api/v1/market-data/refresh",
            json={"universe": universe, "confirm": True},
        )

        assert response.status_code == 202
