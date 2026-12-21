"""桌面启动器 stdin 控制通道的行为约束。"""

from __future__ import annotations

import io
import logging
import sys
import threading

import pytest

from aquest import runtime_control


def test_disabled_without_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """未由启动器托管时不能读取终端 stdin，避免干扰交互式运行。"""

    monkeypatch.delenv(runtime_control.CONTROL_STDIN_ENV, raising=False)
    stream = io.StringIO("shutdown\n")
    monkeypatch.setattr(sys, "stdin", stream)
    called = threading.Event()

    thread = runtime_control.install_stdin_control(called.set)

    assert thread is None
    assert stream.tell() == 0
    assert not called.is_set()


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_enabled_values(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """环境变量接受常见真值写法，大小写和空白不影响判断。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, value)

    assert runtime_control.control_stdin_enabled() is True


def test_control_pipe_is_detached_from_process_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """控制管道必须从进程 stdin 上摘下来，否则派生的子进程会继承并卡死。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")

    class _PipeStdin(io.StringIO):
        def fileno(self) -> int:
            return 0

    monkeypatch.setattr(sys, "stdin", _PipeStdin("shutdown\n"))
    calls: dict[str, object] = {}
    control_lines = io.StringIO("shutdown\n")

    def fake_dup(fd: int) -> int:
        calls["dup_fd"] = fd
        return 7

    def fake_fdopen(fd: int, *_args: object, **_kwargs: object) -> io.StringIO:
        calls["fdopen_fd"] = fd
        return control_lines

    def fake_dup2(source: int, target: int) -> None:
        calls["dup2"] = (source, target)

    monkeypatch.setattr(runtime_control.os, "dup", fake_dup)
    monkeypatch.setattr(runtime_control.os, "fdopen", fake_fdopen)
    monkeypatch.setattr(runtime_control.os, "open", lambda _path, _flags: 8)
    monkeypatch.setattr(runtime_control.os, "dup2", fake_dup2)
    closed: list[int] = []
    monkeypatch.setattr(runtime_control.os, "close", closed.append)
    called = threading.Event()

    thread = runtime_control.install_stdin_control(called.set)

    assert thread is not None
    assert called.wait(2)
    thread.join(2)
    assert calls["dup_fd"] == 0
    assert calls["fdopen_fd"] == 7
    assert calls["dup2"] == (8, 0)
    assert closed == [8]


def test_shutdown_command_invokes_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动器写入 shutdown 行后，服务停止回调必须被触发一次。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO("shutdown\n"))
    called = threading.Event()
    calls: list[str] = []

    def on_shutdown() -> None:
        calls.append("shutdown")
        called.set()

    thread = runtime_control.install_stdin_control(on_shutdown)

    assert thread is not None
    assert called.wait(2)
    thread.join(2)
    assert calls == ["shutdown"]


def test_stdin_eof_invokes_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动器异常退出导致管道关闭时，同样要让 Python 服务自行收敛。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    called = threading.Event()

    thread = runtime_control.install_stdin_control(called.set)

    assert thread is not None
    assert called.wait(2)
    thread.join(2)
    assert called.is_set()


def test_other_lines_are_ignored_until_eof(monkeypatch: pytest.MonkeyPatch) -> None:
    """无关输入不能误触发退出；只有命令或 EOF 才停止服务。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO("ping\nstatus\n"))
    called = threading.Event()
    calls: list[str] = []

    def on_shutdown() -> None:
        calls.append("eof")
        called.set()

    thread = runtime_control.install_stdin_control(on_shutdown)

    assert thread is not None
    assert called.wait(2)
    thread.join(2)
    assert calls == ["eof"]


def test_read_failure_is_treated_as_parent_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """stdin 读取异常按父进程退出处理，不能留下孤儿服务进程。"""

    class BrokenStdin:
        def __iter__(self) -> BrokenStdin:
            raise OSError("管道已破坏")

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")
    monkeypatch.setattr(sys, "stdin", BrokenStdin())
    called = threading.Event()

    thread = runtime_control.install_stdin_control(called.set)

    assert thread is not None
    assert called.wait(2)
    thread.join(2)
    assert called.is_set()


def test_callback_exception_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """停止回调自身抛异常时只记录日志，控制线程不能静默崩溃。"""

    monkeypatch.setenv(runtime_control.CONTROL_STDIN_ENV, "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO("shutdown\n"))

    def fail() -> None:
        raise RuntimeError("停止失败")

    with caplog.at_level(logging.ERROR, logger=runtime_control.logger.name):
        thread = runtime_control.install_stdin_control(fail)
        assert thread is not None
        thread.join(2)

    assert "执行桌面启动器退出回调失败" in caplog.text
