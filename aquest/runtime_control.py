"""桌面启动器与 Python 子进程之间的本地控制通道。

桌面端由 Go 启动器托管 backend 与 strategy-worker：启动器通过子进程 stdin
发送单行命令（目前只有 ``shutdown``），stdin 关闭（EOF）表示启动器已经退出。
Python 侧监听这个通道后，即使启动器被强制结束，服务也会自行收敛，不会留下
占用端口和数据库锁的孤儿进程。

只在环境变量 ``AQEST_CONTROL_STDIN=1`` 时启用，避免在终端里直接运行
``aquest serve`` 时把标准输入读走。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import TextIO

#: 启动器注入的环境变量开关。
CONTROL_STDIN_ENV = "AQEST_CONTROL_STDIN"
#: 启动器要求服务优雅退出的命令。
SHUTDOWN_COMMAND = "shutdown"

logger = logging.getLogger(__name__)


def control_stdin_enabled() -> bool:
    """判断当前进程是否由桌面启动器托管并启用了 stdin 控制通道。

    Returns:
        环境变量 ``AQEST_CONTROL_STDIN`` 为真值（1/true/yes/on）时返回 True。
    """

    raw = os.getenv(CONTROL_STDIN_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _detach_control_stream() -> TextIO | None:
    """把启动器控制管道从进程 stdin 上摘下来，避免子进程继承它。

    桌面后端的 stdin 是启动器管道，且监听线程会一直阻塞在读它。子进程
    （baostock 目录查询、multiprocessing spawn 的 manager/worker 等）继承这条
    管道时，会在冻结解释器的启动阶段卡死，连一行日志都打不出来。这里把管道
    dup 到私有 fd 交给监听线程，再把进程的 fd 0 重新指向空输入，之后派生的
    子进程拿到的都是普通空 stdin。

    Returns:
        读取控制管道的流；标准输入不是真实文件描述符（例如测试里的 StringIO）
        时返回 None，沿用原 ``sys.stdin``。
    """

    stream = sys.stdin
    if stream is None:
        return None
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        duplicated = os.dup(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    try:
        control_stream = os.fdopen(duplicated, "r", encoding=encoding, errors="replace")
    except (OSError, ValueError):
        os.close(duplicated)
        return None
    try:
        devnull_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull_fd, 0)
        finally:
            os.close(devnull_fd)
    except OSError:
        control_stream.close()
        return None
    return control_stream


def install_stdin_control(on_shutdown: Callable[[], None]) -> threading.Thread | None:
    """在后台线程监听启动器的退出命令。

    Args:
        on_shutdown: 收到 ``shutdown`` 命令或 stdin 关闭时调用的回调。回调在
            守护线程里执行，必须只做线程安全的标志位设置或发送信号，不能阻塞。

    Returns:
        启用控制通道时返回监听线程，未启用时返回 None。
    """

    if not control_stdin_enabled():
        return None

    control_stream = _detach_control_stream()
    stream: TextIO | None = control_stream if control_stream is not None else sys.stdin
    notified = threading.Event()

    def notify(reason: str) -> None:
        if notified.is_set():
            return
        notified.set()
        logger.info("收到桌面启动器退出通知（%s），开始停止服务", reason)
        try:
            on_shutdown()
        except Exception:  # noqa: BLE001 - 回调异常不能让控制线程静默崩溃
            logger.exception("执行桌面启动器退出回调失败")

    def watch() -> None:
        if stream is None:
            notify("标准输入不可用")
            return
        try:
            for line in stream:
                if line.strip().lower() == SHUTDOWN_COMMAND:
                    notify("shutdown 命令")
                    return
        except (OSError, ValueError):
            # 管道被关闭或底层流不可读都按启动器退出处理，确保服务不会成为孤儿进程。
            notify("stdin 读取失败")
            return
        notify("stdin 已关闭")

    thread = threading.Thread(target=watch, name="aquest-stdin-control", daemon=True)
    thread.start()
    return thread
