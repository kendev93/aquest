#!/usr/bin/env python3
"""把 Docker Compose 中的 PostgreSQL 行情库完整迁移到本地安装的 AQuest。

工作流程：
1. 从正在运行的 Docker PostgreSQL 容器导出 ``aquest`` 数据库（pg_dump 自定义格式）；
2. 退出本地 AQuest 后，保留旧的 ``pgdata`` 目录为备份，用内嵌 PostgreSQL 19 初始化
   一个全新数据目录并启动临时实例；
3. 通过本机临时 TCP 转发，让 Docker 里的 ``pg_restore`` 连接到本地临时实例完成覆盖恢复；
4. 运行本地安装的 ``aquest-backend init-db`` 校验/补齐表结构，再优雅停止临时实例。

失败或中断时会自动清理失败的新目录并恢复原有 ``pgdata``，不会破坏旧库。
只依赖 Python 标准库、Docker CLI 与本地已安装的 AQuest（PostgreSQL 19 二进制）。
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import json
import os
import platform
import secrets
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_USER = "aquest"
DEFAULT_SOURCE_DB = "aquest"
DEFAULT_LOCAL_DB = "aquest"
DEFAULT_LOCAL_POSTGRES_PORT = 55432
MIGRATION_CHUNK_SIZE = 1024 * 1024
PROGRESS_INTERVAL_BYTES = 100 * 1024 * 1024


class MigrationError(RuntimeError):
    """迁移流程中的可读错误。"""


@dataclasses.dataclass(frozen=True)
class SourceDatabase:
    """Docker 来源 PostgreSQL 信息。"""

    container: str
    image: str
    user: str
    database: str
    summary: str = ""


@dataclasses.dataclass(frozen=True)
class LocalTarget:
    """本地桌面端 AQuest 的目标路径与连接参数。"""

    data_dir: Path
    config_path: Path
    postgres_port: int
    password: str
    pgdata_dir: Path
    postgres_root: Path
    postgres_bin_dir: Path
    runtime_exe: Path | None

    def env(self) -> dict[str, str]:
        """构造调用内嵌 PostgreSQL 工具所需的环境变量。"""

        env = os.environ.copy()
        path_parts = [str(self.postgres_bin_dir)]
        if env.get("PATH"):
            path_parts.append(env["PATH"])
        env["PATH"] = os.pathsep.join(path_parts)
        lib_dir = self.postgres_root / "lib"
        if sys.platform == "darwin":
            current = env.get("DYLD_LIBRARY_PATH", "")
            env["DYLD_LIBRARY_PATH"] = f"{lib_dir}:{current}" if current else str(lib_dir)
        elif os.name != "nt":
            current = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = f"{lib_dir}:{current}" if current else str(lib_dir)
        return env

    def dsn(self) -> str:
        """返回供本地 backend init-db 使用的连接串。"""

        return (
            f"postgresql://aquest:{quote(self.password, safe='')}"
            f"@127.0.0.1:{self.postgres_port}/{DEFAULT_LOCAL_DB}"
        )


def _binary_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def resolve_data_dir(override: str | None) -> Path:
    """按桌面启动器相同规则确定本地 AQuest 数据目录。"""

    if override and override.strip():
        return Path(override.strip()).expanduser().resolve()
    env_dir = (os.getenv("AQEST_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "Aquest"
    if system == "Windows":
        return _resolve_windows_data_dir()
    return Path.home() / ".aquest"


def _resolve_windows_data_dir() -> Path:
    """返回 Windows 数据目录，并自动迁移旧版 %LOCALAPPDATA%\\Aquest。"""

    program_data = (os.getenv("ProgramData") or "").strip() or r"C:\ProgramData"
    target = Path(program_data) / "AQuest"
    legacy_root = Path(
        (os.getenv("LOCALAPPDATA") or "").strip() or str(Path.home() / "AppData" / "Local")
    )
    legacy = legacy_root / "Aquest"
    if target.exists() or not legacy.exists():
        return target
    try:
        legacy.rename(target)
        return target
    except OSError:
        pass
    # 跨盘等无法重命名时退回复制，复制失败则继续使用旧目录。
    try:
        shutil.copytree(legacy, target)
    except OSError:
        shutil.rmtree(target, ignore_errors=True)
        return legacy
    shutil.rmtree(legacy, ignore_errors=True)
    return target


def read_local_postgres_port(config_path: Path) -> int:
    """读取本地 config.json 的 postgres_port，缺失时使用默认端口。"""

    if not config_path.is_file():
        return DEFAULT_LOCAL_POSTGRES_PORT
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationError(f"读取本地配置失败：{config_path}（{exc}）") from exc
    port = payload.get("postgres_port", DEFAULT_LOCAL_POSTGRES_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise MigrationError(f"本地配置中的 postgres_port 无效：{port!r}")
    return port


def ensure_local_password(data_dir: Path) -> str:
    """读取或生成与桌面启动器一致的内嵌 PostgreSQL 密码文件。"""

    password_path = data_dir / "postgres-password"
    if password_path.is_file():
        password = password_path.read_text(encoding="utf-8").strip()
        if password:
            return password
    data_dir.mkdir(parents=True, exist_ok=True)
    password = secrets.token_hex(24)
    temp_path = password_path.with_name(f"{password_path.name}.{os.getpid()}.tmp")
    temp_path.write_text(password, encoding="utf-8")
    with contextlib.suppress(OSError):
        temp_path.chmod(0o600)
    os.replace(temp_path, password_path)
    return password


def _candidate_postgres_roots(explicit: str | None) -> list[Path]:
    candidates: list[Path] = []
    if explicit and explicit.strip():
        candidates.append(Path(explicit.strip()).expanduser())
    env_root = (os.getenv("AQEST_POSTGRES_DIR") or "").strip()
    if env_root:
        candidates.append(Path(env_root).expanduser())
    system = platform.system()
    if system == "Darwin":
        candidates.extend(
            [
                Path("/Applications/AQuest.app/Contents/Resources/postgres"),
                Path.home() / "Applications" / "AQuest.app" / "Contents" / "Resources" / "postgres",
            ]
        )
    elif system == "Windows":
        local = (os.getenv("LOCALAPPDATA") or "").strip()
        if local:
            candidates.append(Path(local) / "Programs" / "AQuest" / "postgres")
        candidates.append(Path("C:/Program Files/AQuest/postgres"))
    candidates.append(REPO_ROOT / "build" / "desktop" / "postgres")
    return candidates


def resolve_postgres_root(explicit: str | None) -> Path:
    """定位本地安装包内嵌的 PostgreSQL 根目录（包含 bin 与 lib）。

    显式指定的路径不会回退到自动探测：如果传入的目录里没有 ``bin/postgres``，
    直接报错，避免用户在指定错误路径后仍静默使用其它安装位置。
    """

    if explicit and explicit.strip():
        candidates = [Path(explicit.strip()).expanduser()]
    else:
        candidates = _candidate_postgres_roots(None)
    searched: list[str] = []
    for candidate in candidates:
        roots = [candidate]
        if candidate.name == "bin":
            roots.append(candidate.parent)
        for root in roots:
            searched.append(str(root))
            binary = root / "bin" / _binary_name("postgres")
            if binary.is_file():
                return root
    detail = "、".join(dict.fromkeys(searched)) or "（无候选路径）"
    raise MigrationError(
        "找不到本地 AQuest 的内嵌 PostgreSQL 二进制（需要 bin/postgres）。"
        f"已查找：{detail}。"
        "可通过 --postgres-bin-dir 指定包含 postgres 可执行文件的目录（或 postgres 根目录）。"
    )


def _resolve_runtime_exe(postgres_root: Path) -> Path | None:
    resources = postgres_root.parent
    executable = resources / "runtime" / _binary_name("aquest-backend")
    return executable if executable.is_file() else None


def build_local_target(data_dir: Path, postgres_root: Path) -> LocalTarget:
    """组装本地目标信息并确认真实的可执行文件。"""

    bin_dir = postgres_root / "bin"
    for name in ("initdb", "postgres", "pg_ctl"):
        if not (bin_dir / _binary_name(name)).is_file():
            raise MigrationError(f"内嵌 PostgreSQL 不完整，缺少 {bin_dir / _binary_name(name)}")
    return LocalTarget(
        data_dir=data_dir,
        config_path=data_dir / "config.json",
        postgres_port=read_local_postgres_port(data_dir / "config.json"),
        password=ensure_local_password(data_dir),
        pgdata_dir=data_dir / "pgdata",
        postgres_root=postgres_root,
        postgres_bin_dir=bin_dir,
        runtime_exe=_resolve_runtime_exe(postgres_root),
    )


def _run_capture(
    command: Sequence[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MigrationError(f"找不到命令：{command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MigrationError(f"命令执行超时：{' '.join(command[:3])}") from exc


def _docker(*args: str, timeout: float | None = 60) -> str:
    if shutil.which("docker") is None:
        raise MigrationError("找不到 docker 命令，请先安装并启动 Docker Desktop")
    result = _run_capture(["docker", *args], timeout=timeout)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip()
        raise MigrationError(f"Docker 命令失败（docker {' '.join(args[:4])}）：{message}")
    return result.stdout.strip()


def find_source_container(explicit: str | None) -> str:
    """找到运行中的 Docker PostgreSQL 容器。"""

    if explicit and explicit.strip():
        container = explicit.strip()
        running = _docker("inspect", "-f", "{{.State.Running}}", container)
        if running.lower() != "true":
            raise MigrationError(f"Docker 容器 {container} 没有在运行")
        return container

    filters = [
        [
            "ps",
            "-q",
            "--filter",
            "label=com.docker.compose.project=aquest",
            "--filter",
            "label=com.docker.compose.service=postgres",
        ],
        ["ps", "-q", "--filter", "name=aquest-postgres"],
    ]
    for args in filters:
        output = _docker(*args)
        matches = [line.strip() for line in output.splitlines() if line.strip()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise MigrationError(
                "找到多个候选 Docker PostgreSQL 容器，请用 --source-container 指定："
                + ", ".join(matches)
            )

    # 兼容改过 Compose 项目名但同属本仓库目录的部署。
    output = _docker("ps", "-q", "--filter", "label=com.docker.compose.service=postgres")
    candidates: list[str] = []
    for container in [line.strip() for line in output.splitlines() if line.strip()]:
        working_dir = _docker(
            "inspect",
            "-f",
            '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
            container,
        )
        project = _docker(
            "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project"}}', container
        )
        if project == "aquest" or (working_dir and Path(working_dir).resolve() == REPO_ROOT):
            candidates.append(container)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise MigrationError(
            "找不到运行中的 AQuest Docker PostgreSQL 容器。请先在部署目录执行 "
            "docker compose up -d，或用 --source-container 指定容器名。"
        )
    raise MigrationError(
        "找到多个 AQuest PostgreSQL 容器，请用 --source-container 指定：" + ", ".join(candidates)
    )


def _validate_identifier(value: str, label: str) -> str:
    if not value or not (value[0].isalpha() or value[0] == "_"):
        raise MigrationError(f"{label} 不合法：{value!r}")
    if not all(ch.isalnum() or ch in {"_", "$"} for ch in value):
        raise MigrationError(f"{label} 不合法：{value!r}")
    return value


def _source_psql(
    source: SourceDatabase,
    sql: str,
    *,
    password: str | None = None,
) -> str:
    command = ["exec"]
    if password is not None:
        command.extend(["-e", f"PGPASSWORD={password}"])
    command.extend(
        [
            source.container,
            "psql",
            "-X",
            "-q",
            "-A",
            "-t",
            "-w",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            source.user,
            "-d",
            source.database,
            "-c",
            sql,
        ]
    )
    return _docker(*command, timeout=120)


def load_source(
    container: str,
    *,
    user: str,
    database: str,
    password: str | None,
) -> SourceDatabase:
    """确认容器使用 PostgreSQL 并读取汇总信息。"""

    image = _docker("inspect", "-f", "{{.Config.Image}}", container)
    source = SourceDatabase(
        container=container,
        image=image,
        user=_validate_identifier(user, "源数据库用户名"),
        database=_validate_identifier(database, "源数据库名"),
    )
    summary = _source_psql(
        source,
        "SELECT pg_size_pretty(pg_database_size(current_database())) || '|' || "
        "(SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema='public' AND table_type='BASE TABLE')",
        password=password,
    )
    return dataclasses.replace(source, summary=summary.strip())


def _port_open(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def check_local_stopped(local: LocalTarget) -> None:
    """本地 AQuest 或其内嵌 PostgreSQL 还在运行时拒绝覆盖。"""

    if _port_open(local.postgres_port):
        raise MigrationError(
            f"本地 PostgreSQL 端口 {local.postgres_port} 已被占用。"
            "如果本地 AQuest 正在运行，请先从系统托盘退出 AQuest 后再重试。"
        )


class TcpForwarder:
    """把 Docker 容器发到 host.docker.internal 的连接转发给本机回环地址。

    内嵌 PostgreSQL 只监听 127.0.0.1，Docker 容器默认无法访问；恢复期间临时
    开一个随机高端口转发到本地数据库，结束后立即关闭。
    """

    def __init__(self, target_host: str, target_port: int) -> None:
        self._target = (target_host, target_port)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("0.0.0.0", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.5)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._clients: set[socket.socket] = set()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _address = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            upstream = socket.create_connection(self._target, timeout=10)
            upstream.settimeout(None)
            client.settimeout(None)
            with self._lock:
                self._clients.add(client)
                self._clients.add(upstream)
            sockets = [client, upstream]
            while not self._stop.is_set():
                readable, _, errored = select.select(sockets, [], sockets, 0.5)
                if errored:
                    break
                if not readable:
                    continue
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    other = upstream if source is client else client
                    other.sendall(data)
        except OSError:
            return
        finally:
            for endpoint in (client, upstream):
                if endpoint is None:
                    continue
                with self._lock:
                    self._clients.discard(endpoint)
                with contextlib.suppress(OSError):
                    endpoint.close()

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._listener.close()
        with self._lock:
            clients = list(self._clients)
        for endpoint in clients:
            with contextlib.suppress(OSError):
                endpoint.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                endpoint.close()
        self._thread.join(timeout=2)

    def __enter__(self) -> TcpForwarder:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _docker_host_options(password: str) -> list[str]:
    return [
        "run",
        "--rm",
        "--pull=never",
        "--add-host=host.docker.internal:host-gateway",
        "-e",
        f"PGPASSWORD={password}",
    ]


def _target_psql(
    image: str,
    local: LocalTarget,
    proxy_port: int,
    sql: str,
    *,
    database: str = "postgres",
) -> str:
    """通过临时转发连接本地 PostgreSQL 执行只读/建库 SQL。"""

    command = [
        "docker",
        *_docker_host_options(local.password),
        "--entrypoint",
        "psql",
        image,
        "-X",
        "-q",
        "-A",
        "-t",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "host.docker.internal",
        "-p",
        str(proxy_port),
        "-U",
        "aquest",
        "-d",
        database,
        "-c",
        sql,
    ]
    result = _run_capture(command, timeout=120)
    if result.returncode != 0:
        raise MigrationError(
            "连接本地 PostgreSQL 失败：" + (result.stderr or result.stdout).strip()[:400]
        )
    return result.stdout.strip()


def _start_local_postgres(
    local: LocalTarget, log_path: Path
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("ab")
    process = subprocess.Popen(
        [
            str(local.postgres_bin_dir / _binary_name("postgres")),
            "-D",
            str(local.pgdata_dir),
            "-p",
            str(local.postgres_port),
            "-h",
            "127.0.0.1",
        ],
        env=local.env(),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            log_handle.close()
            raise MigrationError(f"本地临时 PostgreSQL 启动失败，请查看日志：{log_path}")
        if _port_open(local.postgres_port, timeout=0.3):
            return process, log_handle
        time.sleep(0.2)
    process.terminate()
    log_handle.close()
    raise MigrationError(f"等待本地临时 PostgreSQL 就绪超时，请查看日志：{log_path}")


def _stop_local_postgres(local: LocalTarget, process: subprocess.Popen[bytes] | None) -> None:
    if process is None:
        return
    pg_ctl = local.postgres_bin_dir / _binary_name("pg_ctl")
    if process.poll() is None and pg_ctl.is_file():
        with contextlib.suppress(Exception):
            _run_capture(
                [
                    str(pg_ctl),
                    "-D",
                    str(local.pgdata_dir),
                    "-w",
                    "-t",
                    "60",
                    "stop",
                    "-m",
                    "fast",
                ],
                timeout=90,
                env=local.env(),
            )
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def _init_local_cluster(local: LocalTarget, log_path: Path) -> None:
    staging = local.data_dir / f"pgdata.migrating-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    password_file = local.data_dir / f".migrate-pg-pass-{os.getpid()}"
    password_file.write_text(local.password, encoding="utf-8")
    with contextlib.suppress(OSError):
        password_file.chmod(0o600)
    command = [
        str(local.postgres_bin_dir / _binary_name("initdb")),
        "-D",
        str(staging),
        "-U",
        "aquest",
        "--pwfile",
        str(password_file),
        "--auth-host=scram-sha-256",
        "--auth-local=trust",
        "--encoding=UTF8",
        "--no-locale",
    ]
    try:
        with log_path.open("ab") as log:
            result = subprocess.run(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=local.env(),
                timeout=180,
                check=False,
            )
        if result.returncode != 0:
            raise MigrationError(f"初始化本地 PostgreSQL 数据目录失败，请查看日志：{log_path}")
        os.rename(staging, local.pgdata_dir)
    finally:
        password_file.unlink(missing_ok=True)
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _tail(path: Path, limit: int = 30) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-limit:])


def _stream_dump_to_restore(
    source: SourceDatabase,
    image: str,
    local: LocalTarget,
    proxy_port: int,
    source_password: str | None,
    logs_dir: Path,
) -> tuple[int, Path, Path]:
    dump_log = logs_dir / "migrate-docker-dump.log"
    restore_log = logs_dir / "migrate-docker-restore.log"
    dump_cmd = ["docker", "exec"]
    if source_password is not None:
        dump_cmd.extend(["-e", f"PGPASSWORD={source_password}"])
    dump_cmd.extend(
        [
            source.container,
            "pg_dump",
            "-U",
            source.user,
            "-d",
            source.database,
            "--format=custom",
            "--compress=1",
            "--no-owner",
            "--no-privileges",
        ]
    )
    restore_cmd = [
        "docker",
        *_docker_host_options(local.password),
        "--interactive",
        "--entrypoint",
        "pg_restore",
        image,
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        "--verbose",
        "-h",
        "host.docker.internal",
        "-p",
        str(proxy_port),
        "-U",
        "aquest",
        "-d",
        DEFAULT_LOCAL_DB,
    ]
    dump_log.write_text("", encoding="utf-8")
    restore_log.write_text("", encoding="utf-8")
    dump_proc: subprocess.Popen[bytes] | None = None
    restore_proc: subprocess.Popen[bytes] | None = None
    try:
        with dump_log.open("ab") as dump_err, restore_log.open("ab") as restore_out:
            dump_proc = subprocess.Popen(
                dump_cmd,
                stdout=subprocess.PIPE,
                stderr=dump_err,
                bufsize=0,
            )
            restore_proc = subprocess.Popen(
                restore_cmd,
                stdin=subprocess.PIPE,
                stdout=restore_out,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
            assert dump_proc.stdout is not None
            assert restore_proc.stdin is not None
            transferred = 0
            next_report = PROGRESS_INTERVAL_BYTES
            broken_pipe = False
            while True:
                chunk = dump_proc.stdout.read(MIGRATION_CHUNK_SIZE)
                if not chunk:
                    break
                try:
                    restore_proc.stdin.write(chunk)
                except (BrokenPipeError, OSError):
                    broken_pipe = True
                    break
                transferred += len(chunk)
                if transferred >= next_report:
                    print(f"  已传输导出数据 {transferred / 1024**2:.0f} MB ...", flush=True)
                    next_report += PROGRESS_INTERVAL_BYTES
            with contextlib.suppress(OSError):
                restore_proc.stdin.close()
            if broken_pipe and dump_proc.poll() is None:
                dump_proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    dump_proc.wait(timeout=10)
                if dump_proc.poll() is None:
                    dump_proc.kill()
            dump_rc = dump_proc.wait()
            restore_rc = restore_proc.wait()
    finally:
        for proc in (dump_proc, restore_proc):
            if proc is None:
                continue
            if proc.poll() is None:
                proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
        for stream in (
            dump_proc.stdout if dump_proc is not None else None,
            restore_proc.stdin if restore_proc is not None else None,
        ):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
    if dump_rc != 0:
        tail = _tail(dump_log)
        raise MigrationError(f"从 Docker 导出数据失败（pg_dump 退出码 {dump_rc}）。\n{tail}")
    if restore_rc != 0:
        tail = _tail(restore_log)
        raise MigrationError(
            f"恢复数据到本地数据库失败（pg_restore 退出码 {restore_rc}）。\n{tail}"
        )
    return 0, dump_log, restore_log


def _run_local_init_db(local: LocalTarget, log_path: Path) -> None:
    if local.runtime_exe is None:
        print("未找到本地 aquest-backend，跳过 init-db 结构校验（应用启动时会自动校验）。")
        return
    env = local.env()
    env["AQUEST_POSTGRES_STATE_DSN"] = local.dsn()
    env["AQUEST_DATA_DIR"] = str(local.data_dir)
    with log_path.open("ab") as log:
        result = subprocess.run(
            [str(local.runtime_exe), "init-db"],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(local.data_dir),
            timeout=300,
            check=False,
        )
    if result.returncode != 0:
        tail = _tail(log_path)
        raise MigrationError(
            f"本地 aquest-backend init-db 校验失败（退出码 {result.returncode}）。\n{tail}"
        )


def _verify_restored(
    source: SourceDatabase,
    source_password: str | None,
    image: str,
    local: LocalTarget,
    proxy_port: int,
) -> str:
    query = (
        "SELECT pg_size_pretty(pg_database_size(current_database())) || '|' || "
        "(SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema='public' AND table_type='BASE TABLE')"
    )
    source_summary = _source_psql(source, query, password=source_password).strip()
    target_summary = _target_psql(
        image, local, proxy_port, query, database=DEFAULT_LOCAL_DB
    ).strip()
    source_tables = source_summary.split("|")[-1]
    target_tables = target_summary.split("|")[-1]
    if source_tables != target_tables:
        raise MigrationError(
            f"恢复后表数量不一致：Docker 源库 {source_tables} 张，本地目标库 {target_tables} 张"
        )
    return target_summary


def _format_target_port(local: LocalTarget) -> str:
    return f"127.0.0.1:{local.postgres_port}"


def _print_plan(source: SourceDatabase, local: LocalTarget) -> None:
    print("迁移计划：")
    print(f"  源数据库：Docker 容器 {source.container}（镜像 {source.image}）")
    print(f"            数据库 {source.database}，用户 {source.user}，{source.summary}")
    print(f"  本地数据目录：{local.data_dir}")
    print(f"  本地数据库：{_format_target_port(local)} / {DEFAULT_LOCAL_DB}")
    print(f"  PostgreSQL 二进制：{local.postgres_bin_dir}")
    if local.runtime_exe is not None:
        print(f"  本地后端 init-db：{local.runtime_exe}")
    print("  原有 pgdata 会重命名为 pgdata.backup-时间戳 保留；迁移失败会自动恢复。")


def _ask_confirm() -> bool:
    try:
        answer = input("确认覆盖本地数据库并继续？[y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in {"y", "yes", "是"}


def migrate(
    source: SourceDatabase,
    local: LocalTarget,
    *,
    source_password: str | None,
    yes: bool,
    dry_run: bool,
) -> None:
    """执行完整的覆盖迁移并处理失败回滚。"""

    if dry_run:
        _print_plan(source, local)
        print("dry-run：仅检查配置，不修改任何本地数据。")
        return
    _print_plan(source, local)
    if not yes and not _ask_confirm():
        print("已取消，未修改本地数据。")
        return

    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    logs_dir = local.data_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    backup_dir: Path | None = None
    installed_fresh = False
    process: subprocess.Popen[bytes] | None = None
    log_handle: BinaryIO | None = None
    try:
        if local.pgdata_dir.exists():
            backup_dir = local.data_dir / f"pgdata.backup-{timestamp}"
            suffix = 1
            while backup_dir.exists():
                backup_dir = local.data_dir / f"pgdata.backup-{timestamp}-{suffix}"
                suffix += 1
            print(f"保留旧数据目录：{backup_dir}")
            os.rename(local.pgdata_dir, backup_dir)
        print("初始化新的本地 PostgreSQL 数据目录…")
        _init_local_cluster(local, logs_dir / "migrate-initdb.log")
        installed_fresh = True
        print(f"启动本地临时 PostgreSQL（{_format_target_port(local)}）…")
        process, log_handle = _start_local_postgres(local, logs_dir / "migrate-postgres.log")
        with TcpForwarder("127.0.0.1", local.postgres_port) as forwarder:
            _target_psql(source.image, local, forwarder.port, f"CREATE DATABASE {DEFAULT_LOCAL_DB}")
            print("从 Docker 导出并恢复到本地数据库（数据量大时可能需要几分钟）…")
            _stream_dump_to_restore(
                source,
                source.image,
                local,
                forwarder.port,
                source_password,
                logs_dir,
            )
            print("校验恢复结果并运行本地 init-db…")
            summary = _verify_restored(source, source_password, source.image, local, forwarder.port)
            _run_local_init_db(local, logs_dir / "migrate-initdb-check.log")
        _stop_local_postgres(local, process)
        process = None
        if log_handle is not None:
            log_handle.close()
            log_handle = None
        print("迁移完成，本地数据库已覆盖为 Docker 数据：")
        print(f"  表数量与大小：{summary}")
        if backup_dir is not None:
            print(f"  旧数据库备份：{backup_dir}")
            print("  确认数据无误后，可手动删除该备份目录以释放空间。")
        print("  请重新启动本地 AQuest 应用验证数据；确认无误后即可停止 Docker Compose。")
    except BaseException as exc:
        _stop_local_postgres(local, process)
        if log_handle is not None:
            with contextlib.suppress(OSError):
                log_handle.close()
        if installed_fresh and local.pgdata_dir.exists():
            shutil.rmtree(local.pgdata_dir, ignore_errors=True)
        if backup_dir is not None and backup_dir.exists() and not local.pgdata_dir.exists():
            os.rename(backup_dir, local.pgdata_dir)
            print("已恢复原有本地数据库。")
        if isinstance(exc, KeyboardInterrupt):
            raise MigrationError("用户中断迁移，已恢复原有本地数据库") from exc
        raise
    finally:
        if log_handle is not None:
            with contextlib.suppress(OSError):
                log_handle.close()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="把 Docker Compose 的 PostgreSQL 数据覆盖迁移到本地安装的 AQuest。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python3 scripts/migrate_docker_to_local.py\n"
            "  python3 scripts/migrate_docker_to_local.py --data-dir "
            '"$HOME/Library/Application Support/Aquest"\n'
        ),
    )
    parser.add_argument("--source-container", help="源 PostgreSQL 容器名/ID（默认自动检测）")
    parser.add_argument("--source-user", default=DEFAULT_SOURCE_USER, help="源数据库用户名")
    parser.add_argument("--source-db", default=DEFAULT_SOURCE_DB, help="源数据库名")
    parser.add_argument("--source-password", help="源数据库密码（容器内本地信任时可省略）")
    parser.add_argument("--data-dir", help="本地 AQuest 数据目录（默认按桌面端规则自动定位）")
    parser.add_argument(
        "--postgres-bin-dir",
        help="内嵌 PostgreSQL 根目录或 bin 目录（默认自动查找安装的 AQuest）",
    )
    parser.add_argument("--yes", action="store_true", help="跳过覆盖确认")
    parser.add_argument("--dry-run", action="store_true", help="只检查并打印迁移计划，不修改数据")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        container = find_source_container(args.source_container)
        source = load_source(
            container,
            user=args.source_user,
            database=args.source_db,
            password=args.source_password,
        )
        data_dir = resolve_data_dir(args.data_dir)
        postgres_root = resolve_postgres_root(args.postgres_bin_dir)
        local = build_local_target(data_dir, postgres_root)
        check_local_stopped(local)
        migrate(
            source,
            local,
            source_password=args.source_password,
            yes=args.yes,
            dry_run=args.dry_run,
        )
    except MigrationError as exc:
        print(f"\n迁移失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
