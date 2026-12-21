"""baostock 全市场证券目录（可选依赖，子进程隔离）。

为什么只用它做目录、而且必须关进子进程：

- 东方财富的 ``clist`` 目录接口已被针对性封禁（实测见
  ``docs/archive/datasource-survey-2026-09-20.md`` 第二节），标的发现这一步断供；
  baostock 的 ``query_all_stock`` 恰好补上这个缺口，且 ``query_all_stock(day=)``
  返回的是**时点成分**，含已退市标的，没有幸存者偏差。
- baostock 的 ``SocketUtil`` 是**单例**，socket 挂在全局 ``context.default_socket``，
  ``send_msg()`` 无锁地 send 后循环 recv 直到读到结束符。多线程请求/响应会在
  同一条 TCP 连接上交错，轻则数据错位，重则永远等不到结束符。
- 它的 ``connect()`` 创建的 socket **没有设置任何超时**，服务端一个会话卡住就会
  永久阻塞在 recv 上；``send_msg()`` 还会把网络异常吞成 None，翻页时 ``next()``
  只是返回 False，超时会被误判成「目录已经取完」，悄悄漏掉后面的标的。

所以这里把每次查询都放进一个**独立的短命子进程**：并发风险归零，硬超时由
``subprocess`` 的 timeout 保证（到期直接 kill 子进程），主进程不会残留卡死的
单例 socket。子进程里再显式设置单次接收超时、把「没拿到响应」提升成异常，并在
新会话上重试几次，避免上游偶发卡死直接拖垮整次同步。目录一天刷一次，进程启动
开销完全无所谓。

日线**不**走 baostock：它的 ETF 历史只回溯到 2026-01-05（无论复权参数怎么设），
会静默产生「看着完整、实则只有几个月」的脏数据。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import date

import pandas as pd

__all__ = [
    "BaostockCatalogError",
    "BaostockUnavailable",
    "baostock_available",
    "fetch_all_securities",
]

# 实测：一次全市场目录查询正常 25~70 秒（7401 行）。它比单根 K 线慢两个数量级，
# 超时必须按它自己的量级给，否则「偶发降级」其实就是「每次都超时」。上游服务端
# 偶尔会整个会话长时间不返回任何字节：子进程会按单次接收超时主动放弃并重试，
# 这里给足几次重试的预算。
_DEFAULT_TIMEOUT_SECONDS = 210.0
#: 子进程内单次 receive 的等待上限（秒）。正常响应会持续分批到达，只有会话卡死
#: 才会连续这么久一个字节都没有；重试时换一条新连接。
_CHILD_RECV_TIMEOUT_SECONDS = 25.0
#: 子进程内最多尝试几次（每次都是新的登录会话）。全部失败才向父进程报错。
_CHILD_MAX_ATTEMPTS = 4
# baostock 的登录/查询/登出必须串行，见模块文档。目录刷新本身在父进程里只跑一次，
# 这把锁是防御用的：任何将来把它挪进并发路径的改动都不该悄悄破坏这个前提。
_SERIAL_LOCK = threading.Lock()

# 子进程里单独跑完「登录 → 取最近交易日 → 查询 → 登出」。字段用制表符分隔，避免
# 证券简称里的半角逗号把行切坏。退出码区分失败阶段，方便主进程给出可读的报错。
#
# baostock 的 socket 没有超时，服务端一个会话卡住就会永久阻塞在 recv 上；而且它
# 的 send_msg 会把网络异常吞成 None，翻页时 next() 只是返回 False，超时会被当成
# 「目录已经取完」，悄悄少掉后面的几千只标的。所以这里主动给 socket 设接收超时，
# 并把「没有返回数据」提升成异常；单次尝试失败就关掉旧连接、重新登录再试。
_CHILD_SCRIPT = """
import datetime as dt
import socket
import sys

import baostock as bs
import baostock.common.context as bs_context
import baostock.util.socketutil as socketutil

_RECV_TIMEOUT_SECONDS = __RECV_TIMEOUT__
_MAX_ATTEMPTS = __MAX_ATTEMPTS__

_raw_send = socketutil.send_msg


class AttemptFailed(Exception):
    pass


def guarded_send(message):
    \"\"\"没拿到响应就抛异常，别让翻页把失败当成「已经取完」。\"\"\"
    response = _raw_send(message)
    if response is None or not response.strip():
        raise AttemptFailed("baostock 未返回数据或连接中断")
    return response


socketutil.send_msg = guarded_send


def connect():
    login = bs.login()
    if login.error_code != "0":
        raise AttemptFailed("登录失败: %s" % (login.error_msg or login.error_code))
    socket_handle = getattr(bs_context, "default_socket", None)
    if socket_handle is not None:
        socket_handle.settimeout(_RECV_TIMEOUT_SECONDS)


def disconnect():
    socket_handle = getattr(bs_context, "default_socket", None)
    if socket_handle is not None:
        try:
            socket_handle.close()
        except Exception:
            pass
        bs_context.default_socket = None


def recent_trade_days(limit=5):
    \"\"\"最近几个已发生的交易日，倒序。

    query_all_stock(day=None) 取的是「当天」，周末和节假日会返回 0 行——实测
    2026-09-20（周日）跑就是空。所以先用交易日历定位一个有数据的日子。
    \"\"\"
    today = dt.date.today()
    result = bs.query_trade_dates(
        start_date=(today - dt.timedelta(days=30)).isoformat(),
        end_date=today.isoformat(),
    )
    if result.error_code != "0":
        raise AttemptFailed("交易日历查询失败: %s" % result.error_msg)
    days = []
    while result.next():
        row = result.get_row_data()
        if len(row) >= 2 and row[1] == "1":
            days.append(row[0])
    today_text = today.isoformat()
    return [day for day in days if day <= today_text][-limit:][::-1]


def fetch(day):
    result = bs.query_all_stock(day=day)
    if result.error_code != "0":
        raise AttemptFailed(
            "query_all_stock error_code=%s %s" % (result.error_code, result.error_msg)
        )
    rows = []
    while result.next():
        rows.append("\\t".join(result.get_row_data()))
    return rows


socket.setdefaulttimeout(_RECV_TIMEOUT_SECONDS)
requested = sys.argv[1] if len(sys.argv) > 1 else ""
last_error = ""
for attempt in range(1, _MAX_ATTEMPTS + 1):
    try:
        sys.stderr.write("stage: login\\n")
        sys.stderr.flush()
        connect()
        sys.stderr.write("stage: calendar\\n")
        sys.stderr.flush()
        days = [requested] if requested else recent_trade_days()
        if not days:
            raise AttemptFailed("交易日历没有返回最近交易日")
        sys.stderr.write("stage: catalog\\n")
        sys.stderr.flush()
        for day in days:
            rows = fetch(day)
            if rows:
                sys.stderr.write("stage: logout\\n")
                sys.stderr.flush()
                try:
                    bs.logout()
                except Exception:
                    pass
                sys.stdout.write("\\n".join(rows) + "\\n")
                sys.stdout.flush()
                sys.exit(0)
        raise AttemptFailed("目录为空")
    except Exception as exc:
        last_error = str(exc)
        sys.stderr.write(
            "catalog attempt %d/%d failed: %s\\n" % (attempt, _MAX_ATTEMPTS, exc)
        )
        sys.stderr.flush()
        disconnect()
        if attempt == _MAX_ATTEMPTS:
            break
if last_error == "目录为空":
    sys.stderr.write("empty catalog\\n")
    sys.exit(4)
sys.stderr.write("query failed: %s\\n" % last_error)
sys.exit(3)
""".replace("__RECV_TIMEOUT__", repr(_CHILD_RECV_TIMEOUT_SECONDS)).replace(
    "__MAX_ATTEMPTS__", str(_CHILD_MAX_ATTEMPTS)
)

# 子进程返回的列顺序由 baostock 决定：code / tradeStatus / code_name。
_CODE_COLUMN = 0
_STATUS_COLUMN = 1
_NAME_COLUMN = 2
_MARKET_PREFIXES = {"sh": "SH", "sz": "SZ"}


class BaostockCatalogError(RuntimeError):
    """Base class for baostock catalog failures.

    刻意不继承 ``OnlineDataError``：那个类住在 ``online_market_sync`` 里，而那个
    模块要反过来导入本模块，继承会把两个模块锁成循环导入。
    """


class BaostockUnavailable(BaostockCatalogError):
    """Raised when the optional baostock backend cannot serve a catalog."""


#: ``(trade_date, timeout) -> raw tab-separated stdout``。抽出来是为了让单测不需要
#: 真的安装 baostock 或真的联网。
CatalogRunner = Callable[[str, float], str]

_TIMEOUT_STAGES = {
    "login": "登录",
    "calendar": "查询交易日",
    "catalog": "查询证券目录",
    "logout": "登出",
}


def _decode_stderr(output: str | bytes | None) -> str:
    """超时异常里带出的 stderr 在文本模式下是 str、其余场景可能是 bytes。"""

    if output is None:
        return ""
    if isinstance(output, (bytes, bytearray)):
        return bytes(output).decode("utf-8", errors="replace")
    return str(output)


def _timeout_stage(output: str | bytes | None) -> str:
    """从子进程 stderr 里找出超时前最后报告的执行阶段。"""

    for line in reversed(_decode_stderr(output).splitlines()):
        stripped = line.strip()
        if not stripped.startswith("stage: "):
            continue
        key = stripped[len("stage: ") :].strip()
        return _TIMEOUT_STAGES.get(key, "启动子进程或导入依赖")
    return "启动子进程或导入依赖"


def _failure_detail(output: str | bytes | None, returncode: int) -> str:
    """子进程失败时只保留最后一条原因，别让 stage 进度行淹掉报错。"""

    lines = [
        line.strip()
        for line in _decode_stderr(output).splitlines()
        if line.strip() and not line.strip().startswith("stage: ")
    ]
    return lines[-1] if lines else f"退出码 {returncode}"


def baostock_available() -> bool:
    """Whether the optional baostock dependency is installed in this environment."""

    return importlib.util.find_spec("baostock") is not None


def fetch_all_securities(
    *,
    trade_date: date | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    runner: CatalogRunner | None = None,
) -> pd.DataFrame:
    """Return the whole SH/SZ security catalog as ``代码``/``名称``/``市场`` rows.

    返回的帧与东方财富目录同构（多一列 ``市场``），可以直接喂给
    ``_selection_from_online_list``。北京证券交易所的标的会被丢掉——行情库与
    回测契约目前都是 SH/SZ 两市。
    """

    if timeout <= 0:
        raise ValueError("baostock 目录查询超时时间必须大于 0")
    call = runner or _run_child
    day = trade_date.isoformat() if trade_date is not None else ""
    with _SERIAL_LOCK:
        raw = call(day, timeout)
    return _parse_catalog(raw)


def _run_child(day: str, timeout: float) -> str:
    if not baostock_available():
        raise BaostockUnavailable("未安装可选依赖 baostock，无法使用该证券目录源")
    # 冻结成可执行文件后 sys.executable 是打包后的 exe，不能再执行 ``-c`` 源码；
    # 改走同一个 exe 的隐藏子命令，由它在进程内执行 _CHILD_SCRIPT。
    if getattr(sys, "frozen", False):
        command = [sys.executable, "_baostock-child", "catalog", day]
    else:
        command = [sys.executable, "-c", _CHILD_SCRIPT, day]
    try:
        completed = subprocess.run(
            command,
            # 桌面后端的 stdin 是启动器控制管道且被监听线程占用：子进程继承这条管道
            # 会在冻结解释器启动阶段卡死，连 stage 进度都打印不出来。必须给 DEVNULL。
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # 子进程已经被 kill，这里只负责把「卡死」翻译成可重试的错误。
        stage = _timeout_stage(exc.stderr)
        raise BaostockUnavailable(f"baostock {stage}超过 {timeout:g} 秒无响应") from exc
    except OSError as exc:  # pragma: no cover - 解释器缺失属于环境故障
        raise BaostockUnavailable(f"baostock 目录查询子进程无法启动: {exc}") from exc
    if completed.returncode != 0:
        detail = _failure_detail(completed.stderr, completed.returncode)
        raise BaostockUnavailable(f"baostock 目录查询失败: {detail}")
    return completed.stdout


def _parse_catalog(raw: str) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split("\t")
        # 行尾的制表符会被 strip 掉，所以空简称的行只剩两列。这类标的本身是
        # 有效的，不能因为没名字就把整只股票丢掉。
        if len(fields) <= _STATUS_COLUMN:
            continue
        symbol = fields[_CODE_COLUMN].strip()
        market = _market_for_symbol(symbol)
        if market is None:
            # 北交所（bj.*）以及任何未来新增的市场前缀都在这里被挡掉。
            continue
        code = symbol.partition(".")[2].strip()
        if not code.isdigit() or len(code) != 6:
            continue
        raw_name = fields[_NAME_COLUMN].strip() if len(fields) > _NAME_COLUMN else ""
        name = raw_name or None
        # 交易所前缀必须带出去：sh.000001（上证指数）和 sz.000001（平安银行）的
        # 数字部分完全相同，丢掉前缀后只能靠代码猜市场，猜错就会把指数挂到个股
        # 上、并且因为按 (市场, 代码) 去重而把另一只静默丢掉。
        rows.append({"代码": code, "名称": name, "市场": market})
    if not rows:
        raise BaostockUnavailable("baostock 证券目录为空")
    return pd.DataFrame(rows, columns=["代码", "名称", "市场"])


def _market_for_symbol(symbol: str) -> str | None:
    prefix = symbol.partition(".")[0].strip().lower()
    return _MARKET_PREFIXES.get(prefix)
