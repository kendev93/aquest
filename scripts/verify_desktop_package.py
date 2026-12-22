"""Exercise a packaged desktop runtime without opening a browser."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from urllib.request import urlopen

from aquest.market_data.store import MarketDataStore
from aquest.strategy_discovery.postgres_job_store import PostgresStrategyJobStore


def verify_manual(manual: str) -> None:
    for section in ("如何用 AI 查手册", "榜单模拟盘", "本地行情", "17. 使用手册"):
        if section not in manual:
            raise RuntimeError(f"桌面版使用手册缺少内容：{section}")


@contextmanager
def package_executable(archive: Path, root: Path) -> Iterator[Path]:
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as package:
            manual = package.read("AQuest/AQuest-平台使用手册.txt").decode("utf-8-sig")
            verify_manual(manual)
            package.extractall(root)
        yield root / "AQuest" / "AQuest.exe"
    else:
        mount = root / "mounted"
        subprocess.run(
            [
                "hdiutil",
                "attach",
                str(archive),
                "-readonly",
                "-nobrowse",
                "-mountpoint",
                str(mount),
            ],
            check=True,
        )
        try:
            if (mount / "AQuest-平台使用手册.txt").exists():
                raise RuntimeError("macOS DMG 仍包含平台使用手册")
            yield mount / "AQuest.app" / "Contents" / "MacOS" / "AQuest"
        finally:
            subprocess.run(["hdiutil", "detach", str(mount)], check=True)


@contextmanager
def running_app(
    executable: Path, data: Path, *, use_default: bool = False
) -> Iterator[dict[str, int]]:
    command = [str(executable), "--headless"]
    if not use_default:
        command.extend(["--data-dir", str(data)])
    process = subprocess.Popen(command, stdin=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"桌面程序提前退出：{process.returncode}")
            try:
                config = json.loads((data / "config.json").read_text(encoding="utf-8"))
                base = f"http://127.0.0.1:{config['web_port']}"
                with urlopen(f"{base}/readyz", timeout=2) as response:
                    if response.status == 200:
                        break
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(0.5)
        else:
            raise TimeoutError("桌面程序未就绪")
        with urlopen(f"{base}/aquest", timeout=5) as response:
            if b"<html" not in response.read().lower():
                raise RuntimeError("前端静态入口无效")
        yield config
    except BaseException:
        failed = True
        raise
    else:
        failed = False
    finally:
        assert process.stdin is not None
        process.stdin.close()
        try:
            if process.wait(timeout=60) and not failed:
                raise RuntimeError(f"桌面程序退出失败：{process.returncode}")
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            if not failed:
                raise


def verify(executable: Path, data: Path, *, existing_job: str | None = None) -> str:
    job_id = uuid.uuid4().hex
    with running_app(executable, data, use_default=existing_job is not None) as config:
        password = quote((data / "postgres-password").read_text().strip(), safe="")
        os.environ["AQUEST_POSTGRES_STATE_DSN"] = (
            f"postgresql://aquest:{password}@127.0.0.1:{config['postgres_port']}/aquest"
        )
        market = MarketDataStore()
        try:
            store = PostgresStrategyJobStore(market)
            if existing_job is not None:
                state = store.read_state(existing_job) or {}
                if state.get("status") != "failed":
                    raise RuntimeError("默认路径启动后未找到迁移前的任务记录")
            # 故意提供无效任务，用稳定的错误结果验证 worker 领取、分发和上报，
            # 无需从网络下载行情。
            store.create(job_id, operation="discovery", payload={}, description="桌面包验证")
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                state = store.read_state(job_id) or {}
                if state.get("status") == "failed":
                    if "策略实验请求内容无效" not in str(state.get("error")):
                        raise RuntimeError(f"worker 返回了意外错误：{state}")
                    break
                time.sleep(0.5)
            else:
                raise TimeoutError("worker 未完成验证任务")
        finally:
            market.close_postgres_state()

    for key in ("web_port", "api_port", "postgres_port"):
        with socket.socket() as listener:
            if listener.connect_ex(("127.0.0.1", config[key])) == 0:
                raise RuntimeError(f"退出后端口仍在监听：{config[key]}")

    with running_app(executable, data, use_default=existing_job is not None) as restarted:
        if restarted != config:
            raise RuntimeError("重启后配置发生变化")
        market = MarketDataStore()
        try:
            state = PostgresStrategyJobStore(market).read_state(job_id) or {}
            if state.get("status") != "failed":
                raise RuntimeError("重启后验证任务未保留")
        finally:
            market.close_postgres_state()

    return job_id


def grant_windows_users_access(root: Path) -> None:
    """为 Windows 验证临时目录授予 Users 组完全控制权限。

    GitHub Actions 临时目录的 ACL 只包含 SYSTEM 与 Administrators；initdb 在
    Windows 上会移除 Administrators 并以受限令牌重新执行自身，缺少 Users 权限时
    无法读取包内 DLL，会以 0xc0000135 退出。其他平台无需处理。
    """

    subprocess.run(
        ["icacls", str(root), "/grant", "*S-1-5-32-545:(OI)(CI)F"],
        check=True,
        capture_output=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--online-market", action="store_true")
    args = parser.parse_args()
    suffix = "*.zip" if sys.platform == "win32" else "*.dmg"
    (archive,) = args.directory.glob(suffix)
    with tempfile.TemporaryDirectory(prefix="aquest-desktop-") as temporary:
        root = Path(temporary)
        if sys.platform == "win32":
            grant_windows_users_access(root)
        data = root / "测试 data"
        # Windows 下同时验证解压目录包含中文与空格的情况，覆盖 PostgreSQL 工具的路径编码问题。
        extract_root = root / "测试 安装" if sys.platform == "win32" else root
        try:
            with package_executable(archive.resolve(), extract_root) as executable:
                if sys.platform == "win32":
                    local = root / "测试 data"
                    data = local / "Aquest"
                    legacy_job = verify(executable, data)
                    old_log = data / "logs" / "backend.log"
                    old_log.write_bytes("旧版日志".encode("gbk"))
                    (old_log.parent / ".python-logs-utf8").unlink(missing_ok=True)
                    program = root / "ProgramData"
                    data = program / "AQuest"
                    with patch.dict(
                        os.environ,
                        {
                            "ProgramData": str(program),
                            "LOCALAPPDATA": str(local),
                            "AQEST_DATA_DIR": "",
                        },
                    ):
                        verify(executable, data, existing_job=legacy_job)
                    if not old_log.exists() or not list(
                        (data / "logs").glob("backend.log.legacy-*")
                    ):
                        raise RuntimeError("旧版日志未归档或迁移源被删除")
                    (data / "logs" / "backend.log").read_text(encoding="utf-8")
                else:
                    verify(executable, data)
                if args.online_market:
                    resource = executable.parent
                    if sys.platform == "darwin":
                        resource = resource.parent / "Resources"
                    runtime = (
                        resource
                        / "runtime"
                        / ("aquest-backend.exe" if sys.platform == "win32" else "aquest-backend")
                    )
                    subprocess.run([str(runtime), "--check-online-market"], check=True, timeout=180)
        except Exception:
            for log in sorted((data / "logs").glob("*.log")):
                print(f"\n{log.name}\n{log.read_text(encoding='utf-8', errors='replace')[-8000:]}")
            raise


if __name__ == "__main__":
    main()
