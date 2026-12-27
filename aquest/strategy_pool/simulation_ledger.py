"""PostgreSQL persistence for simulation accounts and their append-only history."""

from __future__ import annotations

import json
from typing import Any

from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import STATE_WRITE_LOCK

from .tracking_store import dumps


class SimulationLedger:
    def __init__(self, store: MarketDataStore) -> None:
        self.store = store

    def create(self, key: str, config: dict[str, Any], state: dict[str, Any]) -> None:
        with self.store.state_write_transaction() as connection:
            connection.execute(
                "INSERT INTO pool_simulations VALUES (?, ?, ?)",
                [key, dumps(config), dumps(state)],
            )

    def save_config(self, key: str, config: dict[str, Any]) -> None:
        with self.store.state_write_transaction() as connection:
            connection.execute(
                "UPDATE pool_simulations SET config_json = ? WHERE simulation_id = ?",
                [dumps(config), key],
            )

    def delete(self, key: str) -> None:
        with self.store.state_write_transaction() as connection:
            connection.execute("DELETE FROM pool_simulations WHERE simulation_id = ?", [key])

    def read(
        self, simulation_id: str | None = None
    ) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        with STATE_WRITE_LOCK, self.store.state_read_session() as connection:
            rows = connection.execute(
                """
                SELECT a.simulation_id, a.config_json, a.state_json, history.deltas
                FROM pool_simulations AS a
                LEFT JOIN LATERAL (
                    SELECT string_agg(delta_json, ',' ORDER BY seq) AS deltas
                    FROM pool_simulation_ledger WHERE simulation_id = a.simulation_id
                ) AS history ON TRUE
                WHERE ? IS NULL OR a.simulation_id = ? ORDER BY a.simulation_id
                """,
                [simulation_id, simulation_id],
            ).fetchall()
        accounts = []
        for key, config, payload, history in rows:
            state = json.loads(payload)
            if "_ledger_revision" in state:
                for delta in json.loads(f"[{history or ''}]"):
                    state["equity"].extend(delta["equity"])
                    state["trades"].extend(delta["trades"])
                if [len(state["equity"]), len(state["trades"])] != state.pop("_ledger_counts"):
                    raise ValueError("模拟盘历史账本和游标不一致")
            accounts.append((str(key), json.loads(config), state))
        return accounts

    def save(self, key: str, state: dict[str, Any]) -> None:
        with self.store.state_write_transaction() as connection:
            row = connection.execute(
                "SELECT state_json FROM pool_simulations WHERE simulation_id = ? FOR UPDATE",
                [key],
            ).fetchone()
            if row is None:
                raise KeyError(key)
            saved = json.loads(row[0])
            revision = saved.get("_ledger_revision")
            if revision != state.get("_ledger_revision"):
                raise ValueError("模拟盘账本已更新，请重新读取")
            equity_count, trade_count = saved.get("_ledger_counts", (0, 0))
            equity, trades = state["equity"], state["trades"]
            if len(equity) < equity_count or len(trades) < trade_count:
                raise ValueError("模拟盘历史只能追加，请通过重建重新回放")
            next_revision = (revision or 0) + 1
            new_equity, new_trades = equity[equity_count:], trades[trade_count:]
            if new_equity or new_trades:
                connection.execute(
                    "INSERT INTO pool_simulation_ledger (simulation_id, seq, delta_json) "
                    "VALUES (?, ?, ?)",
                    [key, next_revision, dumps({"equity": new_equity, "trades": new_trades})],
                )
            checkpoint = {
                **state,
                "equity": [],
                "trades": [],
                "_ledger_revision": next_revision,
                "_ledger_counts": [len(equity), len(trades)],
            }
            connection.execute(
                "UPDATE pool_simulations SET state_json = ? WHERE simulation_id = ?",
                [dumps(checkpoint), key],
            )
        state["_ledger_revision"] = next_revision
