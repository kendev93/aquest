from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore
from aquest.strategy_pool import simulation_archive, simulation_ledger, simulations
from aquest.strategy_pool.simulations import PoolSimulations
from aquest.strategy_pool.store import StrategyPoolStore
from aquest.strategy_pool.tracking_store import PoolTrackingStore, dumps
from tests.integration.pool_simulations_support import _signal


def test_rebuild_replays_from_the_original_start_date(tmp_path, monkeypatch):
    """重建删掉旧账本，用原配置从起始日按当前口径重新回放。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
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
                "open": [10.0, 10.5],
                "high": [10.0, 10.5],
                "low": [10.0, 10.5],
                "close": [10.0, 10.5],
                "volume": [1000.0, 1000.0],
                "amount": [10000.0, 10000.0],
                "bar_status": ["completed", "completed"],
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
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    config = {
        "name": "重建盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 5,
    }
    old_key = pool.create(config)
    assert pool.read(old_key)[0]["holding_count"] == 1

    new_key = pool.rebuild(old_key)

    assert new_key != old_key
    assert pool.read(old_key) == []
    rebuilt = pool.read(new_key)[0]
    assert rebuilt["name"] == config["name"]
    assert rebuilt["start_date"] == config["start_date"]
    assert rebuilt["holding_count"] == 1
    assert rebuilt["trades_total"] == 1


def test_buys_from_a_version_created_after_the_open_wait_for_the_next_day(tmp_path, monkeypatch):
    """执行日 09:15 之后才创建的策略版本，其买入信号不能当天开盘成交。"""

    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    for code in ("600000", "600001"):
        store.replace_local_bars(
            "SH",
            code,
            "stock",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(days),
                    "open": [10.0, 10.5],
                    "high": [10.0, 10.5],
                    "low": [10.0, 10.5],
                    "close": [10.0, 10.5],
                    "volume": [1000.0, 1000.0],
                    "amount": [10000.0, 10000.0],
                    "bar_status": ["completed", "completed"],
                }
            ),
        )
    candidate = dumps(
        {
            "config": {},
            "buy_rule": {
                "conditions": [{"left_value": "price.close", "operator": "gt", "right_constant": 0}]
            },
            "sell_rule": {
                "conditions": [{"left_value": "price.close", "operator": "lt", "right_constant": 0}]
            },
        }
    )
    with store.state_write_transaction() as con:
        for version_id, code, created_at in (
            ("old-version", "600000", "2026-11-23T16:00:00"),
            ("new-version", "600001", "2026-11-24T10:00:00"),
        ):
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?, 'annual_return',
                 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [version_id, code, candidate, created_at, created_at],
            )
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [
                            {
                                **_signal("600000", 0.6),
                                "tracking_version_id": "old-version",
                            },
                            {
                                **_signal("600001", 0.5),
                                "tracking_version_id": "new-version",
                            },
                        ],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    key = pool.create(
        {
            "name": "版本生效盘",
            "objective": "annual_return",
            "ranking": "annual_return",
            "direction": "desc",
            "initial_cash": 100_000.0,
            "min_days": 0,
            "start_date": days[0],
            "max_positions": 5,
        }
    )

    result = pool.read(key)[0]
    # 老版本（11-23 创建）正常建仓；新版本 11-24 10:00 才创建，已过开盘窗口。
    assert result["holding_count"] == 1
    assert [position["code"] for position in result["positions"]] == ["600000"]
    assert result["trades_total"] == 1


def test_simulation_fills_slots_with_fresh_signals_not_pool_held_ones(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market-db")
    days = ["2026-11-23", "2026-11-24"]
    monkeypatch.setattr(
        simulations,
        "shanghai_now",
        lambda: datetime(2026, 11, 24, 16, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    for code in ("600000", "600001"):
        store.replace_local_bars(
            "SH",
            code,
            "stock",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(days),
                    "open": [10.0, 10.0],
                    "high": [10.0, 10.0],
                    "low": [10.0, 10.0],
                    "close": [10.0, 10.0],
                    "volume": [1000.0, 1000.0],
                    "amount": [10000.0, 10000.0],
                    "bar_status": ["completed", "completed"],
                }
            ),
        )
        with store.state_write_transaction() as con:
            con.execute(
                """INSERT INTO pool_tracking_versions
                (version_id, market, code, objective, source, signature, candidate_json,
                 created_at, is_current, updated_at) VALUES (?, 'SH', ?, 'annual_return',
                 'automatic', 'sig', ?, ?, TRUE, ?)""",
                [
                    code,
                    code,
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
    with store.state_write_transaction() as con:
        con.execute(
            "INSERT INTO pool_simulation_signals VALUES (?, 'annual_return', ?, ?, ?)",
            [
                date(2026, 11, 23),
                "job-1123",
                dumps(
                    {
                        "buys": [
                            {**_signal("600000", 0.9), "held": True},
                            {**_signal("600001", 0.5), "held": False},
                        ],
                        "exits": [],
                        "rank_version": 2,
                        "holdings": [{"market": "SH", "code": "600000"}],
                    }
                ),
                datetime(2026, 11, 23, 16),
            ],
        )
    config = {
        "name": "新信号盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": days[0],
        "max_positions": 1,
    }
    # 池内已持仓的 600000 是延续信号、得分还更高：预览和成交都只买新信号 600001。
    fresh_state = {
        "cash": 100_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [],
        "equity": [],
        "started": False,
        "paused": False,
        "cursor": None,
        "minimum_signal_date": days[0],
        "warning": None,
    }
    preview = pool._next_actions(config, fresh_state)
    assert preview is not None
    assert [action["symbol"] for action in preview["actions"] if action["direction"] == "BUY"] == [
        "SH600001"
    ]

    key = pool.create(config)
    result = pool.read(key)[0]
    assert result["holding_count"] == 1
    assert result["positions"][0]["code"] == "600001"


def test_resuming_a_never_started_simulation_keeps_its_first_signal_day(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    store.replace_local_bars(
        "SH",
        "600000",
        "stock",
        pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-11-27"]),
                "open": [10.0],
                "high": [10.0],
                "low": [10.0],
                "close": [10.0],
                "volume": [1000.0],
                "amount": [10000.0],
                "bar_status": ["completed"],
            }
        ),
    )
    config = {
        "name": "暂停盘",
        "objective": "annual_return",
        "ranking": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": "2026-11-26",
        "max_positions": 5,
    }
    state = {
        "cash": 100_000.0,
        "positions": {},
        "pending": {},
        "cooldown": {},
        "trades": [],
        "equity": [],
        "started": False,
        "paused": True,
        "cursor": None,
        "minimum_signal_date": "2026-11-26",
        "warning": None,
    }
    with store.state_write_transaction() as con:
        con.execute(
            "INSERT INTO pool_simulations VALUES ('paused', ?, ?)",
            [dumps(config), dumps(state)],
        )

    pool.set_paused("paused", False)

    assert pool._read("paused")[0][2]["minimum_signal_date"] == "2026-11-26"


def test_unfilled_exit_keeps_slot_and_same_day_exit_cannot_reenter():
    from aquest.portfolio_backtest.models import PortfolioBacktestConfig
    from aquest.strategy_pool.simulations import execute_orders

    config = PortfolioBacktestConfig(
        vipdoc_path="",
        universe="codes",
        codes=("SH:600000",),
        selected_signals=("technical.macd",),
        combine_mode="all",
        minimum_matches=None,
        ranking_value="price.close",
        stop_loss_pct=0.2,
    )
    old = _signal("600000", 0.9)
    next_stock = _signal("600001", 0.8)
    state = {
        "cash": 0.0,
        "started": True,
        "cooldown": {},
        "trades": [],
        "positions": {"SH600000": {**old, "size": 1000, "cost": 10000.0, "mark": 10.0}},
        "pending": {"SH600000": {"signal_date": "2026-11-23", "reason": "卖出条件"}},
    }
    execute_orders(
        state,
        [old, next_stock],
        "2026-11-23",
        "2026-11-24",
        lambda symbol: None if symbol == "SH600000" else (9.0, 9.0),
        lambda _: config,
    )
    assert list(state["positions"]) == ["SH600000"]
    assert state["trades"] == []
    execute_orders(
        state,
        [old, next_stock],
        "2026-11-24",
        "2026-11-25",
        lambda _: (9.0, 9.0),
        lambda _: config,
    )
    assert list(state["positions"]) == ["SH600001"]
    assert [trade["direction"] for trade in state["trades"]] == ["SELL", "BUY"]
    assert state["trades"][0]["signal_date"] == "2026-11-23"
    assert state["trades"][1]["rank"] == 2
    assert state["cash"] >= 0


def test_existing_signal_is_recovered_only_with_same_day_ranking(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    PoolTrackingStore(store).bootstrap()
    jobs = PostgresStrategyJobStore(store)
    day = "2026-11-26"
    job = "existing-scan"
    jobs.create(
        job,
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": day},
        description="旧信号",
    )
    jobs.write_result(
        job,
        {
            "results_by_objective": {
                "annual_return": {"buy_signals": [_signal("600000", 0.5)], "sell_signals": []},
            }
        },
    )
    original_time = datetime(2026, 11, 26, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    with store.state_write_transaction() as con:
        row = con.execute("SELECT state_json FROM strategy_jobs WHERE job_id = ?", [job]).fetchone()
        assert row is not None
        state = json.loads(row[0])
        state["finished_at"] = original_time
        con.execute("UPDATE strategy_jobs SET state_json = ? WHERE job_id = ?", [dumps(state), job])
        con.execute(
            """INSERT INTO pool_tracking_versions
               (version_id, market, code, objective, source, signature, candidate_json,
                created_at, is_current, updated_at, summary_json) VALUES
               ('600000', 'SH', '600000', 'annual_return', 'automatic', 'sig', '{}',
                ?, TRUE, ?, ?)""",
            [day, day, dumps({"as_of_date": "2026-11-27", "full_period": {"annual_return": 0.2}})],
        )
    jobs.initialize()
    assert pool.signal_days("annual_return", "composite") == []
    with store.state_write_transaction() as con:
        con.execute(
            "UPDATE pool_tracking_versions SET summary_json = ?",
            [dumps({"as_of_date": day, "full_period": {"annual_return": 0.1}})],
        )
    jobs.initialize()
    assert pool.signal_days("annual_return", "annual_return") == [day]
    with store.state_read_session() as con:
        archive = con.execute("SELECT archived_at FROM pool_simulation_signals").fetchone()
    assert archive == (datetime(2026, 11, 26, 16),)


def test_legacy_signal_day_backfills_only_for_default_order(tmp_path):
    """旧版完整扫描没有排序字段时，仍可按当日原始顺序回放。"""

    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    pool.initialize()
    StrategyPoolStore(store).initialize()
    PoolTrackingStore(store).bootstrap()
    jobs = PostgresStrategyJobStore(store)
    day = "2026-11-25"
    job = "legacy-scan"
    jobs.create(
        job,
        operation="market_strategy_pool_tracking",
        payload={"mode": "signals", "as_of_date": day},
        description="旧版信号",
    )
    jobs.write_result(
        job,
        {
            "results_by_objective": {
                "annual_return": {
                    "buy_signals": [
                        {
                            "market": "SH",
                            "code": "600000",
                            "name": "浦发银行",
                            "tracking_version_id": "v1",
                            "status": "buy",
                        }
                    ],
                    "sell_signals": [],
                },
            },
        },
    )
    finished = datetime(2026, 11, 25, 16, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    with store.state_write_transaction() as con:
        row = con.execute("SELECT state_json FROM strategy_jobs WHERE job_id = ?", [job]).fetchone()
        assert row is not None
        state = json.loads(row[0])
        state["finished_at"] = finished
        con.execute("UPDATE strategy_jobs SET state_json = ? WHERE job_id = ?", [dumps(state), job])
    jobs.initialize()
    assert pool.signal_days("annual_return", "default") == [day]
    assert pool.signal_days("annual_return", "composite") == []
    base_config = {
        "name": "旧信号盘",
        "objective": "annual_return",
        "direction": "desc",
        "initial_cash": 100_000.0,
        "min_days": 0,
        "start_date": day,
        "max_positions": 5,
    }
    assert pool.create({**base_config, "ranking": "default"})
    with pytest.raises(ValueError):
        pool.create({**base_config, "ranking": "composite"})


def test_latest_complete_archive_updates_until_simulation_consumes_it(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    envelope = {"payload": {"mode": "signals", "as_of_date": "2026-11-25"}}
    result = {
        "simulation_rank_version": 2,
        "results_by_objective": {
            "annual_return": {
                "buy_signals": [_signal("600000", 0.5)],
                "sell_signals": [],
                "holding_snapshot_complete": True,
                "model_portfolio": {"available": True, "holdings": []},
            }
        },
    }
    with store.state_write_transaction() as con:
        simulation_archive.archive_simulation_signals(con, "first", envelope, result)
        simulation_archive.archive_simulation_signals(con, "latest", envelope, result)
        assert con.execute("SELECT source_job FROM pool_simulation_signals").fetchone() == (
            "latest",
        )
        con.execute(
            "INSERT INTO pool_simulations VALUES (?, ?, ?)",
            ["account", dumps({"objective": "annual_return"}), dumps({"cursor": "2026-11-25"})],
        )
        simulation_archive.archive_simulation_signals(con, "after-execution", envelope, result)
        assert con.execute("SELECT source_job FROM pool_simulation_signals").fetchone() == (
            "latest",
        )


def test_archive_keeps_first_available_time_and_refuses_late_rewrites(
    tmp_path, monkeypatch
) -> None:
    """重算不能改晚首次归档时间；过了执行窗口连内容也不能再覆盖。

    2026-12-04 的信号在当天 20:00 就已归档，之后研究完成触发的自动刷新在
    12-05、12-07 反复重算同一信号日，把 archived_at 刷成了 12-07 14:56，
    模拟盘因此误判「12-04 的信号在 12-07 开盘后才生成」。首次时间必须钉住。
    """

    store = MarketDataStore(tmp_path / "market-db")
    store.save_market_trading_calendar(
        [date(2026, 12, 4), date(2026, 12, 7)],
        source="eastmoney_sse_composite",
        coverage_start=date(2026, 12, 1),
        coverage_end=date(2026, 12, 7),
    )
    envelope = {"payload": {"mode": "signals", "as_of_date": "2026-12-04"}}

    def result(code: str) -> dict:
        return {
            "simulation_rank_version": 2,
            "results_by_objective": {
                "annual_return": {
                    "buy_signals": [_signal(code, 0.5)],
                    "sell_signals": [],
                    "holding_snapshot_complete": True,
                    "model_portfolio": {"available": True, "holdings": []},
                }
            },
        }

    def archive_at(when: datetime, job: str, code: str) -> None:
        monkeypatch.setattr(simulation_archive, "shanghai_now", lambda: when)
        with store.state_write_transaction() as con:
            simulation_archive.archive_simulation_signals(
                con, job, envelope, result(code), market_store=store
            )

    shanghai = ZoneInfo("Asia/Shanghai")
    archive_at(datetime(2026, 12, 4, 20, 0, tzinfo=shanghai), "first", "600000")
    # 12-05 重算：仍在 12-07 09:15 执行窗口内，内容可以更新，但首次时间必须保留。
    archive_at(datetime(2026, 12, 5, 10, 0, tzinfo=shanghai), "second", "600001")
    with store.state_read_session() as con:
        archived_at, entries_json = con.execute(
            "SELECT archived_at, entries_json FROM pool_simulation_signals"
        ).fetchone()
    assert archived_at == datetime(2026, 12, 4, 20, 0)
    assert json.loads(entries_json)["buys"][0]["code"] == "600001"

    # 12-07 14:56 重算：执行窗口已过，内容也不能覆盖。
    archive_at(datetime(2026, 12, 7, 14, 56, tzinfo=shanghai), "late", "600002")
    with store.state_read_session() as con:
        archived_at, entries_json = con.execute(
            "SELECT archived_at, entries_json FROM pool_simulation_signals"
        ).fetchone()
    assert archived_at == datetime(2026, 12, 4, 20, 0)
    assert json.loads(entries_json)["buys"][0]["code"] == "600001"


def test_pool_opening_filter_uses_current_name_for_st_and_delisting(tmp_path):
    store = MarketDataStore(tmp_path / "market-db")
    pool = PoolSimulations(store)
    settings = StrategyPoolStore(store)
    store.status()
    with store.locked_write_transaction() as con:
        con.execute(
            "INSERT INTO instruments (market,code,name,instrument_type,updated_at) "
            "VALUES ('SH','600000','浦发银行','stock',current_timestamp)"
        )
    settings.save_research_settings(boards=["main"], exclude_st=True)
    archived = [{**_signal("600000", 0.5), "name": "浦发银行"}]
    assert pool._eligible_opening_buys(archived) == archived
    store.update_instrument_names({("SH", "600000"): "*ST浦发"})
    assert pool._eligible_opening_buys(archived) == []
    store.update_instrument_names({("SH", "600000"): "浦发银行"})
    assert pool._eligible_opening_buys([{**archived[0], "name": "*ST浦发"}])


def test_incremental_ledger_migrates_legacy_and_retries_atomically(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market")
    pool = PoolSimulations(store)
    initial = {
        "cursor": "2026-01-01",
        "equity": [{"date": "2026-01-02", "value": 100.0}],
        "trades": [{"date": "2026-01-02", "direction": "BUY"}],
    }
    with store.state_write_transaction() as connection:
        connection.execute(
            "INSERT INTO pool_simulations VALUES (?, ?, ?)", ["legacy", "{}", dumps(initial)]
        )

    _, _, state = pool._read("legacy")[0]
    state["equity"].append({"date": "2026-01-05", "value": 105.0})
    state["cursor"] = "2026-01-02"

    def fail_checkpoint(value):
        if "_ledger_counts" in value:
            raise RuntimeError("interrupted checkpoint")
        return dumps(value)

    with monkeypatch.context() as patch:
        patch.setattr(simulation_ledger, "dumps", fail_checkpoint)
        with pytest.raises(RuntimeError, match="interrupted checkpoint"):
            pool._save("legacy", state)

    assert pool._read("legacy")[0][2] == initial
    with store.state_read_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM pool_simulation_ledger").fetchone()[0] == 0

    pool._save("legacy", state)
    _, _, stale = pool._read("legacy")[0]
    assert stale == state
    state["equity"].append({"date": "2026-01-06", "value": 103.0})
    state["trades"].append({"date": "2026-01-06", "direction": "SELL"})
    state["cursor"] = "2026-01-05"
    pool._save("legacy", state)

    with pytest.raises(ValueError, match="账本已更新"):
        pool._save("legacy", stale)
    assert pool._read("legacy")[0][2] == state
    with store.state_read_session() as connection:
        rows = connection.execute(
            "SELECT delta_json FROM pool_simulation_ledger ORDER BY seq"
        ).fetchall()
        assert [len(json.loads(row[0])["equity"]) for row in rows] == [2, 1]

    pool.delete("legacy")
    with store.state_read_session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM pool_simulation_ledger").fetchone()[0] == 0
