"""PostgreSQL 运行期表结构与初始化逻辑。

所有业务表统一放在当前连接的 ``search_path`` 首个 schema 中：生产环境为
``public``，测试环境按每次会话的临时 schema 隔离。DDL 均保持幂等，启动时
只在表或函数缺失时执行一次。
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

# 状态表：策略池、跟踪账户、任务队列与模拟盘账本。
STATE_TABLES: dict[str, tuple[str, ...]] = {
    "strategy_jobs": (
        "job_id text PRIMARY KEY",
        "operation text NOT NULL",
        "request_json text NOT NULL",
        "state_json text NOT NULL",
        "result_json text",
        "has_result boolean DEFAULT false",
        "status text NOT NULL",
        "cancel_requested boolean NOT NULL DEFAULT false",
        "worker_id text",
        "created_at double precision NOT NULL",
        "heartbeat_at double precision NOT NULL",
        "updated_at double precision NOT NULL",
    ),
    "strategy_pool_entries": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "annual_candidate_json text",
        "sharpe_candidate_json text",
        "manual_annual_json text",
        "manual_sharpe_json text",
        "status text NOT NULL DEFAULT 'pending'",
        "last_error text NOT NULL DEFAULT ''",
        "data_fingerprint text NOT NULL DEFAULT ''",
        "market_fingerprint text NOT NULL DEFAULT ''",
        "config_fingerprint text NOT NULL DEFAULT ''",
        "source_job_id text NOT NULL DEFAULT ''",
        "updated_at timestamp NOT NULL",
        "benchmark_json text",
    ),
    "strategy_pool_focus": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_focus_groups": (
        "group_id text PRIMARY KEY",
        "name text NOT NULL UNIQUE",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_focus_members": (
        "group_id text NOT NULL",
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
    ),
    "strategy_pool_research_settings": (
        "id integer PRIMARY KEY",
        "boards_json text NOT NULL",
        "exclude_st boolean NOT NULL DEFAULT false",
        "updated_at timestamp NOT NULL",
    ),
    "pool_tracking_versions": (
        "version_id text PRIMARY KEY",
        "market text NOT NULL",
        "code text NOT NULL",
        "objective text NOT NULL",
        "source text NOT NULL",
        "signature text NOT NULL",
        "candidate_json text NOT NULL",
        "created_at text NOT NULL",
        "launch_data_date text",
        "stopped_at text",
        "is_current boolean NOT NULL",
        "summary_json text",
        "snapshot bytea",
        "status text NOT NULL DEFAULT 'pending'",
        "last_error text NOT NULL DEFAULT ''",
        "updated_at text NOT NULL",
    ),
    "pool_simulation_signals": (
        "trade_date date NOT NULL",
        "objective text NOT NULL",
        "source_job text NOT NULL",
        "entries_json text NOT NULL",
        "archived_at timestamp NOT NULL",
    ),
    "pool_simulations": (
        "simulation_id text PRIMARY KEY",
        "config_json text NOT NULL",
        "state_json text NOT NULL",
    ),
    "pool_simulation_ledger": (
        "simulation_id text NOT NULL REFERENCES pool_simulations(simulation_id) ON DELETE CASCADE",
        "seq bigint NOT NULL",
        "delta_json text NOT NULL",
    ),
}

COMPOSITE_PRIMARY_KEYS: dict[str, str] = {
    "strategy_pool_entries": "market, code",
    "strategy_pool_focus": "market, code",
    "strategy_pool_focus_members": "group_id, market, code",
    "pool_simulation_signals": "trade_date, objective",
    "pool_simulation_ledger": "simulation_id, seq",
}

MARKET_TABLES: dict[str, tuple[str, ...]] = {
    "instruments": (
        "market text NOT NULL",
        "code text NOT NULL",
        "name text",
        "instrument_type text NOT NULL",
        "board text NOT NULL DEFAULT 'main'",
        "source_path text",
        "first_date date",
        "last_date date",
        "bar_count bigint NOT NULL DEFAULT 0",
        "source_state text NOT NULL DEFAULT 'active'",
        "last_provider text",
        "updated_at timestamp NOT NULL",
    ),
    "daily_bars": (
        "market text NOT NULL",
        "code text NOT NULL",
        "instrument_type text NOT NULL",
        "board text NOT NULL DEFAULT 'main'",
        "trade_date date NOT NULL",
        "open double precision NOT NULL",
        "high double precision NOT NULL",
        "low double precision NOT NULL",
        "close double precision NOT NULL",
        "volume double precision NOT NULL",
        "amount double precision NOT NULL",
        "source text NOT NULL",
        "provider text NOT NULL DEFAULT 'tdx'",
        "price_basis text NOT NULL",
        "bar_status text NOT NULL",
        "imported_at timestamp NOT NULL",
    ),
    "indicator_bar_year_revisions": (
        "market text NOT NULL",
        "code text NOT NULL",
        "bar_year integer NOT NULL",
        "generation bigint NOT NULL",
        "PRIMARY KEY (market, code, bar_year)",
    ),
    "market_trading_calendar": (
        "trade_date date PRIMARY KEY",
        "source text NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "market_trading_calendar_coverage": (
        "source text NOT NULL",
        "coverage_start date NOT NULL",
        "coverage_end date NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "benchmark_daily": (
        "symbol text NOT NULL",
        "trade_date date NOT NULL",
        "close double precision NOT NULL",
        "fetched_at timestamp NOT NULL",
    ),
    "corporate_actions": (
        "market text NOT NULL",
        "code text NOT NULL",
        "ex_date date NOT NULL",
        "share_ratio double precision NOT NULL DEFAULT 0",
        "cash_per_share double precision NOT NULL DEFAULT 0",
        "factor_ratio double precision NOT NULL",
        "prev_close double precision",
        "action_type text NOT NULL",
        "source text NOT NULL",
        "provider text NOT NULL DEFAULT 'eastmoney'",
        "imported_at timestamp NOT NULL",
    ),
    "market_cap_daily": (
        "market text NOT NULL",
        "code text NOT NULL",
        "trade_date date NOT NULL",
        "close_price double precision NOT NULL",
        "total_market_cap double precision NOT NULL",
        "float_market_cap double precision NOT NULL",
        "total_shares double precision NOT NULL",
        "float_shares double precision NOT NULL",
        "source text NOT NULL DEFAULT 'eastmoney'",
        "updated_at timestamp NOT NULL",
    ),
}

OPERATION_TABLES: dict[str, tuple[str, ...]] = {
    "data_meta": (
        "key text PRIMARY KEY",
        "value text NOT NULL",
        "updated_at timestamp NOT NULL",
    ),
}

HISTORY_TABLES: dict[str, tuple[str, ...]] = {
    "screen_history": (
        "history_id text PRIMARY KEY",
        "created_at timestamp NOT NULL",
        "total_candidates bigint NOT NULL",
        "total_scanned bigint NOT NULL",
        "total_signals bigint NOT NULL",
        "errors bigint NOT NULL",
        "skipped bigint NOT NULL",
        "result_count bigint NOT NULL",
        "meta_json text NOT NULL",
        "results_json text NOT NULL",
    ),
    "strategy_discovery_history": (
        "history_id text PRIMARY KEY",
        "created_at timestamp NOT NULL",
        "started_at timestamp NOT NULL",
        "finished_at timestamp NOT NULL",
        "request_json text NOT NULL",
        "search_metadata_json text NOT NULL",
        "validation_metadata_json text NOT NULL",
        "algorithm_metadata_json text NOT NULL",
        "data_fingerprint text NOT NULL",
        "results_by_sharpe_json text NOT NULL",
        "results_by_return_json text NOT NULL",
        "total_trials bigint NOT NULL",
        "duration_seconds double precision NOT NULL",
    ),
    "backtest_history": (
        "history_id text PRIMARY KEY",
        "backtest_type text NOT NULL",
        "created_at timestamp NOT NULL",
        "started_at timestamp NOT NULL",
        "finished_at timestamp NOT NULL",
        "duration_seconds double precision NOT NULL",
        "request_json text NOT NULL",
        "result_json text NOT NULL",
        "summary_json text NOT NULL",
    ),
    "condition_research_trials": (
        "history_id text PRIMARY KEY",
        "created_at timestamp NOT NULL",
        "data_fingerprint text NOT NULL",
        "start_date text NOT NULL",
        "end_date text NOT NULL",
        "tested_conditions bigint NOT NULL",
    ),
    "strategy_discovery_replay_history": (
        "replay_id text PRIMARY KEY",
        "experiment_id text NOT NULL",
        "leaderboard text NOT NULL",
        "created_at timestamp NOT NULL",
        "started_at timestamp NOT NULL",
        "finished_at timestamp NOT NULL",
        "data_start text NOT NULL",
        "data_end text NOT NULL",
        "data_fingerprint text NOT NULL",
        "duration_seconds double precision NOT NULL",
        "result_json text NOT NULL",
    ),
    "saved_strategies": (
        "strategy_id text PRIMARY KEY",
        "name text NOT NULL",
        "note text NOT NULL DEFAULT ''",
        "source_history_id text",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
        "request_json text NOT NULL",
        "summary_json text NOT NULL",
        "tracking_status text NOT NULL DEFAULT 'off'",
        "launched_at date",
        "last_tracked_date integer",
        "last_error text NOT NULL DEFAULT ''",
        "tracking_state_json text",
    ),
    "strategy_tracking": (
        "strategy_id text NOT NULL",
        "trade_date integer NOT NULL",
        "equity double precision NOT NULL",
        "cash double precision NOT NULL",
        "positions_count integer NOT NULL",
        "benchmark_value double precision",
        "drawdown double precision",
    ),
    "strategy_tracking_trades": (
        "strategy_id text NOT NULL",
        "seq integer NOT NULL",
        "trade_date integer NOT NULL",
        "phase text NOT NULL",
        "direction text NOT NULL",
        "market text NOT NULL",
        "code text NOT NULL",
        "name text NOT NULL DEFAULT ''",
        "size double precision NOT NULL",
        "price double precision NOT NULL",
        "pnl double precision NOT NULL DEFAULT 0",
        "reason text NOT NULL DEFAULT ''",
        "signal_date integer",
        "commission double precision",
        "stamp_tax double precision",
        "slippage double precision",
        "cost_basis double precision",
    ),
    "strategy_tracking_plan": (
        "strategy_id text PRIMARY KEY",
        "as_of integer NOT NULL",
        "payload_json text NOT NULL",
        "updated_at timestamp NOT NULL",
    ),
    "screen_presets": (
        "preset_id text PRIMARY KEY",
        "name text NOT NULL",
        "note text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
        "payload_json text NOT NULL",
    ),
    "research_presets": (
        "preset_id text PRIMARY KEY",
        "name text NOT NULL",
        "note text NOT NULL DEFAULT ''",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
        "payload_json text NOT NULL",
    ),
    "candidate_library": (
        "candidate_id text PRIMARY KEY",
        "source text NOT NULL",
        "source_history_id text NOT NULL",
        "source_candidate_id text NOT NULL",
        "side text NOT NULL",
        "label text NOT NULL",
        "condition_json text NOT NULL",
        "evidence_json text NOT NULL",
        "status text NOT NULL DEFAULT 'pending'",
        "note text NOT NULL DEFAULT ''",
        "published_strategy_id text",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
    ),
    "stock_groups": (
        "group_id text PRIMARY KEY",
        "name text NOT NULL",
        "note text NOT NULL DEFAULT ''",
        "source text NOT NULL DEFAULT 'manual'",
        "source_history_id text",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
        "items_json text NOT NULL",
    ),
    "stock_group_criteria": (
        "group_id text PRIMARY KEY",
        "criteria_json text NOT NULL",
        "created_at timestamp NOT NULL",
        "updated_at timestamp NOT NULL",
    ),
}

INDICATOR_TABLES: dict[str, tuple[str, ...]] = {
    "indicator_cache": (
        "market text NOT NULL",
        "code text NOT NULL",
        "timeframe text NOT NULL",
        "price_basis text NOT NULL",
        "formula_id text NOT NULL",
        "formula_version text NOT NULL",
        "data_fingerprint text NOT NULL",
        "bar_offset bigint NOT NULL",
        "data_start date",
        "data_end date",
        "data_length bigint NOT NULL",
        "values_blob bytea NOT NULL",
        "signals_blob bytea NOT NULL",
        "computed_at timestamp NOT NULL",
    ),
    "custom_indicator_cache": (
        "market text NOT NULL",
        "code text NOT NULL",
        "timeframe text NOT NULL",
        "price_basis text NOT NULL",
        "formula_hash text NOT NULL",
        "parameter_hash text NOT NULL",
        "engine_version text NOT NULL",
        "parameter_json text NOT NULL",
        "value_names_json text NOT NULL",
        "signal_names_json text NOT NULL",
        "data_fingerprint text NOT NULL",
        "data_start date",
        "data_end date",
        "data_length bigint NOT NULL",
        "minimum_bars bigint NOT NULL",
        "recommended_bars bigint NOT NULL",
        "values_blob bytea NOT NULL",
        "signals_blob bytea NOT NULL",
        "computed_at timestamp NOT NULL",
    ),
}

TABLE_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "instruments": ("PRIMARY KEY (market, code)",),
    "daily_bars": ("UNIQUE (market, code, trade_date, price_basis)",),
    "market_trading_calendar_coverage": (
        "PRIMARY KEY (source, coverage_start, coverage_end)",
        "CHECK (coverage_start <= coverage_end)",
    ),
    "benchmark_daily": ("PRIMARY KEY (symbol, trade_date)",),
    "corporate_actions": ("PRIMARY KEY (market, code, ex_date)",),
    "market_cap_daily": ("PRIMARY KEY (market, code, trade_date)",),
    "strategy_discovery_replay_history": ("UNIQUE (experiment_id, leaderboard)",),
    "saved_strategies": ("UNIQUE (name)",),
    "strategy_tracking": ("PRIMARY KEY (strategy_id, trade_date)",),
    "strategy_tracking_trades": ("PRIMARY KEY (strategy_id, seq)",),
    "screen_presets": ("UNIQUE (name)",),
    "research_presets": ("UNIQUE (name)",),
    "candidate_library": ("UNIQUE (source_history_id, source_candidate_id)",),
    "indicator_cache": (
        "PRIMARY KEY (market, code, timeframe, price_basis, formula_id, "
        "formula_version, data_fingerprint, bar_offset)",
    ),
    "custom_indicator_cache": (
        "PRIMARY KEY (market, code, timeframe, price_basis, formula_hash, "
        "parameter_hash, engine_version, data_fingerprint)",
    ),
    **{table: (f"PRIMARY KEY ({key})",) for table, key in COMPOSITE_PRIMARY_KEYS.items()},
}

ALL_TABLES: dict[str, tuple[str, ...]] = {
    **MARKET_TABLES,
    **HISTORY_TABLES,
    **OPERATION_TABLES,
    **STATE_TABLES,
    **INDICATOR_TABLES,
}

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS strategy_jobs_claim_idx "
    "ON strategy_jobs (created_at, job_id) WHERE status = 'queued'",
    "CREATE INDEX IF NOT EXISTS pool_tracking_current_idx "
    "ON pool_tracking_versions (market, code) WHERE is_current",
    "CREATE INDEX IF NOT EXISTS daily_bars_completed_symbol_date_idx "
    "ON daily_bars (market, code, trade_date DESC) INCLUDE (close) "
    "WHERE price_basis = 'raw' AND bar_status = 'completed'",
    "CREATE INDEX IF NOT EXISTS daily_bars_completed_date_idx "
    "ON daily_bars (trade_date) WHERE bar_status = 'completed'",
    "CREATE INDEX IF NOT EXISTS market_cap_daily_trade_date_idx ON market_cap_daily (trade_date)",
)

_FUNCTION_NAMES = (
    "aquest_json_value",
    "aquest_json_text",
    "aquest_try_date",
    "aquest_try_double",
    "aquest_try_bigint",
    "aquest_try_integer",
    "aquest_try_boolean",
    "aquest_claim_strategy_job",
    "aquest_update_strategy_progress",
    "aquest_record_bar_year_changes",
)

_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
_PACKAGE_DIR = Path(__file__).resolve().parent
_SQL_DIR = _PACKAGE_DIR.parent / "strategy_discovery" / "sql"


def validate_schema_name(schema: str) -> str:
    """校验 schema 名称，避免动态 DDL 中的标识符注入。

    Args:
        schema: 待校验的 schema 名称。

    Returns:
        合法的小写 schema 名称。

    Raises:
        ValueError: 名称包含不安全字符时抛出。
    """

    if not _SCHEMA_NAME.fullmatch(schema):
        raise ValueError(f"无效的 PostgreSQL schema 名称: {schema!r}")
    return schema


def _bar_year_revision_ddl() -> str:
    # Transition tables let an entire COPY or merge advance each affected year once.
    function = """
        CREATE OR REPLACE FUNCTION aquest_record_bar_year_changes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            affected text;
            year_expression text := CASE WHEN TG_TABLE_NAME = 'corporate_actions' THEN '0'
                ELSE 'EXTRACT(YEAR FROM trade_date)::integer' END;
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                UPDATE indicator_bar_year_revisions SET generation = generation + 1;
                RETURN NULL;
            ELSIF TG_OP = 'INSERT' THEN
                affected := 'SELECT * FROM new_rows';
            ELSIF TG_OP = 'DELETE' THEN
                affected := 'SELECT * FROM old_rows';
            ELSE
                affected := 'SELECT * FROM new_rows UNION ALL SELECT * FROM old_rows';
            END IF;
            EXECUTE 'INSERT INTO indicator_bar_year_revisions (market, code, bar_year, generation)
                     SELECT DISTINCT market, code, ' || year_expression || ', 1
                     FROM (' || affected || ') AS bars ORDER BY 1, 2, 3
                     ON CONFLICT (market, code, bar_year) DO UPDATE
                     SET generation = indicator_bar_year_revisions.generation + 1';
            RETURN NULL;
        END;
        $$
    """
    transitions = {
        "INSERT": "REFERENCING NEW TABLE AS new_rows",
        "UPDATE": "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows",
        "DELETE": "REFERENCING OLD TABLE AS old_rows",
        "TRUNCATE": "",
    }
    triggers = [
        f"CREATE OR REPLACE TRIGGER aquest_bar_year_{operation.lower()} "
        f"AFTER {operation} ON {table} {reference} FOR EACH STATEMENT "
        "EXECUTE FUNCTION aquest_record_bar_year_changes()"
        for table in ("daily_bars", "corporate_actions")
        for operation, reference in transitions.items()
    ]
    return ";\n".join([function, *triggers])


@lru_cache(maxsize=1)
def _schema_ddl() -> str:
    """生成完整建表、索引与函数 SQL，全部使用当前 search_path 下的未限定名称。"""

    statements: list[str] = []
    for table, definitions in ALL_TABLES.items():
        constraints = (*definitions, *TABLE_CONSTRAINTS.get(table, ()))
        statements.append(f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(constraints)})")
    statements.extend(_INDEXES)
    statements.append(_bar_year_revision_ddl())
    for name in ("postgres_state_compat.sql", "postgres_queue.sql"):
        statements.append((_SQL_DIR / name).read_text(encoding="utf-8"))
    return ";\n".join(statement.rstrip().rstrip(";") for statement in statements) + ";\n"


def _schema_objects(connection: Any, schema: str) -> tuple[set[str], set[str]]:
    """查询指定 schema 已存在的表与函数名。"""

    table_rows = connection.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = %s",
        [schema],
    ).fetchall()
    function_rows = connection.execute(
        """
        SELECT p.proname
        FROM pg_proc AS p
        JOIN pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = %s
        """,
        [schema],
    ).fetchall()
    return {str(row[0]) for row in table_rows}, {str(row[0]) for row in function_rows}


def ensure_schema(connection: Any, schema: str = "public") -> None:
    """确保指定 schema 以及全部运行期表、索引和函数已创建。

    必须在事务内调用：使用事务级 advisory lock 串行化并发初始化，并用
    ``set_config(..., true)`` 把本事务的 search_path 固定到目标 schema。

    Args:
        connection: psycopg 同步连接。
        schema: 目标 schema 名称，生产固定为 ``public``。
    """

    validate_schema_name(schema)
    connection.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"aquest-schema:{schema}"])
    connection.execute("SELECT set_config('search_path', %s, true)", [schema])
    tables, functions = _schema_objects(connection, schema)
    if set(ALL_TABLES) <= tables and set(_FUNCTION_NAMES) <= functions:
        return
    connection.execute(_schema_ddl())
