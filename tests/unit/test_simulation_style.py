from __future__ import annotations

import json
from datetime import date
from typing import Any

from aquest.market_data.benchmark import (
    MARKET_CAP_SNAPSHOT_META_KEY,
    refresh_market_cap_snapshot,
)
from aquest.strategy_pool.simulation_style import (
    position_market_cap_style,
    read_market_cap_snapshot,
)


class _MetaStore:
    def __init__(self, meta: dict[str, str] | None = None) -> None:
        self.meta = dict(meta or {})

    def get_meta(self, key: str) -> str | None:
        return self.meta.get(key)

    def set_meta(self, key: str, value: str) -> None:
        self.meta[key] = value


def test_position_market_cap_style_buckets_and_median() -> None:
    store = _MetaStore(
        {
            MARKET_CAP_SNAPSHOT_META_KEY: json.dumps(
                {
                    "as_of": "2026-12-30",
                    "float_mv": {
                        "SH600000": 10.5,
                        "SZ000001": 30.0,
                        "SH600001": 120.0,
                        "SH600002": 500.0,
                    },
                }
            )
        }
    )
    snapshot = read_market_cap_snapshot(store)
    positions = [
        {"market": "SH", "code": "600000", "name": "浦发银行"},
        {"market": "SZ", "code": "000001", "name": "平安银行"},
        {"market": "SH", "code": "600001", "name": "邯郸钢铁"},
        {"market": "SH", "code": "600002", "name": "苏宁电器"},
        {"market": "SH", "code": "600003", "name": "无市值样本"},
    ]

    style = position_market_cap_style(positions, snapshot)

    assert style is not None
    assert style["as_of"] == "2026-12-30"
    assert style["covered"] == 4
    assert style["total_positions"] == 5
    assert style["median_mv"] == 75.0
    assert style["mean_mv"] == 165.12
    assert {bucket["key"]: bucket["count"] for bucket in style["buckets"]} == {
        "lt20": 1,
        "20_50": 1,
        "50_100": 0,
        "100_300": 1,
        "ge300": 1,
    }
    assert [row["symbol"] for row in style["positions"]] == [
        "SH600002",
        "SH600001",
        "SZ000001",
        "SH600000",
    ]


def test_position_market_cap_style_returns_none_without_snapshot_or_positions() -> None:
    positions = [{"market": "SH", "code": "600000", "name": "浦发银行"}]

    assert position_market_cap_style(positions, (None, {})) is None
    assert position_market_cap_style([], ("2026-12-30", {"SH600000": 10.0})) is None
    assert read_market_cap_snapshot(_MetaStore({"market_cap_snapshot": "{"})) == (None, {})


def test_refresh_market_cap_snapshot_persists_cleaned_caps() -> None:
    store = _MetaStore()

    class _Source:
        def fetch_market_caps(self) -> dict[str, Any]:
            return {"SH600000": 10.5, "SZ000001": "bad", "SH600001": -1}

    count = refresh_market_cap_snapshot(store, _Source(), as_of=date(2026, 12, 30))

    assert count == 1
    payload = json.loads(store.meta[MARKET_CAP_SNAPSHOT_META_KEY])
    assert payload == {"as_of": "2026-12-30", "float_mv": {"SH600000": 10.5}}


def test_fetch_market_caps_parses_eastmoney_rows() -> None:
    from aquest.adapters.online_market_client import OnlineMarketClient

    class _Transport:
        def __call__(self, url: str, params: dict[str, object], timeout: float) -> object:
            assert params["fields"] == "f12,f21"
            return {
                "data": {
                    "total": 3,
                    "diff": [
                        {"f12": "600000", "f21": 123_000_000_00},
                        {"f12": "000001", "f21": 45_000_000_00},
                        {"f12": "900901", "f21": 0},
                    ],
                }
            }

    caps = OnlineMarketClient(transport=_Transport()).fetch_market_caps(timeout=5.0)

    assert caps == {"SH600000": 123.0, "SZ000001": 45.0}


def test_read_market_cap_snapshot_prefers_daily_market_cap_table(tmp_path) -> None:
    from aquest.market_data.market_caps import MarketCapDailyRecord
    from aquest.market_data.store import MarketDataStore

    store = MarketDataStore(tmp_path / "style-db")
    store.upsert_market_cap_daily(
        [
            MarketCapDailyRecord(
                market="SH",
                code="600000",
                trade_date=date(2026, 12, 30),
                close_price=10.0,
                total_market_cap=30e8,
                float_market_cap=10e8,
                total_shares=3e8,
                float_shares=1e8,
            )
        ]
    )

    assert read_market_cap_snapshot(store, [("SH", "600000")]) == (
        "2026-12-30",
        {"SH600000": 10.0},
    )


def test_fetch_market_caps_uses_tencent_quotes_when_symbols_given() -> None:
    from aquest.adapters.online_market_client import OnlineMarketClient

    fields = ["0"] * 60
    fields[2] = "601088"
    fields[44] = "8954.12"
    payload = 'v_sh601088="' + "~".join(fields) + '";'

    class _Transport:
        def __call__(self, url: str, params: dict[str, object], timeout: float) -> object:
            assert url == "https://qt.gtimg.cn/q"
            assert params["q"] == "sh601088"
            return payload.encode("gbk")

    caps = OnlineMarketClient(transport=_Transport()).fetch_market_caps(
        timeout=5.0, symbols=["SH601088"]
    )

    assert caps == {"SH601088": 8954.12}
