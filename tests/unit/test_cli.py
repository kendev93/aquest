"""命令行子命令分发与冻结态入口的行为约束。"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

from aquest import cli


def test_main_defaults_to_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """不带子命令时保持原行为，默认启动 Web 服务。"""

    calls: list[tuple[str, int, bool]] = []
    monkeypatch.setattr(
        cli,
        "_run_server",
        lambda host, port, *, reload: calls.append((host, port, reload)),
    )

    cli.main([])

    assert calls == [("127.0.0.1", 8123, False)]


def test_legacy_host_and_port_arguments_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧的 ``aquest --port 9000`` 调用方式必须继续可用。"""

    calls: list[tuple[str, int, bool]] = []
    monkeypatch.setattr(
        cli,
        "_run_server",
        lambda host, port, *, reload: calls.append((host, port, reload)),
    )

    cli.main(["--host", "0.0.0.0", "--port", "9000"])

    assert calls == [("0.0.0.0", 9000, False)]


def test_server_alias_maps_to_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """文档里的 ``aquest server`` 写法归一化为 ``serve``。"""

    calls: list[tuple[str, int, bool]] = []
    monkeypatch.setattr(
        cli,
        "_run_server",
        lambda host, port, *, reload: calls.append((host, port, reload)),
    )

    cli.main(["server", "--port", "9100"])

    assert calls == [("127.0.0.1", 9100, False)]


def test_worker_subcommand_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """worker 子命令交给策略 worker 入口，供打包后的后端可执行文件复用。"""

    called: list[str] = []
    monkeypatch.setattr(cli, "_run_worker", lambda: called.append("worker"))

    cli.main(["worker"])

    assert called == ["worker"]


def test_init_db_subcommand_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    """init-db 子命令交给 PostgreSQL 初始化入口。"""

    called: list[str] = []
    monkeypatch.setattr(cli, "_run_init_db", lambda: called.append("init-db"))

    cli.main(["init-db"])

    assert called == ["init-db"]


def test_run_worker_calls_module_main(monkeypatch: pytest.MonkeyPatch) -> None:
    """_run_worker 调用 worker 模块的 main，而不是自己实现一套逻辑。"""

    fake_module = types.ModuleType("aquest.strategy_discovery.worker")
    called: list[str] = []

    def fake_main() -> None:
        called.append("worker")

    setattr(fake_module, "main", fake_main)
    monkeypatch.setitem(sys.modules, "aquest.strategy_discovery.worker", fake_module)

    cli._run_worker()

    assert called == ["worker"]


def test_run_init_db_calls_initialize_function(monkeypatch: pytest.MonkeyPatch) -> None:
    """_run_init_db 复用 scripts/init_postgres_runtime.py 的初始化函数。"""

    fake_module = types.ModuleType("scripts.init_postgres_runtime")
    called: list[str] = []

    def fake_initialize() -> None:
        called.append("init-db")

    setattr(fake_module, "initialize_postgres_runtime", fake_initialize)
    monkeypatch.setitem(sys.modules, "scripts.init_postgres_runtime", fake_module)

    cli._run_init_db()

    assert called == ["init-db"]


def test_freeze_support_is_called_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """冻结态 spawn 子进程依赖入口处先调用 freeze_support。"""

    order: list[str] = []
    monkeypatch.setattr(
        cli.multiprocessing,
        "freeze_support",
        lambda: order.append("freeze"),
    )
    monkeypatch.setattr(cli, "_run_worker", lambda: order.append("worker"))

    cli.main(["worker"])

    assert order == ["freeze", "worker"]


def test_server_without_reload_installs_stdin_control(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 reload 模式启动 uvicorn.Server，并把 stdin 通知映射到 should_exit。"""

    captured: dict[str, object] = {}
    instances: list[object] = []

    class FakeServer:
        def __init__(self, config: object) -> None:
            self.config = config
            self.should_exit = False
            self.ran = False
            instances.append(self)

        def run(self) -> None:
            self.ran = True

    monkeypatch.setattr(
        cli.uvicorn, "Config", lambda app, **kwargs: SimpleNamespace(app=app, **kwargs)
    )
    monkeypatch.setattr(cli.uvicorn, "Server", FakeServer)
    monkeypatch.setitem(sys.modules, "aquest.web.app", SimpleNamespace(app=object()))

    def fake_install(callback: object) -> None:
        captured["callback"] = callback

    monkeypatch.setattr(
        "aquest.runtime_control.install_stdin_control",
        fake_install,
    )

    cli._run_server("127.0.0.1", 8124, reload=False)

    server = instances[0]
    assert isinstance(server, FakeServer)
    assert server.config.access_log is False
    assert server.ran is True
    assert server.should_exit is False
    callback = captured["callback"]
    assert callable(callback)
    callback()
    assert server.should_exit is True


def test_reload_mode_keeps_uvicorn_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """开发用 --reload 分支保持 uvicorn.run 调用方式。"""

    calls: list[tuple[str, str, int, bool]] = []
    monkeypatch.setattr(
        cli.uvicorn,
        "run",
        lambda target, *, host, port, reload: calls.append((target, host, port, reload)),
    )

    cli._run_server("127.0.0.1", 8123, reload=True)

    assert calls == [("aquest.web.app:app", "127.0.0.1", 8123, True)]


def test_baostock_child_uses_module_script_and_arguments(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """冻结态子进程入口执行模块脚本，目录查询时传入日期参数。"""

    fake_module = types.ModuleType("fake_baostock_child")
    setattr(
        fake_module,
        "_CHILD_SCRIPT",
        "import sys\nsys.stdout.write('|'.join(sys.argv))\n",
    )
    monkeypatch.setitem(sys.modules, "fake_baostock_child", fake_module)
    monkeypatch.setitem(
        cli._BAOSTOCK_CHILD_MODULES,
        "catalog",
        "fake_baostock_child",
    )
    monkeypatch.setattr(cli.sys, "argv", ["aquest"])

    cli._run_baostock_child("catalog", "2026-09-18")

    assert capsys.readouterr().out == "baostock-catalog-child|2026-09-18"


def test_baostock_child_adjust_ignores_day(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """复权因子子进程从 stdin 读请求，不应携带命令行日期参数。"""

    fake_module = types.ModuleType("fake_baostock_child")
    setattr(
        fake_module,
        "_CHILD_SCRIPT",
        "import sys\nsys.stdout.write('|'.join(sys.argv))\n",
    )
    monkeypatch.setitem(sys.modules, "fake_baostock_child", fake_module)
    monkeypatch.setitem(
        cli._BAOSTOCK_CHILD_MODULES,
        "adjust",
        "fake_baostock_child",
    )
    monkeypatch.setattr(cli.sys, "argv", ["aquest"])

    cli._run_baostock_child("adjust", "2026-09-18")

    assert capsys.readouterr().out == "baostock-adjust-child"
