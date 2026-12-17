#!/usr/bin/env python3
"""删除行情库里的非股票标的（基金/ETF/债券/指数）与 B 股，及其 K 线和指标缓存。

本系统只研究 A 股（主板、科创板、创业板）：ETF/基金、指数、债券在界面与接口
层面已经不再出现，B 股流动性枯竭、回测结论不可信，也已从候选池移除；但历史库
里可能还留着以前同步/导入进来的行。这个脚本负责把它们清掉。

判定条件是「instrument_type 不是 stock **或** 板块不在 main/star/chinext」——
B 股的 instrument_type 同样是 stock，只看类型会漏掉。

安全约定（重要）：
  * 默认只体检，不改任何数据。必须显式加 `--apply` 才会删除。
  * 数据在 PostgreSQL 中；执行前请先停掉后端，避免写入与清理并发。

用法：
    python scripts/prune_non_stock_data.py
    python scripts/prune_non_stock_data.py --apply
    python scripts/prune_non_stock_data.py --apply --yes      # 非交互环境
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping

from aquest.market_data.postgres_state import PostgresStateSession
from aquest.market_data.store import MarketDataStore
from aquest.market_data.store_base import MarketDataStoreError

KEPT_TYPE = "stock"
# B 股的 instrument_type 也是 stock，只能靠板块把它剔掉。
KEPT_BOARDS = ("main", "star", "chinext")
# 缓存表没有 instrument_type / board 列，只能按标的反查。
CACHE_TABLES = ("indicator_cache", "custom_indicator_cache")
BAR_TABLE = "daily_bars"
INSTRUMENT_TABLE = "instruments"

# instruments / daily_bars 两张表都带的判定条件：非股票类型，或不在保留板块里。
_KEEP_SQL = "instrument_type = ? AND (board IS NULL OR board IN (?, ?, ?))"
_KEEP_PARAMS = (KEPT_TYPE, *KEPT_BOARDS)
_DROP_SQL = f"NOT ({_KEEP_SQL})"


def type_counts(connection: PostgresStateSession, table: str, column: str) -> list[tuple[str, int]]:
    """按列统计行数，供体检报告展示。"""

    rows = connection.execute(
        f"SELECT {column}, COUNT(*) FROM {table} GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()
    return [(str(row[0]), int(row[1])) for row in rows]


def _scan(connection: PostgresStateSession) -> dict[str, object]:
    """统计将要被删除的行数。"""

    report: dict[str, object] = {}
    report["instruments_by_type"] = type_counts(connection, INSTRUMENT_TABLE, "instrument_type")
    report["instruments_by_board"] = type_counts(connection, INSTRUMENT_TABLE, "board")
    report["instruments_to_delete"] = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {INSTRUMENT_TABLE} WHERE {_DROP_SQL}",
            list(_KEEP_PARAMS),
        ).fetchone()[0]
    )
    report["instruments_total"] = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {INSTRUMENT_TABLE}"
        ).fetchone()[0]
    )
    report["bars_by_type"] = type_counts(connection, BAR_TABLE, "instrument_type")
    report["bars_to_delete"] = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {BAR_TABLE} WHERE {_DROP_SQL}",
            list(_KEEP_PARAMS),
        ).fetchone()[0]
    )
    report["bars_total"] = int(
        connection.execute(
            f"SELECT COUNT(*) FROM {BAR_TABLE}"
        ).fetchone()[0]
    )
    cache_rows: dict[str, int] = {}
    for table in CACHE_TABLES:
        cache_rows[table] = int(
            connection.execute(
                f"""
                SELECT COUNT(*) FROM {table}
                WHERE (market, code) IN (
                    SELECT market, code FROM {INSTRUMENT_TABLE} WHERE {_DROP_SQL}
                )
                """,
                list(_KEEP_PARAMS),
            ).fetchone()[0]
        )
    report["cache_rows_to_delete"] = cache_rows
    return report


def print_report(report: Mapping[str, object]) -> None:
    """打印体检结果。"""

    counts = report.get("instruments_by_type") or []
    if counts:
        print("标的 instrument_type 分布：")
        for type_name, count in counts:
            mark = "保留" if type_name == KEPT_TYPE else "删除"
            print(f"  {type_name:<8} {count:>8}  → {mark}")
    boards = report.get("instruments_by_board") or []
    if boards:
        print()
        print("标的 board 分布（B 股靠这一列识别）：")
        for board_name, count in boards:
            mark = "保留" if board_name in KEPT_BOARDS else "删除"
            print(f"  {board_name:<8} {count:>8}  → {mark}")
    bars = report.get("bars_by_type") or []
    if bars:
        print()
        print("日线 instrument_type 分布：")
        for type_name, count in bars:
            mark = "保留" if type_name == KEPT_TYPE else "删除"
            print(f"  {type_name:<8} {count:>12} 行  → {mark}")
    print()
    print(
        "将删除：标的 {instruments} 只、日线 {bars} 行".format(
            instruments=report.get("instruments_to_delete", 0),
            bars=report.get("bars_to_delete", 0),
        )
    )
    cache_rows = report.get("cache_rows_to_delete") or {}
    if cache_rows:
        detail = "、".join(f"{table} {count} 行" for table, count in cache_rows.items())
        print(f"        指标缓存 {detail}（缓存是可重建的派生数据）")


def prune(connection: PostgresStateSession) -> dict[str, int]:
    """在一个事务内删除非股票标的、日线与缓存行。"""

    dropped_codes = (
        f"(market, code) IN (SELECT market, code FROM {INSTRUMENT_TABLE} WHERE {_DROP_SQL})"
    )
    deleted: dict[str, int] = {}
    for table in CACHE_TABLES:
        clause = f"WHERE {dropped_codes}"
        count = connection.execute(
            f"SELECT COUNT(*) FROM {table} {clause}", list(_KEEP_PARAMS)
        ).fetchone()[0]
        deleted[table] = int(count)
        connection.execute(
            f"DELETE FROM {table} {clause}", list(_KEEP_PARAMS)
        )
    clause = f"WHERE {_DROP_SQL} OR {dropped_codes}"
    count = connection.execute(
        f"SELECT COUNT(*) FROM {BAR_TABLE} {clause}", [*_KEEP_PARAMS, *_KEEP_PARAMS]
    ).fetchone()[0]
    deleted[BAR_TABLE] = int(count)
    connection.execute(
        f"DELETE FROM {BAR_TABLE} {clause}", [*_KEEP_PARAMS, *_KEEP_PARAMS]
    )
    count = connection.execute(
        f"SELECT COUNT(*) FROM {INSTRUMENT_TABLE} WHERE {_DROP_SQL}", list(_KEEP_PARAMS)
    ).fetchone()[0]
    deleted[INSTRUMENT_TABLE] = int(count)
    connection.execute(
        f"DELETE FROM {INSTRUMENT_TABLE} WHERE {_DROP_SQL}", list(_KEEP_PARAMS)
    )
    return deleted


def main(argv: list[str] | None = None) -> int:
    """脚本入口：体检或执行清理。"""

    parser = argparse.ArgumentParser(description="删除行情库里的非股票标的与数据")
    parser.add_argument(
        "--database",
        help="逻辑数据库标识路径（默认取 AQUEST_DATA_DIR 或程序默认位置）",
    )
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只体检）")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认")
    args = parser.parse_args(argv)

    try:
        store = MarketDataStore(args.database, read_only=not args.apply)
    except MarketDataStoreError as exc:
        print(f"无法连接数据库: {exc}", file=sys.stderr)
        return 1
    try:
        with store.read_session() as connection:
            report = _scan(connection)
        print_report(report)

        to_delete = int(report.get("instruments_to_delete", 0)) + int(
            report.get("bars_to_delete", 0)
        )
        if not args.apply:
            print()
            print("这是体检模式，没有改动任何数据。确认无误后加 --apply 执行删除。")
            return 0
        if to_delete == 0:
            print()
            print("没有需要删除的非股票数据。")
            return 0

        print()
        if not args.yes:
            answer = input("确认删除上面这些行？输入 yes 继续：").strip().lower()
            if answer != "yes":
                print("已取消，没有改动任何数据。")
                return 0

        with store.write_transaction() as connection:
            deleted = prune(connection)
        print("已删除：" + "、".join(f"{table} {count} 行" for table, count in deleted.items()))
        return 0
    finally:
        store.close_postgres_state()


if __name__ == "__main__":
    raise SystemExit(main())
