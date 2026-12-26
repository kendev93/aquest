"""Command-line entry point for launching the standalone web app."""

from __future__ import annotations

import argparse
import multiprocessing
import sys
from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

import uvicorn

if TYPE_CHECKING:
    from aquest.market_data.store import MarketDataStore

_SERVE_COMMANDS = {"serve"}
_BAOSTOCK_CHILD_MODULES = {
    "adjust": "aquest.market_data.baostock_adjust",
    "catalog": "aquest.adapters.baostock_catalog",
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aquest",
        description="A股策略研究",
    )
    subparsers = parser.add_subparsers(dest="command")

    serve = subparsers.add_parser("serve", help="启动 Web 服务（默认）")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8123)
    serve.add_argument("--reload", action="store_true")

    subparsers.add_parser("worker", help="启动策略 worker")
    init_db = subparsers.add_parser("init-db", help="初始化 PostgreSQL 数据库结构")
    init_db.add_argument("--create-database", action="store_true")

    # 冻结可执行文件内部使用：冻结后 sys.executable 是打包后的 exe，
    # 无法再用 ``python -c`` 启动 baostock 短命子进程，只能重新进入自身。
    baostock_child = subparsers.add_parser("_baostock-child", help=argparse.SUPPRESS)
    baostock_child.add_argument("kind", choices=("adjust", "catalog"))
    baostock_child.add_argument("day", nargs="?")

    export = subparsers.add_parser("export", help="导出用户资产备份（zip）")
    export.add_argument(
        "-o",
        "--output",
        default=".",
        help="备份文件路径，或一个目录（默认当前目录，自动命名）",
    )

    restore = subparsers.add_parser("import", help="导入用户资产备份（合并，跳过已存在）")
    restore.add_argument("archive", help="备份 zip 路径")

    manifest = subparsers.add_parser("manifest", help="查看备份文件里有什么")
    manifest.add_argument("archive", help="备份 zip 路径")

    return parser


def _run_server(host: str, port: int, *, reload: bool) -> None:
    """启动 Web 服务；非 reload 模式响应桌面启动器的 stdin 退出控制。

    Args:
        host: 监听地址，默认仅本机回环。
        port: 监听端口。
        reload: 是否开启 uvicorn 热重载；仅开发时使用。
    """

    if reload:
        uvicorn.run("aquest.web.app:app", host=host, port=port, reload=True)
        return
    from aquest.runtime_control import install_stdin_control
    from aquest.web.app import app

    # 桌面端把后端 stdout 落到 backend.log；uvicorn 默认访问日志会把 worker 每几秒一次的
    # claim/progress 轮询和页面轮询全部记下来（实测 9 天 46 MB、99% 以上都是这类噪声）。
    # 应用自己的告警与业务日志走 root logger，不受影响；本地开发热重载模式仍保留访问日志。
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, access_log=False))

    def request_shutdown() -> None:
        server.should_exit = True

    install_stdin_control(request_shutdown)
    server.run()


def _run_worker() -> None:
    """以独立策略 worker 身份运行，供桌面启动器复用同一个后端可执行文件。"""

    from aquest.strategy_discovery.worker import main as worker_main

    worker_main()


def _run_init_db(*, create_database: bool = False) -> None:
    """创建或校验 PostgreSQL 运行所需表结构。"""

    from scripts.init_postgres_runtime import initialize_postgres_runtime

    if create_database:
        initialize_postgres_runtime(create_database=True)
    else:
        initialize_postgres_runtime()


def _run_baostock_child(kind: str, day: str | None) -> None:
    """在冻结可执行文件内执行 baostock 短命子进程脚本。

    源码运行时 baostock 通过 ``python -c <脚本>`` 启动隔离进程；冻结后
    ``sys.executable`` 指向打包后的可执行文件，必须通过同一个 exe 的隐藏子命令
    重新进入这里，再执行模块内保存的 ``_CHILD_SCRIPT``。

    Args:
        kind: 子进程类型，``adjust`` 表示复权因子，``catalog`` 表示证券目录。
        day: 证券目录查询日期；复权因子的请求通过 stdin 传入，不使用该参数。
    """

    import importlib

    module = importlib.import_module(_BAOSTOCK_CHILD_MODULES[kind])
    script = cast(str, getattr(module, "_CHILD_SCRIPT"))
    if kind == "catalog":
        sys.argv = ["baostock-catalog-child"]
        if day:
            sys.argv.append(day)
    else:
        sys.argv = ["baostock-adjust-child"]
    exec(compile(script, f"<baostock-{kind}-child>", "exec"), {"__name__": "__main__"})


def _open_store() -> MarketDataStore:
    from aquest.market_data.store import MarketDataStore

    return MarketDataStore()


def _run_export(output: str) -> int:
    from aquest.market_data.transfer import export_user_assets

    summary = export_user_assets(_open_store(), output)
    print(f"已导出 {summary.path}（{summary.bytes_written} 字节）")
    for table, count in summary.counts.items():
        print(f"  {table}: {count}")
    return 0


def _run_import(archive: str) -> int:
    from aquest.market_data.transfer import import_user_assets

    summary = import_user_assets(_open_store(), archive)
    print(f"导入完成：新增 {summary.imported_total} 条，跳过 {summary.skipped_total} 条")
    for table, count in summary.imported.items():
        print(f"  {table}: +{count}（跳过 {summary.skipped[table]}）")
    return 0


def _run_manifest(archive: str) -> int:
    from aquest.market_data.transfer import read_manifest

    manifest = read_manifest(archive)
    print(f"格式: {manifest.get('format')} v{manifest.get('format_version')}")
    print(f"导出时间: {manifest.get('exported_at')}")
    print(f"schema: {manifest.get('schema_version')}")
    counts = manifest.get("counts")
    if isinstance(counts, dict):
        for table, count in counts.items():
            print(f"  {table}: {count}")
    return 0


def main(argv: Sequence[str] | None = None) -> None:
    """程序入口：解析子命令并分发到对应实现。"""

    # Windows 冻结态下 ProcessPoolExecutor 会重新拉起同一个 exe，必须先让
    # multiprocessing 处理它自己的内部参数，再解析本应用的命令行。
    multiprocessing.freeze_support()

    arguments = list(argv if argv is not None else sys.argv[1:])

    # 兼容文档中出现过的 ``aquest server`` 写法。
    if arguments and arguments[0] == "server":
        arguments[0] = "serve"

    known_commands = {
        "export",
        "import",
        "manifest",
        "worker",
        "init-db",
        "_baostock-child",
        *_SERVE_COMMANDS,
    }
    # 保持向后兼容：不带子命令时等同于 serve，老的 --host/--port 调用继续可用。
    if arguments and arguments[0] not in known_commands:
        arguments = ["serve", *arguments]
    elif not arguments:
        arguments = ["serve"]

    parser = _build_parser()
    args = parser.parse_args(arguments)

    if args.command == "export":
        raise SystemExit(_run_export(args.output))
    if args.command == "import":
        raise SystemExit(_run_import(args.archive))
    if args.command == "manifest":
        raise SystemExit(_run_manifest(args.archive))
    if args.command == "worker":
        _run_worker()
        return
    if args.command == "init-db":
        if args.create_database:
            _run_init_db(create_database=True)
        else:
            _run_init_db()
        return
    if args.command == "_baostock-child":
        _run_baostock_child(args.kind, args.day)
        return
    _run_server(args.host, args.port, reload=bool(getattr(args, "reload", False)))
