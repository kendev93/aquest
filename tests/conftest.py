"""Shared pytest configuration for isolated application tests."""

from __future__ import annotations

import os
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

from aquest.adapters import online_market_sync
from aquest.adapters.baostock_catalog import BaostockUnavailable

_REPO_ROOT = Path(__file__).resolve().parents[1]
_EMBEDDED_PG_BIN = _REPO_ROOT / "build" / "desktop" / "postgres" / "bin"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_postgres(dsn: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(dsn, connect_timeout=1):
                return
        except psycopg.Error as exc:
            last_error = exc
            time.sleep(0.1)
    raise RuntimeError(f"等待测试 PostgreSQL 启动超时: {last_error}")


def _start_embedded_postgres(root: Path) -> tuple[str, subprocess.Popen[bytes]]:
    """在临时目录启动桌面端打包的嵌入式 PostgreSQL，供无外部服务时本地跑测试。"""

    if not (_EMBEDDED_PG_BIN / "initdb").is_file() or not (_EMBEDDED_PG_BIN / "postgres").is_file():
        raise RuntimeError(
            "缺少测试用 PostgreSQL：请设置 AQUEST_TEST_POSTGRES_DSN，或先准备本地 PostgreSQL"
        )
    data_dir = root / "pgdata"
    port = _free_port()
    subprocess.run(
        [
            str(_EMBEDDED_PG_BIN / "initdb"),
            "-D",
            str(data_dir),
            "-U",
            "aquest",
            "--auth=trust",
            "--encoding=UTF8",
            "--locale=C",
        ],
        check=True,
        capture_output=True,
    )
    process = subprocess.Popen(
        [
            str(_EMBEDDED_PG_BIN / "postgres"),
            "-D",
            str(data_dir),
            "-p",
            str(port),
            "-h",
            "127.0.0.1",
            "-k",
            "/tmp" if Path("/tmp").is_dir() else str(root),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    admin_dsn = f"postgresql://aquest@127.0.0.1:{port}/postgres"
    try:
        _wait_for_postgres(admin_dsn)
    except RuntimeError:
        process.terminate()
        raise
    with psycopg.connect(admin_dsn, autocommit=True) as connection:
        connection.execute("CREATE DATABASE aquest_test")
    return f"postgresql://aquest@127.0.0.1:{port}/aquest_test", process


@pytest.fixture(scope="session", autouse=True)
def postgres_test_database(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """准备隔离的 PostgreSQL 测试库与本次会话专用的 schema 前缀。

    优先使用 ``AQUEST_TEST_POSTGRES_DSN``（CI 的 postgres service）；本地没有设置时
    自动启动 ``build/desktop/postgres`` 下的嵌入式 PostgreSQL。每个 ``database_path``
    会映射到带会话前缀的独立 schema，测试结束后统一清理。
    """

    owned_process: subprocess.Popen[bytes] | None = None
    dsn = os.getenv("AQUEST_TEST_POSTGRES_DSN")
    if not dsn:
        dsn, owned_process = _start_embedded_postgres(tmp_path_factory.mktemp("embedded-pg"))
    prefix = f"t_{uuid.uuid4().hex[:8]}_"
    previous = {
        key: os.environ.get(key)
        for key in (
            "AQUEST_POSTGRES_STATE_DSN",
            "AQUEST_TEST_SCHEMA_PREFIX",
            "AQUEST_POSTGRES_PASSWORD_FILE",
        )
    }
    os.environ["AQUEST_POSTGRES_STATE_DSN"] = dsn
    os.environ["AQUEST_TEST_SCHEMA_PREFIX"] = prefix
    os.environ.pop("AQUEST_POSTGRES_PASSWORD_FILE", None)
    try:
        yield dsn
    finally:
        try:
            with psycopg.connect(dsn, autocommit=True) as connection:
                rows = connection.execute(
                    "SELECT nspname FROM pg_namespace WHERE nspname LIKE %s",
                    [f"{prefix}%"],
                ).fetchall()
                for (schema,) in rows:
                    connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        except psycopg.Error:
            pass
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if owned_process is not None:
            owned_process.terminate()
            try:
                owned_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                owned_process.kill()


@pytest.fixture(autouse=True)
def disable_automatic_market_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ordinary tests offline; scheduler tests opt in explicitly."""

    monkeypatch.setenv("AQUEST_AUTO_SYNC_ENABLED", "0")


@pytest.fixture(autouse=True)
def disable_release_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认关掉上游版本检查。

    它是 app 装配期起来的后台任务，不关掉的话每个 `create_app` 的测试都会真的去连
    GitHub——慢、看网络、还可能在 CI 里被限流。版本检查自己的用例注入假的上游，
    或者显式改回这个环境变量。
    """

    monkeypatch.setenv("AQUEST_UPDATE_CHECK", "off")


@pytest.fixture(autouse=True)
def disable_real_baostock_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the baostock catalog offline too.

    baostock 是可选依赖，装了之后目录发现会真的去连它的 TCP 服务——那是联网
    且串行的，不能进测试。默认当作「没装」，让目录走东财回退路径；专门验证
    baostock 的用例自己 monkeypatch 覆盖回来。
    """

    def refuse(**_kwargs: object) -> object:
        raise BaostockUnavailable("测试中未启用 baostock 目录源")

    monkeypatch.setattr(online_market_sync, "fetch_all_securities", refuse)


@pytest.fixture(autouse=True)
def isolate_default_data_dir(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let app-factory tests initialize the user's home data directory."""

    monkeypatch.setenv("AQUEST_DATA_DIR", str(tmp_path / "default-aquest"))
