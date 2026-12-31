from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from aquest.adapters import online_market_sync as online_market_sync_module
from aquest.adapters.baostock_catalog import BaostockCatalogError
from aquest.adapters.market_data_sync import MarketDataSync
from aquest.adapters.market_sync import MarketSyncConfig
from aquest.adapters.online_market_sync import (
    OnlineDataError,
    OnlineMarketClient,
    OnlineMarketSync,
    OnlineProviderError,
)
from aquest.market_data.store import MarketDataStore
from tests.unit.online_market_sync_support import (
    FakeOnline,
    FallbackOnline,
    RecordingOnline,
    _config,
)

_NOW = datetime(2026, 9, 12, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_eastmoney_discovers_sh_sz_a_shares_and_preserves_names(tmp_path: Path) -> None:
    module = FakeOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(_config())

    assert report.target_source == "eastmoney_stock_list"
    assert report.listed_instruments == 3
    assert report.total_candidates == 3
    assert report.filtered_instruments == 0
    assert {ref.code for ref in store.list_instruments()} == {"000001", "600000", "688001"}
    assert next(ref for ref in store.list_instruments() if ref.code == "600000").name == "浦发银行"


def test_eastmoney_unscoped_request_stays_stock_only(tmp_path: Path) -> None:
    """An unscoped request must not silently pull the whole ETF catalog."""

    module = FakeOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(MarketSyncConfig(universe="all", sync_workers=1))

    assert report.target_source == "eastmoney_stock_list"
    assert {ref.code for ref in store.list_instruments()} == {"000001", "600000", "688001"}


def test_catalog_network_failure_reuses_only_matching_local_symbols(tmp_path: Path) -> None:
    class OfflineCatalog:
        def fetch_instruments(self, *, timeout):
            raise OnlineProviderError("目录入口超时")

    store = MarketDataStore(tmp_path / "offline-catalog")
    store.ensure_instruments(
        [
            online_market_sync_module.InstrumentRef(
                market="SH", code="600000", instrument_type="stock", name="浦发银行"
            )
        ]
    )
    sync = OnlineMarketSync(
        store=store, module_factory=OfflineCatalog, catalog_sources=("eastmoney",)
    )

    report = sync.discover_instruments(MarketSyncConfig(universe="sh"))
    assert report.target_source == "eastmoney_store"
    with pytest.raises(OnlineProviderError, match="尚未开始日线下载"):
        sync.discover_instruments(MarketSyncConfig(universe="sz"))


def test_online_client_reads_sse_daily_sessions_for_the_calendar() -> None:
    calls: list[tuple[str, dict[str, object], float]] = []

    def transport(url, params, timeout):
        calls.append((url, dict(params), timeout))
        return {
            "data": {
                "klines": [
                    "2026-09-29,1,1,1,1,0,0",
                    "2026-09-30,1,1,1,1,0,0",
                    "2026-10-09,1,1,1,1,0,0",
                ]
            }
        }

    client = OnlineMarketClient(transport=transport)

    dates = client.fetch_trading_calendar(
        date(2026, 9, 1),
        date(2026, 10, 9),
        timeout=4.0,
    )

    assert dates == (date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 9))
    assert calls[0][1]["secid"] == "1.000001"
    assert calls[0][1]["klt"] == "101"


def test_calendar_uses_tencent_index_when_eastmoney_times_out() -> None:
    hosts: list[str] = []

    def transport(url, params, timeout):
        hosts.append(url)
        if "eastmoney.com" in url:
            raise OnlineProviderError("连接超时")
        assert params["param"].startswith("sh000001,day,")
        return {"data": {"sh000001": {"day": [["2025-11-03", "1", "2"], ["2025-11-04", "1", "2"]]}}}

    client = OnlineMarketClient(transport=transport)
    assert client.fetch_trading_calendar(date(2025, 11, 4), date(2025, 11, 5), timeout=4.0) == (
        date(2025, 11, 4),
    )
    assert ["eastmoney.com" in url for url in hosts] == [True, False]


def test_tencent_history_uses_alternate_host_and_preserves_units() -> None:
    hosts: list[str] = []

    def transport(url, params, timeout):
        hosts.append(url)
        assert params["param"].endswith(",640,")
        if "proxy.finance.qq.com" in url:
            raise OnlineProviderError("连接超时")
        return {
            "data": {
                "sh600000": {"day": [["2025-11-04", "10", "11", "12", "9", "100", {}, "2", "3"]]}
            }
        }

    client = OnlineMarketClient(transport=transport)
    for _ in range(2):
        frame = client.fetch_tencent_daily_history(
            "SH", "600000", "20251104", "20251104", timeout=4
        )
        assert frame[["close", "volume", "amount"]].iloc[0].tolist() == [11, 100, 30_000]
    assert ["proxy.finance.qq.com" in url for url in hosts] == [True, False, False]


def test_market_data_sync_forwards_the_calendar_probe_to_its_online_provider(
    tmp_path: Path,
) -> None:
    expected = (date(2026, 9, 30), date(2026, 10, 9))

    class CalendarClient:
        def fetch_trading_calendar(self, start_date, end_date, *, timeout):
            assert start_date <= date(2026, 9, 30)
            assert end_date == date(2026, 10, 9)
            assert timeout == 7.0
            return expected

    store = MarketDataStore(tmp_path / "calendar-db")
    provider = OnlineMarketSync(
        store=store,
        module_factory=CalendarClient,
    )
    service = MarketDataSync(store=store, eastmoney_sync=provider)

    assert (
        service.fetch_trading_calendar(
            date(2026, 6, 1),
            date(2026, 10, 9),
            timeout=7.0,
        )
        == expected
    )


def test_eastmoney_sync_uses_full_history_for_new_instruments_and_writes_provider(
    tmp_path: Path,
) -> None:
    module = FakeOnline()
    store = MarketDataStore(tmp_path / "market-db")
    service = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    )

    service.discover_instruments(_config())
    report = service.sync(_config(prefer_store_targets=True))

    assert report.provider == "eastmoney"
    assert report.processed == 3
    assert report.written_bars == 9
    assert {str(value) for value in store.read_bars("SH", "600000")["provider"]} == {"eastmoney"}
    assert (
        next(ref for ref in store.list_instruments() if ref.code == "600000").provider
        == "eastmoney"
    )
    assert store.status().last_online_provider == "eastmoney"
    assert module.history_requests
    # 全量起点是 2015-01-01：1990 年只有 4 只股票、2005 年才 1170 只，那段
    # "历史"里的全市场根本不是全市场，用它选股毫无泛化性可言。
    assert all(request["start_date"] == "20150101" for request in module.history_requests)
    assert all(request["end_date"] == "20260912" for request in module.history_requests)
    assert all(request["timeout"] == 30.0 for request in module.history_requests)


def test_eastmoney_sync_retries_a_transient_symbol_failure(tmp_path: Path) -> None:
    module = FakeOnline()
    module.history_failures = 1
    store = MarketDataStore(tmp_path / "market-db")
    service = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
        sleep=lambda _seconds: None,
    )

    service.discover_instruments(_config())
    report = service.sync(_config(prefer_store_targets=True))

    assert report.errors == 0
    assert len(module.history_requests) == 4


def test_eastmoney_falls_back_to_tencent_daily_history(tmp_path: Path) -> None:
    module = FallbackOnline()
    store = MarketDataStore(tmp_path / "market-db")
    service = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
        sleep=lambda _seconds: None,
    )

    service.discover_instruments(_config())
    report = service.sync(_config(prefer_store_targets=True))

    assert report.errors == 0
    assert report.written_bars == 9
    assert report.history_sources == {"tencent": 3}
    assert {str(value) for value in store.read_bars("SH", "600000")["provider"]} == {"tencent"}
    assert (
        next(ref for ref in store.list_instruments() if ref.code == "600000").provider == "tencent"
    )
    assert all(
        f"{request['market'].lower()}{request['code']}" in {"sh600000", "sz000001", "sh688001"}
        for request in module.history_requests
    )


def test_baostock_leads_the_instrument_catalog_when_it_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """东财 clist 已封禁，目录源由 baostock 打头（调研 2026-09-20 第七节）。"""

    monkeypatch.setattr(
        online_market_sync_module,
        "fetch_all_securities",
        lambda **_kwargs: pd.DataFrame(
            [
                {"代码": "600000", "名称": "浦发银行"},
                {"代码": "000001", "名称": "平安银行"},
                {"代码": "510300", "名称": "沪深300ETF"},
                {"代码": "830001", "名称": "北交样本"},
            ]
        ),
    )
    module = RecordingOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(_config())

    assert report.target_source == "baostock_stock_list"
    assert report.listed_instruments == 2
    # 目录拿到了就完全不该再打东财的目录接口。
    assert module.catalog_requests == []
    assert {ref.code for ref in store.list_instruments()} == {"000001", "600000"}


def test_baostock_catalog_drops_funds_from_the_stock_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """baostock 一次返回全市场，ETF 行必须在同一份帧里被剔掉。"""

    monkeypatch.setattr(
        online_market_sync_module,
        "fetch_all_securities",
        lambda **_kwargs: pd.DataFrame(
            [
                {"代码": "600000", "名称": "浦发银行"},
                {"代码": "510300", "名称": "沪深300ETF"},
                {"代码": "159915", "名称": "创业板ETF"},
            ]
        ),
    )
    module = RecordingOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(_config(instrument_types=("stock",)))

    assert report.target_source == "baostock_stock_list"
    assert {ref.code for ref in store.list_instruments()} == {"600000"}
    assert module.catalog_requests == []


def test_baostock_index_codes_do_not_collide_with_same_numbered_stocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上证指数 sh.000001 不能被当成平安银行 sz.000001。

    baostock 目录里两市代码会撞车；带着交易所进来后，指数会被正确分类成
    ``index`` 从而不进入股票标的，深市那只个股也才不会被去重丢掉。
    """

    monkeypatch.setattr(
        online_market_sync_module,
        "fetch_all_securities",
        lambda **_kwargs: pd.DataFrame(
            [
                {"代码": "000001", "名称": "上证综合指数", "市场": "SH"},
                {"代码": "000001", "名称": "平安银行", "市场": "SZ"},
                {"代码": "399001", "名称": "深证成份指数", "市场": "SZ"},
                {"代码": "600000", "名称": "浦发银行", "市场": "SH"},
            ]
        ),
    )
    module = RecordingOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(_config())

    instruments = {(ref.market, ref.code, ref.name) for ref in store.list_instruments()}
    assert instruments == {("SH", "600000", "浦发银行"), ("SZ", "000001", "平安银行")}
    # 两只指数都不该混进股票池，更不能把上证指数记成深市。
    assert report.listed_instruments == 2


def test_a_catalog_without_a_market_column_still_infers_by_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """东财目录只有代码列，缺市场列时必须退回按代码推断。"""

    monkeypatch.setattr(
        online_market_sync_module,
        "fetch_all_securities",
        lambda **_kwargs: pd.DataFrame(
            [{"代码": "600000", "名称": "浦发银行"}, {"代码": "000001", "名称": "平安银行"}]
        ),
    )
    store = MarketDataStore(tmp_path / "market-db")

    OnlineMarketSync(
        store=store,
        module_factory=lambda: RecordingOnline(),
        clock=lambda: _NOW,
    ).discover_instruments(_config())

    assert {(ref.market, ref.code) for ref in store.list_instruments()} == {
        ("SH", "600000"),
        ("SZ", "000001"),
    }


def test_catalog_falls_back_to_eastmoney_when_baostock_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """baostock 没装或查询失败时，目录必须仍能靠东财走通。"""

    def refuse(**_kwargs: object) -> pd.DataFrame:
        raise BaostockCatalogError("未安装可选依赖 baostock")

    monkeypatch.setattr(online_market_sync_module, "fetch_all_securities", refuse)
    module = FakeOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
    ).discover_instruments(_config())

    assert report.target_source == "eastmoney_stock_list"
    assert {ref.code for ref in store.list_instruments()} == {"000001", "600000", "688001"}


def test_a_broken_catalog_source_warns_instead_of_failing_silently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """退回东财目录不能是静默的。

    东财 clist 处于封禁状态，「退回」实际上等于目录断供：同步照常报成功，
    但只会覆盖库里已有的标的。必须留一条能看懂的告警。
    """

    def refuse(**_kwargs: object) -> pd.DataFrame:
        raise BaostockCatalogError("未安装可选依赖 baostock")

    monkeypatch.setattr(online_market_sync_module, "fetch_all_securities", refuse)
    store = MarketDataStore(tmp_path / "market-db")

    with caplog.at_level("WARNING", logger="aquest.adapters.online_market_sync"):
        OnlineMarketSync(
            store=store,
            module_factory=lambda: FakeOnline(),
            clock=lambda: _NOW,
        ).discover_instruments(_config())

    messages = [record.getMessage() for record in caplog.records]
    assert any("baostock 不可用" in message for message in messages), messages
    assert any("未安装可选依赖 baostock" in message for message in messages), messages
    assert not any("pip install" in message for message in messages), messages


def test_catalog_sources_can_be_pinned_to_eastmoney(tmp_path: Path) -> None:
    """保留一条不走 baostock 的显式通道，方便排查与回归。"""

    module = RecordingOnline()
    store = MarketDataStore(tmp_path / "market-db")

    report = OnlineMarketSync(
        store=store,
        module_factory=lambda: module,
        clock=lambda: _NOW,
        catalog_sources=("eastmoney",),
    ).discover_instruments(_config())

    assert report.target_source == "eastmoney_stock_list"
    assert len(module.catalog_requests) == 1


def test_sync_config_rejects_the_b_share_board(tmp_path: Path) -> None:
    """B 股已从板块取值里移除，配置层就拒绝，不会走到在线同步。"""

    with pytest.raises(ValueError, match="不支持的板块范围"):
        MarketSyncConfig(instrument_types=("stock",), boards=("b_share",), sync_workers=1)


def test_sync_config_rejects_non_stock_instrument_types() -> None:
    """基金、债券、指数在配置层就被拒，不会一路走到在线同步才报错。"""

    with pytest.raises(ValueError, match="不支持的证券类型"):
        MarketSyncConfig(instrument_types=("bond",), sync_workers=1)


def test_market_sync_config_rejects_unknown_and_removed_providers() -> None:
    with pytest.raises(ValueError, match="行情数据源"):
        MarketSyncConfig(provider="unknown")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="行情数据源"):
        MarketSyncConfig(provider="tdx")  # type: ignore[arg-type]


def test_bar_write_buffer_flushes_in_batches_and_counts_written(tmp_path, monkeypatch) -> None:
    """线程内攒满一批再写：批大小、写入计数、整批失败不抛都按约定走。"""

    from aquest.adapters.online_market_sync import _BarWriteBuffer

    store = MarketDataStore(tmp_path / "market-db")
    sizes: list[int] = []
    real = store.upsert_online_bars_many

    def recording(frames, *, provider: str = "eastmoney"):
        sizes.append(len(frames))
        return real(frames, provider=provider)

    def frame_for(index: int):
        return pd.DataFrame(
            {
                "market": ["SH"],
                "code": [f"{600000 + index:06d}"],
                "instrument_type": ["stock"],
                "date": [pd.Timestamp("2026-10-19")],
                "open": [10.0],
                "high": [11.0],
                "low": [9.0],
                "close": [10.5],
                "volume": [1000.0],
                "amount": [10500.0],
                "source": ["online"],
                "price_basis": ["raw"],
                "bar_status": ["completed"],
                "provider": ["eastmoney"],
            }
        )

    monkeypatch.setattr(store, "upsert_online_bars_many", recording)
    buffer = _BarWriteBuffer(store, flush_size=4)
    for index in range(10):
        buffer.add(frame_for(index))
    assert sizes == [4, 4]
    assert buffer.written == 8
    buffer.flush()
    assert sizes == [4, 4, 2]
    assert buffer.written == 10
    with store.read_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0] == 10

    # 整批写不进去：不抛异常，按失败计数，别让一次库抖动拖垮整轮同步
    def broken(_frames, *, provider: str = "eastmoney"):
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "upsert_online_bars_many", broken)
    failing = _BarWriteBuffer(store, flush_size=4)
    failing.add(frame_for(99))
    failing.flush()
    assert (failing.written, failing.failed) == (0, 1)


@pytest.mark.parametrize("symbol", ["510300", "563300", "159941"])
def test_benchmark_fetch_falls_back_when_the_first_source_fails(
    tmp_path: Path, symbol: str
) -> None:
    store = MarketDataStore(tmp_path / "market-db")

    class Module:
        def fetch_tencent_benchmark_history(self, *args: object, **kwargs: object) -> pd.DataFrame:
            raise OnlineProviderError("tencent down")

        def fetch_benchmark_history(
            self, code: str, *args: object, **kwargs: object
        ) -> pd.DataFrame:
            assert code == symbol
            return pd.DataFrame({"date": pd.to_datetime(["2026-11-30"]), "close": [4.183]})

    service = MarketDataSync(store=store, eastmoney_module_factory=lambda: Module())
    assert service.fetch_benchmark_bars(date(2026, 11, 1), date(2026, 11, 30), symbol=symbol) == (
        (date(2026, 11, 30), 4.183),
    )


def test_benchmark_fetch_reports_every_source_failure(tmp_path: Path) -> None:
    store = MarketDataStore(tmp_path / "market-db")

    class Module:
        def fetch_tencent_benchmark_history(self, *args: object, **kwargs: object) -> pd.DataFrame:
            raise OnlineProviderError("tencent down")

        def fetch_benchmark_history(self, *args: object, **kwargs: object) -> pd.DataFrame:
            raise OnlineProviderError("east money down")

    service = OnlineMarketSync(store=store, module_factory=lambda: Module())
    with pytest.raises(OnlineDataError) as excinfo:
        service.fetch_benchmark_bars(date(2026, 11, 1), date(2026, 11, 30))
    message = str(excinfo.value)
    assert "Tencent" in message and "East Money" in message
