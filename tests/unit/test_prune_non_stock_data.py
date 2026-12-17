"""scripts/prune_non_stock_data.py 的行为测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from aquest.market_data.store import MarketDataStore

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "prune_non_stock_data.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("prune_non_stock_data", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prune_module = _load_module()


def _seed(path: Path) -> None:
    store = MarketDataStore(path)
    values = [
        ("SH", "600000", "stock", "main"),
        ("SZ", "000001", "stock", "main"),
        ("SH", "688001", "stock", "star"),
        ("SH", "510300", "fund", "main"),
        ("SH", "000001", "index", "main"),
        ("SH", "900001", "stock", "b_share"),
        ("SZ", "200001", "stock", "b_share"),
    ]
    try:
        with store._connect() as connection:
            for market, code, instrument_type, board in values:
                connection.execute(
                    "INSERT INTO instruments "
                    "(market, code, name, instrument_type, board, bar_count, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 0, TIMESTAMP '2026-01-01 00:00:00')",
                    [market, code, code, instrument_type, board],
                )
                connection.execute(
                    "INSERT INTO daily_bars ("
                    "market, code, instrument_type, board, trade_date, open, high, low, close, "
                    "volume, amount, source, provider, price_basis, bar_status, imported_at"
                    ") VALUES (?, ?, ?, ?, DATE '2026-01-05', 1, 1, 1, 1, 1, 1, "
                    "'local', 'local', 'raw', 'completed', TIMESTAMP '2026-01-05 00:00:00')",
                    [market, code, instrument_type, board],
                )
                connection.execute(
                    "INSERT INTO indicator_cache ("
                    "market, code, timeframe, price_basis, formula_id, formula_version, "
                    "data_fingerprint, bar_offset, data_length, values_blob, signals_blob, "
                    "computed_at) VALUES (?, ?, 'daily', 'raw', 'probe', '1', 'fp', 0, 1, "
                    "'\\x00'::bytea, '\\x00'::bytea, TIMESTAMP '2026-01-05 00:00:00')",
                    [market, code],
                )
    finally:
        store.close_postgres_state()


def _counts(path: Path) -> dict[str, int]:
    store = MarketDataStore(path, read_only=True)
    try:
        with store.read_session() as connection:
            return {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("instruments", "daily_bars", "indicator_cache")
            }
    finally:
        store.close_postgres_state()


def test_dry_run_leaves_the_database_untouched(tmp_path: Path, capsys) -> None:
    database = tmp_path / "market-db"
    _seed(database)

    assert prune_module.main(["--database", str(database)]) == 0

    out = capsys.readouterr().out
    assert "fund" in out and "index" in out and "b_share" in out
    assert "体检模式" in out
    assert _counts(database) == {"instruments": 7, "daily_bars": 7, "indicator_cache": 7}


def test_apply_deletes_non_stock_rows_only(tmp_path: Path, capsys) -> None:
    database = tmp_path / "market-db"
    _seed(database)

    assert prune_module.main(["--database", str(database), "--apply", "--yes"]) == 0

    assert _counts(database) == {"instruments": 3, "daily_bars": 3, "indicator_cache": 3}
    store = MarketDataStore(database, read_only=True)
    try:
        with store.read_session() as connection:
            rows = connection.execute(
                "SELECT instrument_type, board FROM instruments ORDER BY code"
            ).fetchall()
            remaining = {(row[0], row[1]) for row in rows}
    finally:
        store.close_postgres_state()
    # 3 只 A 股留下；B 股虽然 instrument_type 是 stock，也一并删掉。
    assert remaining == {("stock", "main"), ("stock", "star")}
    assert "已删除" in capsys.readouterr().out


def test_apply_is_a_noop_when_the_store_is_already_stock_only(tmp_path: Path, capsys) -> None:
    database = tmp_path / "market-db"
    _seed(database)
    prune_module.main(["--database", str(database), "--apply", "--yes"])

    capsys.readouterr()
    assert prune_module.main(["--database", str(database), "--apply", "--yes"]) == 0

    assert "没有需要删除的非股票数据" in capsys.readouterr().out
    assert _counts(database) == {"instruments": 3, "daily_bars": 3, "indicator_cache": 3}


def test_cancelled_confirmation_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "market-db"
    _seed(database)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")

    assert prune_module.main(["--database", str(database), "--apply"]) == 0

    assert _counts(database) == {"instruments": 7, "daily_bars": 7, "indicator_cache": 7}


def test_b_shares_are_dropped_even_though_their_type_is_stock(tmp_path: Path) -> None:
    """B 股的 instrument_type 是 stock，只看类型会整批漏掉。"""

    database = tmp_path / "market-db"
    _seed(database)
    prune_module.main(["--database", str(database), "--apply", "--yes"])

    store = MarketDataStore(database, read_only=True)
    try:
        with store.read_session() as connection:
            codes = {
                row[0] for row in connection.execute("SELECT code FROM instruments").fetchall()
            }
    finally:
        store.close_postgres_state()
    assert "900001" not in codes and "200001" not in codes
    assert {"600000", "000001", "688001"} == codes
