from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool import simulation_archive, simulations
from aquest.strategy_pool.simulations import PoolSimulations
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore, dumps
from tests.integration.pool_simulations_support import _signal


def test_archive_records_replayed_flag(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "job-replay",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25", "replayed": True}},
            {
                "simulation_rank_version": 2,
                "results_by_objective": {
                    "annual_return": {
                        "buy_signals": [_signal("600000", 0.5)],
                        "sell_signals": [],
                    },
                },
            },
        )
        row = con.execute("SELECT entries_json FROM pool_simulation_signals").fetchone()
    assert json.loads(row[0])["replayed"] is True


def test_archive_single_objective_scan_keeps_the_other_board(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")

    def board(code_annual: str, code_sharpe: str) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {"buy_signals": [_signal(code_annual, 0.5)], "sell_signals": []},
                "sharpe": {"buy_signals": [_signal(code_sharpe, 0.6)], "sell_signals": []},
            },
        }

    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "full",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}},
            board("600000", "600001"),
        )
        simulation_archive.archive_simulation_signals(
            con,
            "single",
            {
                "payload": {
                    "mode": "signals",
                    "objective": "annual_return",
                    "dual_objectives": False,
                    "as_of_date": "2026-11-26",
                }
            },
            board("600002", "600003"),
        )
        rows = con.execute(
            "SELECT objective, CAST(trade_date AS VARCHAR) FROM pool_simulation_signals"
            " ORDER BY 1, 2"
        ).fetchall()
    # 单目标刷新只写年化；夏普仍停在 11-25，不能被 11-26 的缓存摘要覆盖。
    assert [tuple(row) for row in rows] == [
        ("annual_return", "2026-11-25"),
        ("annual_return", "2026-11-26"),
        ("sharpe", "2026-11-25"),
    ]


def test_archive_stores_holding_snapshot_only_when_complete(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")

    def board(complete: bool) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {
                    "holding_snapshot_complete": complete,
                    "buy_signals": (
                        [_signal("600001", 0.6), _signal("600000", 0.5)] if complete else []
                    ),
                    "sell_signals": [],
                    "model_portfolio": {
                        "available": True,
                        "holdings": [{"market": "SH", "code": "600000", "name": "测试"}],
                    },
                },
            },
        }

    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(
            con,
            "job-complete",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}},
            board(True),
        )
        simulation_archive.archive_simulation_signals(
            con,
            "job-incomplete",
            {"payload": {"mode": "signals", "as_of_date": "2026-11-26"}},
            board(False),
        )
        rows = dict(
            con.execute("SELECT trade_date, entries_json FROM pool_simulation_signals").fetchall()
        )
    entries = json.loads(rows[date(2026, 11, 25)])
    assert entries["holdings"] == [{"market": "SH", "code": "600000"}]
    # 买入行带显式持仓标记：池内已持仓的是延续信号，模拟盘补位会跳过。
    assert {item["code"]: item["held"] for item in entries["buys"]} == {
        "600001": False,
        "600000": True,
    }
    # 快照不完整（单只补跑、逐股回放失败）时不写：宁可不判离场，不能误清仓。
    assert "holdings" not in json.loads(rows[date(2026, 11, 26)])


def test_enrich_archive_holdings_backfills_recent_snapshots(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    jobs = PostgresStrategyJobStore(store)
    jobs.initialize()
    for day, complete in (("2026-11-25", True), ("2026-11-26", False)):
        jobs.create(
            f"job-{day}",
            operation="market_strategy_pool_tracking",
            payload={"mode": "signals", "as_of_date": day},
            description="扫描",
        )
        jobs.write_result(
            f"job-{day}",
            {
                "holding_snapshot_complete": complete,
                "results_by_objective": {
                    "annual_return": {
                        "holding_snapshot_complete": complete,
                        "buy_signals": [],
                        "sell_signals": [],
                        "model_portfolio": {
                            "available": True,
                            "holdings": [{"market": "SH", "code": "600000"}],
                        },
                    },
                },
            },
        )
    with store.state_write_transaction() as con:
        for day in ("2026-11-25", "2026-11-26"):
            con.execute(
                "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
                [
                    date.fromisoformat(day),
                    f"job-{day}",
                    dumps({"buys": [], "exits": [], "rank_version": 2}),
                    datetime.fromisoformat(f"{day}T16:00:00"),
                ],
            )
        simulation_archive.enrich_archive_holdings(con)
        rows = dict(
            con.execute("SELECT trade_date, entries_json FROM pool_simulation_signals").fetchall()
        )
    assert json.loads(rows[date(2026, 11, 25)])["holdings"] == [{"market": "SH", "code": "600000"}]
    assert "holdings" not in json.loads(rows[date(2026, 11, 26)])


def test_simulation_exits_a_position_the_pool_snapshot_no_longer_holds(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {"stop_loss_pct": 0.5},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 收盘快照里已经没有这只票：模拟盘要按池内名单离场，而不是一直拿着。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps({"buys": [], "exits": [], "rank_version": 2, "holdings": []}),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "换策盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    account = pool.read(key)[0]
    assert account["holding_count"] == 1

    preview = account["next_actions"]
    assert preview is not None
    assert preview["signal_date"] == days[1]
    assert [action["reason"] for action in preview["actions"] if action["direction"] == "SELL"] == [
        "策略已更换"
    ]

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    result = pool.read(key)[0]
    assert result["holding_count"] == 0
    sell = next(trade for trade in result["trades"] if trade["direction"] == "SELL")
    assert sell["reason"] == "策略已更换"
    assert sell["signal_date"] == days[1]
    assert sell["date"] == days[2]
    assert sell["price"] == pytest.approx(11.0)

    # 旧归档没有持仓快照时维持原逻辑：继续按建仓时的策略版本判定离场。
    with store.state_write_transaction() as con:
        con.execute(
            "UPDATE pool_simulation_signals SET entries_json = ? "
            "WHERE trade_date = ? AND objective = 'annual_return'",
            [dumps({"buys": [], "exits": [], "rank_version": 2}), date(2026, 11, 24)],
        )
    plain = pool.create({**config, "name": "无快照盘"})
    assert pool.read(plain)[0]["holding_count"] == 1


def test_snapshot_gap_with_the_same_version_does_not_replace_the_strategy(
    tmp_path, monkeypatch
) -> None:
    """池内账户到期卖出后重新触发买入，快照会短暂为空；版本没变不算换策。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {"stop_loss_pct": 0.5},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 池内账户已清仓、又触发买入待成交：快照为空，但版本仍是建仓时那个。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "版本未变盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    account = pool.read(key)[0]
    assert account["holding_count"] == 1
    preview = account["next_actions"]
    assert preview is not None
    assert [action for action in preview["actions"] if action["direction"] == "SELL"] == []

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    assert pool.read(key)[0]["holding_count"] == 1

    # 版本真的变了（或归档完全不再提这只票），才按「策略已更换」离场。
    assert simulations._strategy_replaced(
        "SH600000", {"tracking_version_id": "600000"}, set(), {}, set()
    )
    assert simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "replacement"},
        set(),
    )
    assert not simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "600000"},
        set(),
    )
    # 新版本在执行时点之后才创建：先不换策，下个交易日才生效。
    assert not simulations._strategy_replaced(
        "SH600000",
        {"tracking_version_id": "600000"},
        set(),
        {"SH600000": "replacement"},
        {"replacement"},
    )


def test_archived_exit_sells_even_when_the_local_rules_do_not_fire(tmp_path, monkeypatch):
    """策略池账户判定持有到期时，模拟盘按归档信号卖出，而不是用自己的持仓起点重算。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24", "2026-11-25"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(days),
                "open": [10.0, 10.5, 11.0],
                "high": [10.0, 10.5, 11.0],
                "low": [10.0, 10.5, 11.0],
                "close": [10.0, 10.5, 11.0],
                "volume": [1000.0] * 3,
                "amount": [10000.0] * 3,
                "bar_status": ["completed"] * 3,
            }
        ),
    )
    with store.state_write_transaction() as con:
        con.execute(
            """INSERT INTO pool_tracking_versions
            (version_id, market, code, objective, source, signature, candidate_json,
             created_at, is_current, updated_at) VALUES ('600000', 'SH', '600000',
             'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
            [
                dumps(
                    {
                        "config": {},
                        "buy_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "gt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                        "sell_rule": {
                            "conditions": [
                                {
                                    "left_value": "price.close",
                                    "operator": "lt",
                                    "right_constant": 0,
                                }
                            ]
                        },
                    }
                ),
                days[0],
                days[0],
            ],
        )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
        # 11-24 池内账户判定持有到期；模拟盘自己的持仓起点更晚，本地重算不会卖。
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 24),
                "job-1124",
                dumps(
                    {
                        "buys": [_signal("600000", 0.5)],
                        "exits": [{"market": "SH", "code": "600000", "reason": "持有到期"}],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 24, 16),
            ],
        )
    config = {
        "name": "归档卖出盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    key = pool.create(config)
    assert pool.read(key)[0]["holding_count"] == 1

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    result = pool.read(key)[0]
    assert result["holding_count"] == 0
    sell = next(trade for trade in result["trades"] if trade["direction"] == "SELL")
    assert sell["reason"] == "持有到期"
    assert sell["signal_date"] == days[1]
    assert sell["date"] == days[2]


def test_archived_risk_exit_applies_version_cooldown_before_rebuy(tmp_path, monkeypatch):
    """归档的风控卖出同样要按版本冷却天数挡住后续回补。

    模拟盘直接执行归档卖出时不再跑本地风控判定；若不按归档原因还原冷却天数，
    止损后的冷却期恒为 0 天，空位一腾出来就会立刻买回同一只标的。
    """

    store = MarketDataStore(tmp_path / "market-db")
    days = [
        "2026-11-23",
        "2026-11-24",
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
        "2026-11-30",
    ]
    codes = ["600000", "600001", "600002", "600003"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    for code in codes:
        store.replace_local_bars(
            "SH",
            code,
            "stock",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(days),
                    "open": [10.0] * len(days),
                    "high": [10.0] * len(days),
                    "low": [10.0] * len(days),
                    "close": [10.0] * len(days),
                    "volume": [1000.0] * len(days),
                    "amount": [10000.0] * len(days),
                    "bar_status": ["completed"] * len(days),
                }
            ),
        )
    rules = {
        "buy_rule": {
            "conditions": [{"left_value": "price.close", "operator": "gt", "right_constant": 0}]
        },
        "sell_rule": {
            "conditions": [{"left_value": "price.close", "operator": "lt", "right_constant": 0}]
        },
    }
    archive_days = [
        (
            days[0],
            [_signal(code, 1 - index * 0.1) for index, code in enumerate(codes)],
            [],
            codes,
        ),
        (days[1], [], [{"market": "SH", "code": codes[0], "reason": "止损"}], codes),
        (
            days[2],
            [_signal(codes[0], 0.9)],
            [{"market": "SH", "code": codes[1], "reason": "卖出条件"}],
            codes[1:],
        ),
        (
            days[3],
            [_signal(codes[0], 0.9)],
            [{"market": "SH", "code": codes[2], "reason": "卖出条件"}],
            codes[2:],
        ),
        (
            days[4],
            [_signal(codes[0], 0.9)],
            [{"market": "SH", "code": codes[3], "reason": "卖出条件"}],
            codes[3:],
        ),
    ]
    with store.state_write_transaction() as con:
        for code in codes:
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?,
                 'annual_return', 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [
                    code,
                    code,
                    dumps(
                        {
                            "config": {
                                "stop_loss_pct": 0.2,
                                "stop_loss_cooldown_days": 2,
                            },
                            **rules,
                        }
                    ),
                    days[0],
                    days[0],
                ],
            )
        for day, buys, exits, held in archive_days:
            con.execute(
                "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
                [
                    date.fromisoformat(day),
                    f"job-{day}",
                    dumps(
                        {
                            "buys": buys,
                            "exits": exits,
                            "rank_version": 2,
                            "holdings": [{"market": "SH", "code": code} for code in held],
                        }
                    ),
                    datetime.fromisoformat(f"{day}T16:00:00"),
                ],
            )
    key = pool.create(
        {
            "name": "冷却盘",
            "objective": "annual_return",
            "ranking": "annual_return",
            "direction": "desc",
            "initial_cash": 100_000.0,
            "min_days": 0,
            "start_date": days[0],
            "max_positions": 4,
        }
    )
    assert pool.read(key)[0]["holding_count"] == 4

    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 30, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool.advance()
    trades = pool.read(key)[0]["trades"]
    stop = next(
        trade for trade in trades if trade["direction"] == "SELL" and trade["reason"] == "止损"
    )
    assert stop["symbol"] == "SH600000"
    assert stop["date"] == days[2]
    # 冷却 2 个交易日：成交日后的 11-26、11-27 都不能买回，11-30 空位腾出后才重新建仓。
    assert sorted(
        trade["date"]
        for trade in trades
        if trade["direction"] == "BUY" and trade["symbol"] == "SH600000"
    ) == [days[1], days[5]]
