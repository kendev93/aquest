#!/usr/bin/env python3
"""下载并解压固定版本的嵌入式 PostgreSQL 二进制。

版本、制品名与 SHA-256 记录在 ``postgres-binaries.lock``，保证 macOS 与 Windows
构建使用同一份可复现的 PostgreSQL 19。需要访问 Maven Central 时可用
``--repo`` 或环境变量 ``AQEST_MAVEN_REPO`` 切换到可用镜像，但校验和不会放松。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

DEFAULT_REPO = "https://repo1.maven.org/maven2"
LOCK_PATH = Path(__file__).with_name("postgres-binaries.lock")


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--platform",
        required=True,
        choices=("darwin-arm64", "windows-x64"),
        help="目标平台",
    )
    parser.add_argument("--output", required=True, type=Path, help="解压输出目录")
    parser.add_argument("--cache-dir", type=Path, default=None, help="下载缓存目录")
    parser.add_argument(
        "--repo",
        default=os.environ.get("AQEST_MAVEN_REPO") or DEFAULT_REPO,
        help="Maven 仓库基础地址",
    )
    return parser.parse_args()


def load_lock() -> dict[str, object]:
    """读取 PostgreSQL 二进制锁文件。"""

    return json.loads(LOCK_PATH.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    """计算文件 SHA-256。"""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_artifact(url: str, destination: Path, expected_sha256: str) -> None:
    """下载制品并校验 SHA-256；缓存文件校验通过时直接复用。"""

    if destination.exists():
        if sha256_file(destination) == expected_sha256:
            print(f"复用已缓存的 PostgreSQL 制品：{destination}")
            return
        destination.unlink()

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_suffix(destination.suffix + ".part")
    print(f"下载 PostgreSQL 制品：{url}")
    try:
        with urllib.request.urlopen(url, timeout=300) as response, temp_path.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
        actual = sha256_file(temp_path)
        if actual != expected_sha256:
            raise RuntimeError(
                f"PostgreSQL 制品校验失败：期望 {expected_sha256}，实际 {actual}（{url}）"
            )
        temp_path.replace(destination)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def extract_archive(jar_path: Path, destination: Path) -> None:
    """从 Maven jar 中取出唯一的 .txz 并解压。"""

    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(jar_path) as archive:
        archives = [name for name in archive.namelist() if name.endswith(".txz")]
        if len(archives) != 1:
            raise RuntimeError(f"PostgreSQL 制品结构异常，期望 1 个 .txz，实际：{archives}")
        with archive.open(archives[0]) as compressed:
            with tarfile.open(fileobj=compressed, mode="r:xz") as tar:
                tar.extractall(destination, filter="data")


def prune_unused_files(root: Path) -> None:
    """删除运行时不需要的文档与静态库，控制安装包体积。"""

    for relative in ("share/doc", "share/man", "include", "lib/pkgconfig"):
        shutil.rmtree(root / relative, ignore_errors=True)
    if (root / "lib").is_dir():
        for static_lib in (root / "lib").glob("*.a"):
            static_lib.unlink(missing_ok=True)


def install_postgres(platform_key: str, output: Path, cache_dir: Path | None, repo: str) -> Path:
    """下载、校验并解压目标平台的 PostgreSQL 二进制到输出目录。"""

    lock = load_lock()
    artifacts = lock["artifacts"]
    assert isinstance(artifacts, dict)
    entry = artifacts[platform_key]
    assert isinstance(entry, dict)

    version = str(lock["version"])
    artifact = str(entry["artifact"])
    filename = str(entry["filename"])
    expected_sha256 = str(entry["sha256"])

    repo_url = repo.rstrip("/")
    url = f"{repo_url}/io/zonky/test/postgres/{artifact}/{version}/{filename}"
    cache_root = cache_dir or Path(tempfile.gettempdir()) / "aquest-desktop-cache"
    jar_path = cache_root / filename
    download_artifact(url, jar_path, expected_sha256)

    output.parent.mkdir(parents=True, exist_ok=True)
    staging = output.parent / f".{output.name}.tmp-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        extract_archive(jar_path, staging)
        prune_unused_files(staging)
        binary = staging / "bin" / ("postgres.exe" if platform_key.startswith("windows") else "postgres")
        if not binary.exists():
            raise RuntimeError(f"PostgreSQL 解压结果缺少可执行文件：{binary}")
        if not platform_key.startswith("windows"):
            binary.chmod(binary.stat().st_mode | 0o111)
        shutil.rmtree(output, ignore_errors=True)
        staging.replace(output)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(f"PostgreSQL {version} 已准备到：{output}")
    return output


def main() -> None:
    """脚本入口。"""

    args = parse_args()
    install_postgres(args.platform, args.output.resolve(), args.cache_dir, args.repo)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - 命令行入口统一输出可读错误
        print(f"准备 PostgreSQL 失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
