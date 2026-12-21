from __future__ import annotations

import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from aquest.adapters import baostock_catalog as catalog_module
from aquest.adapters.baostock_catalog import (
    BaostockUnavailable,
    fetch_all_securities,
)

# baostock 的行是 code / tradeStatus / code_name，制表符分隔。
_SAMPLE = "\n".join(
    [
        "sh.600000\t1\t浦发银行",
        "sz.000001\t1\t平安银行",
        "sz.300750\t1\t宁德时代",
        "sh.688001\t1\t科创样本",
        # 北交所：行情库与回测契约只有两市，必须被挡掉。
        "bj.830001\t1\t北交样本",
        # 深市 B 股留在列表里，由下游的板块过滤处理（与东财目录行为一致）。
        "sz.200001\t1\t深市 B 股",
        "",
        "sh.600001",  # 缺列，直接跳过
        "sh.6000001\t1\t超长代码",  # 非 6 位，跳过
    ]
)


def test_parse_keeps_only_six_digit_sh_sz_codes() -> None:
    frame = fetch_all_securities(runner=lambda _day, _timeout: _SAMPLE)

    assert list(frame.columns) == ["代码", "名称", "市场"]
    assert frame["代码"].tolist() == ["600000", "000001", "300750", "688001", "200001"]
    assert frame["名称"].tolist() == ["浦发银行", "平安银行", "宁德时代", "科创样本", "深市 B 股"]
    assert frame["市场"].tolist() == ["SH", "SZ", "SZ", "SH", "SZ"]


def test_parse_keeps_the_exchange_so_equal_codes_stay_distinct() -> None:
    """sh.000001（上证指数）和 sz.000001（平安银行）代码数字完全相同。

    丢掉交易所前缀后二者无法区分：下游按代码猜市场会把指数判成深市，再按
    ``(市场, 代码)`` 去重时两只里的一只会被静默丢掉。
    """

    frame = fetch_all_securities(
        runner=lambda _day, _timeout: "sh.000001\t1\t上证综合指数\nsz.000001\t1\t平安银行\n"
    )

    assert frame["代码"].tolist() == ["000001", "000001"]
    assert frame["市场"].tolist() == ["SH", "SZ"]


def test_parse_turns_a_blank_name_into_none() -> None:
    frame = fetch_all_securities(runner=lambda _day, _timeout: "sh.600000\t1\t")

    assert frame["名称"].tolist() == [None]


def test_an_empty_catalog_is_an_error_not_a_silent_success() -> None:
    """空目录如果被当成成功，同步会「干干净净地同步零只股票」。"""

    with pytest.raises(BaostockUnavailable, match="目录为空"):
        fetch_all_securities(runner=lambda _day, _timeout: "   \n\n")


def test_the_trade_date_is_passed_through_to_the_backend() -> None:
    seen: list[str] = []

    def runner(day: str, _timeout: float) -> str:
        seen.append(day)
        return _SAMPLE

    from datetime import date

    fetch_all_securities(trade_date=date(2026, 9, 18), runner=runner)
    assert seen == ["2026-09-18"]


def test_a_non_positive_timeout_is_rejected() -> None:
    with pytest.raises(ValueError, match="大于 0"):
        fetch_all_securities(timeout=0, runner=lambda _day, _timeout: _SAMPLE)


def test_frozen_runtime_reenters_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    """冻结后不能用 ``python -c``，目录查询同样走同一个 exe 的隐藏子命令。"""

    seen: dict[str, list[str]] = {}

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["command"] = command
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=_SAMPLE,
            stderr="",
        )

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(catalog_module.subprocess, "run", fake_run)

    frame = fetch_all_securities(trade_date=date(2026, 9, 18))

    assert seen["command"] == [sys.executable, "_baostock-child", "catalog", "2026-09-18"]
    assert len(frame) == 5


def test_catalog_child_never_inherits_parent_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """桌面后端的 stdin 是启动器控制管道且被监听线程占用。

    子进程继承这条管道时会在启动阶段卡死、一行 stage 都写不出来；必须改用
    DEVNULL，让子进程拿到独立的空输入。
    """

    seen: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=_SAMPLE, stderr="")

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", fake_run)

    fetch_all_securities(trade_date=date(2026, 9, 18))

    assert seen["stdin"] is subprocess.DEVNULL


def test_a_hung_query_becomes_a_retryable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """baostock 的 socket 没有超时，服务端不响应就是永久挂起。

    子进程被 kill 之后必须翻译成可重试的错误，而不是让调用方一起卡死。
    """

    def raise_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="python", timeout=90)

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", raise_timeout)

    with pytest.raises(BaostockUnavailable, match="无响应"):
        fetch_all_securities()


def test_a_failed_child_process_reports_its_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    completed = subprocess.CompletedProcess(
        args=["python"],
        returncode=3,
        stdout="",
        stderr="query failed: 没有权限",
    )
    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", lambda *_a, **_k: completed)

    with pytest.raises(BaostockUnavailable, match="没有权限"):
        fetch_all_securities()


def test_a_timeout_reports_the_real_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    """文本模式下 TimeoutExpired.stderr 是 str，阶段识别不能只按 bytes 去比。"""

    def raise_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd="python",
            timeout=90,
            stderr="stage: login\nstage: calendar\nstage: catalog\n",
        )

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", raise_timeout)

    with pytest.raises(BaostockUnavailable, match="查询证券目录超过 90 秒无响应"):
        fetch_all_securities(timeout=90)


def test_a_timeout_stage_is_also_read_from_bytes_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd="python",
            timeout=90,
            stderr=b"stage: login\nstage: calendar\n",
        )

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", raise_timeout)

    with pytest.raises(BaostockUnavailable, match="查询交易日超过 90 秒无响应"):
        fetch_all_securities(timeout=90)


def test_failed_child_detail_skips_stage_progress_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    completed = subprocess.CompletedProcess(
        args=["python"],
        returncode=3,
        stdout="",
        stderr=(
            "stage: login\n"
            "stage: calendar\n"
            "stage: catalog\n"
            "catalog attempt 1/4 failed: baostock 未返回数据或连接中断\n"
            "query failed: baostock 未返回数据或连接中断\n"
        ),
    )
    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)
    monkeypatch.setattr(catalog_module.subprocess, "run", lambda *_a, **_k: completed)

    with pytest.raises(BaostockUnavailable) as captured:
        fetch_all_securities()

    assert str(captured.value) == (
        "baostock 目录查询失败: query failed: baostock 未返回数据或连接中断"
    )


def test_child_script_is_valid_and_bounds_stalled_sessions() -> None:
    """子进程脚本必须能编译，且带接收超时与多轮新会话重试。"""

    compile(catalog_module._CHILD_SCRIPT, "<baostock-catalog-child>", "exec")
    assert catalog_module._CHILD_RECV_TIMEOUT_SECONDS > 0
    assert catalog_module._CHILD_MAX_ATTEMPTS > 1
    assert "settimeout" in catalog_module._CHILD_SCRIPT
    assert repr(catalog_module._CHILD_RECV_TIMEOUT_SECONDS) in catalog_module._CHILD_SCRIPT


def _write_fake_baostock(tmp_path: Path) -> Path:
    """写一个最小的 fake baostock：第一次会话在翻页时丢数据，第二次会话正常。"""

    package = tmp_path / "fake_site" / "baostock"
    (package / "common").mkdir(parents=True)
    (package / "util").mkdir(parents=True)
    (package / "common" / "context.py").write_text(
        "session = 0\ndefault_socket = None\n",
        encoding="utf-8",
    )
    (package / "util" / "socketutil.py").write_text(
        "import os\n"
        "from baostock.common import context\n"
        "\n"
        "def send_msg(message):\n"
        "    with open(os.environ['FAKE_BS_STATE'], 'a', encoding='utf-8') as handle:\n"
        "        handle.write('send\\n')\n"
        "    if context.session == 1 and 'page 2' in message:\n"
        "        return None\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )
    (package / "__init__.py").write_text(
        "import os\n"
        "from baostock.common import context\n"
        "from baostock.util import socketutil\n"
        "\n"
        "class _Socket:\n"
        "    def settimeout(self, seconds):\n"
        "        pass\n"
        "    def close(self):\n"
        "        pass\n"
        "\n"
        "class _Result:\n"
        "    def __init__(self, rows, *, has_more=False, error_code='0', error_msg='success'):\n"
        "        self._rows = list(rows)\n"
        "        self._cursor = 0\n"
        "        self._has_more = has_more\n"
        "        self.error_code = error_code\n"
        "        self.error_msg = error_msg\n"
        "    def next(self):\n"
        "        if self._cursor < len(self._rows):\n"
        "            return True\n"
        "        if self._has_more:\n"
        "            self._has_more = False\n"
        "            socketutil.send_msg('page 2')\n"
        "        return False\n"
        "    def get_row_data(self):\n"
        "        row = self._rows[self._cursor]\n"
        "        self._cursor += 1\n"
        "        return row\n"
        "\n"
        "def _note(kind):\n"
        "    with open(os.environ['FAKE_BS_STATE'], 'a', encoding='utf-8') as handle:\n"
        "        handle.write(kind + '\\n')\n"
        "\n"
        "def login():\n"
        "    _note('login')\n"
        "    context.session += 1\n"
        "    context.default_socket = _Socket()\n"
        "    return _Result([], error_code='0')\n"
        "\n"
        "def logout():\n"
        "    _note('logout')\n"
        "    if context.default_socket is not None:\n"
        "        context.default_socket.close()\n"
        "    return _Result([])\n"
        "\n"
        "def query_trade_dates(**kwargs):\n"
        "    return _Result([('2026-12-18', '1')])\n"
        "\n"
        "def query_all_stock(day=None):\n"
        "    if context.session == 1:\n"
        "        rows = [('sh.600000', '1', '第一页') for _ in range(2000)]\n"
        "        return _Result(rows, has_more=True)\n"
        "    return _Result([('sh.600000', '1', '浦发银行'), ('sz.000001', '1', '平安银行')])\n",
        encoding="utf-8",
    )
    return package.parent


def test_child_retries_after_a_page_failure_without_accepting_partial_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """翻页超时不能把前 2000 行当完整目录，必须关掉旧会话重试整轮。"""

    fake_site = _write_fake_baostock(tmp_path)
    state_file = tmp_path / "state.log"
    monkeypatch.setenv("PYTHONPATH", str(fake_site))
    monkeypatch.setenv("FAKE_BS_STATE", str(state_file))
    monkeypatch.setattr(catalog_module, "baostock_available", lambda: True)

    frame = fetch_all_securities(timeout=30)

    assert frame["代码"].tolist() == ["600000", "000001"]
    assert frame["名称"].tolist() == ["浦发银行", "平安银行"]
    recorded = state_file.read_text(encoding="utf-8").splitlines()
    assert recorded.count("login") == 2


def test_a_missing_dependency_is_reported_without_touching_the_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise AssertionError("未安装 baostock 时不应启动子进程")

    monkeypatch.setattr(catalog_module, "baostock_available", lambda: False)
    monkeypatch.setattr(catalog_module.subprocess, "run", refuse)

    with pytest.raises(BaostockUnavailable, match="未安装可选依赖"):
        fetch_all_securities()


def test_catalog_rows_feed_the_shared_selection_helper() -> None:
    """产物必须与东财目录同构，否则无法复用那套分类/板块/范围过滤。"""

    frame = fetch_all_securities(runner=lambda _day, _timeout: _SAMPLE)
    assert isinstance(frame, pd.DataFrame)
    assert frame["代码"].map(str).str.fullmatch(r"\d{6}").all()
