#!/usr/bin/env python3
"""构建 AQuest 桌面端分发产物（macOS dmg / Windows 解压即用 zip）。

脚本需要在目标平台上运行（不能交叉构建 PyInstaller 后端与 PostgreSQL 二进制）：
- macOS：产出 ``AQuest-<version>-macos-arm64.dmg``，内含 ``AQuest.app``；
- Windows：产出 ``AQuest-<version>-windows-x64.zip``，解压后运行 ``AQuest.exe``。

依赖：Python 3.14、Node/npm、Go、PyInstaller（见
``packaging/desktop/requirements-build.txt``）以及 Python 运行依赖。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_ROOT = ROOT / "build" / "desktop"
DESKTOP_DIR = ROOT / "desktop"
WEB_UI_DIR = ROOT / "web-ui"

MAC_SIGN_ENV = "AQUEST_SIGN_IDENTITY"
WIN_SIGN_ENVS = ("AQUEST_WINDOWS_CERT_PFX", "AQUEST_WINDOWS_CERT_THUMBPRINT")


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", default=None, help="覆盖 pyproject.toml 中的版本号")
    parser.add_argument(
        "--skip-frontend",
        action="store_true",
        help="跳过前端构建，直接使用 web-ui/dist（仍需存在）",
    )
    parser.add_argument(
        "--unsigned",
        action="store_true",
        help="强制产出未签名产物（macOS 仍会做 ad-hoc 签名供本机运行）",
    )
    parser.add_argument(
        "--require-signing",
        action="store_true",
        help="缺少签名凭据时直接失败；发布流水线应带上此参数",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=ROOT / "dist" / "desktop",
        help="最终产物输出目录（默认 dist/desktop）",
    )
    return parser.parse_args()


def run(command: list[str], *, cwd: Path | None = None, quiet: bool = False) -> None:
    """打印并执行外部命令，失败时抛出异常。"""

    print("+", " ".join(str(part) for part in command), flush=True)
    kwargs: dict[str, object] = {"cwd": cwd, "check": True}
    if quiet:
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    subprocess.run(command, **kwargs)  # noqa: S603 - 构建脚本只执行固定命令


def detect_platform() -> str:
    """返回当前主机对应的分发平台标识。"""

    system = platform.system()
    machine = platform.machine().lower()
    if system == "Darwin" and machine in {"arm64", "aarch64"}:
        return "darwin-arm64"
    if system == "Windows" and machine in {"amd64", "x86_64"}:
        return "windows-x64"
    raise SystemExit(
        f"不支持的构建平台：{system} {machine}（当前仅支持 macOS arm64 与 Windows x64）"
    )


def read_version(override: str | None) -> str:
    """读取并校验版本号；pyproject 与 aquest.__version__ 必须一致。"""

    version = override
    if version is None:
        payload = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        version = str(payload["project"]["version"]).strip()
    init_text = (ROOT / "aquest" / "__init__.py").read_text(encoding="utf-8")
    if f'__version__ = "{version}"' not in init_text:
        raise SystemExit(
            f"版本号不一致：pyproject.toml 为 {version}，aquest/__init__.py 未声明相同版本"
        )
    return version


def npm_command(npm: str, *args: str) -> list[str]:
    """构造可在 Windows 上直接执行的 npm 命令。"""

    # Windows 上 npm 实际是 npm.cmd，CreateProcess 不能直接执行批处理文件，
    # 需要经过 cmd.exe；否则 subprocess 会报 WinError 193。
    if os.name == "nt":
        return ["cmd.exe", "/c", npm, *args]
    return [npm, *args]


def build_frontend(skip: bool) -> None:
    """构建 Vue 前端并把产物复制到 desktop/webdist/dist 供 Go 嵌入。"""

    if not skip:
        npm = shutil.which("npm")
        if not npm:
            raise SystemExit("找不到 npm，请先安装 Node.js 并确保 npm 在 PATH 中")
        if not (WEB_UI_DIR / "node_modules").is_dir():
            run(npm_command(npm, "ci"), cwd=WEB_UI_DIR)
        run(npm_command(npm, "run", "build"), cwd=WEB_UI_DIR)

    dist = WEB_UI_DIR / "dist"
    if not (dist / "index.html").is_file():
        raise SystemExit(f"前端产物不完整，缺少 {dist / 'index.html'}，请先执行 npm run build")

    target = DESKTOP_DIR / "webdist" / "dist"
    target.mkdir(parents=True, exist_ok=True)
    for child in target.iterdir():
        if child.name == ".gitkeep":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.copytree(dist, target, dirs_exist_ok=True, symlinks=True)
    print(f"前端产物已复制到 {target}")


def build_backend() -> Path:
    """使用 PyInstaller onedir 打包后端可执行文件。"""

    if importlib.util.find_spec("PyInstaller") is None:
        raise SystemExit(
            "当前 Python 环境缺少 PyInstaller，请先执行："
            "python -m pip install -r packaging/desktop/requirements-build.txt"
        )
    backend_dist = BUILD_ROOT / "backend-dist"
    workpath = BUILD_ROOT / "pyinstaller-work"
    shutil.rmtree(backend_dist, ignore_errors=True)
    shutil.rmtree(workpath, ignore_errors=True)

    run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(backend_dist),
            "--workpath",
            str(workpath),
            str(ROOT / "packaging" / "desktop" / "aquest-backend.spec"),
        ],
        cwd=ROOT,
    )

    output = backend_dist / "aquest-backend"
    executable = output / ("aquest-backend.exe" if os.name == "nt" else "aquest-backend")
    if not executable.is_file():
        raise SystemExit(f"PyInstaller 未生成预期的后端可执行文件：{executable}")
    print(f"后端打包完成：{output}")
    return output


def fetch_postgres(platform_key: str) -> Path:
    """下载并准备目标平台的 PostgreSQL 19 二进制。"""

    output = BUILD_ROOT / "postgres"
    run(
        [
            sys.executable,
            str(ROOT / "packaging" / "desktop" / "fetch_postgres.py"),
            "--platform",
            platform_key,
            "--output",
            str(output),
            "--cache-dir",
            str(BUILD_ROOT / "cache" / "postgres"),
        ],
        cwd=ROOT,
    )
    binary = output / "bin" / ("postgres.exe" if platform_key.startswith("windows") else "postgres")
    if not binary.is_file():
        raise SystemExit(f"PostgreSQL 二进制准备不完整，缺少 {binary}")
    return output


def find_go() -> str:
    """查找 Go 工具链。"""

    go = os.environ.get("GO_BINARY") or shutil.which("go")
    if not go:
        raise SystemExit("找不到 Go 工具链，请安装 Go 1.26+ 并确保 go 在 PATH 中")
    return go


def copy_tree(source: Path, destination: Path) -> None:
    """复制目录并保留符号链接（PostgreSQL dylib 依赖软链接）。"""

    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination, symlinks=True)


def copy_licenses(destination: Path) -> None:
    """复制项目与第三方许可证。"""

    destination.mkdir(parents=True, exist_ok=True)
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        source = ROOT / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    licenses_dir = ROOT / "packaging" / "desktop" / "licenses"
    if licenses_dir.is_dir():
        for item in licenses_dir.iterdir():
            if item.is_file():
                shutil.copy2(item, destination / item.name)


def build_mac_icon(resources: Path) -> None:
    """从品牌图生成 .icns 图标，供 Info.plist 引用。"""

    source = ROOT / "assets" / "branding" / "aquest-mark.png"
    if not source.is_file():
        return
    iconset = BUILD_ROOT / "AQuest.iconset"
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir(parents=True)
    sizes = {
        "icon_16x16.png": 16,
        "icon_16x16@2x.png": 32,
        "icon_32x32.png": 32,
        "icon_32x32@2x.png": 64,
        "icon_128x128.png": 128,
        "icon_128x128@2x.png": 256,
        "icon_256x256.png": 256,
        "icon_256x256@2x.png": 512,
        "icon_512x512.png": 512,
        "icon_512x512@2x.png": 1024,
    }
    for name, size in sizes.items():
        run(
            ["sips", "-z", str(size), str(size), str(source), "--out", str(iconset / name)],
            quiet=True,
        )
    run(
        ["iconutil", "-c", "icns", str(iconset), "-o", str(resources / "AQuest.icns")],
        quiet=True,
    )


def stage_macos(version: str, go: str, backend_dir: Path, postgres_dir: Path) -> Path:
    """组装 AQuest.app 并返回 app 路径。"""

    app_path = BUILD_ROOT / "stage" / "AQuest.app"
    shutil.rmtree(app_path, ignore_errors=True)
    contents = app_path / "Contents"
    macos_dir = contents / "MacOS"
    resources = contents / "Resources"
    macos_dir.mkdir(parents=True)
    resources.mkdir(parents=True)

    run(
        [
            go,
            "build",
            "-trimpath",
            "-ldflags",
            f"-s -w -X main.version={version}",
            "-o",
            str(macos_dir / "AQuest"),
            ".",
        ],
        cwd=DESKTOP_DIR,
    )
    copy_tree(backend_dir, resources / "runtime")
    copy_tree(postgres_dir, resources / "postgres")
    copy_licenses(resources / "licenses")
    build_mac_icon(resources)

    plist = (ROOT / "packaging" / "macos" / "Info.plist").read_text(encoding="utf-8")
    (contents / "Info.plist").write_text(plist.replace("__VERSION__", version), encoding="utf-8")
    return app_path


def mac_signing_ready() -> bool:
    """判断是否具备完整的 macOS 签名与公证凭据。"""

    if not os.environ.get(MAC_SIGN_ENV):
        return False
    if os.environ.get("AQUEST_NOTARY_PROFILE"):
        return True
    return all(
        os.environ.get(key)
        for key in ("AQUEST_APPLE_ID", "AQUEST_APPLE_TEAM_ID", "AQUEST_APPLE_APP_PASSWORD")
    )


def package_macos(
    app_path: Path,
    version: str,
    output_dir: Path,
    *,
    unsigned: bool,
    require_signing: bool,
) -> Path:
    """签名、公证并生成 dmg。"""

    identity_present = bool(os.environ.get(MAC_SIGN_ENV))
    signed = not unsigned and identity_present
    if require_signing and not signed:
        raise SystemExit("缺少 macOS 签名/公证凭据，无法产出正式发布包")
    if signed and not mac_signing_ready():
        raise SystemExit(
            "已配置 AQUEST_SIGN_IDENTITY，但缺少公证凭据"
            "（AQUEST_NOTARY_PROFILE 或 Apple ID 三元组）"
        )

    if not signed:
        print("提示：未配置 macOS 签名凭据，本次产物为未签名包")
    dmg_path = output_dir / f"AQuest-{version}-macos-arm64.dmg"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aquest-manual-") as temporary:
        manual = Path(temporary) / "AQuest-平台使用手册.txt"
        run(
            [
                sys.executable,
                str(ROOT / "scripts" / "generate_user_manual.py"),
                "--macos-version",
                version,
                "--output",
                str(manual),
            ]
        )
        run(
            [
                "bash",
                str(ROOT / "packaging" / "macos" / "sign_and_notarize.sh"),
                str(app_path),
                str(dmg_path),
                f"AQuest {version}",
                str(manual),
            ],
            cwd=ROOT,
        )
    return dmg_path


def stage_windows(version: str, go: str, backend_dir: Path, postgres_dir: Path) -> Path:
    """组装 Windows 解压目录并返回该目录。"""

    stage = BUILD_ROOT / "stage" / "AQuest"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    run(
        [
            go,
            "build",
            "-trimpath",
            "-ldflags",
            f"-s -w -X main.version={version}",
            "-o",
            str(stage / "AQuest.exe"),
            ".",
        ],
        cwd=DESKTOP_DIR,
    )
    copy_tree(backend_dir, stage / "runtime")
    copy_tree(postgres_dir, stage / "postgres")
    copy_licenses(stage / "licenses")

    readme = (ROOT / "packaging" / "windows" / "README.txt").read_text(encoding="utf-8")
    (stage / "README.txt").write_text(readme.replace("__VERSION__", version), encoding="utf-8")
    run(
        [
            sys.executable,
            str(ROOT / "scripts" / "generate_user_manual.py"),
            "--windows-version",
            version,
            "--output",
            str(stage / "AQuest-平台使用手册.txt"),
        ]
    )
    return stage


def windows_signing_ready() -> bool:
    """判断是否配置了 Windows 代码签名凭据。"""

    pfx_ready = bool(os.environ.get("AQUEST_WINDOWS_CERT_PFX")) and bool(
        os.environ.get("AQUEST_WINDOWS_CERT_PASSWORD")
    )
    return pfx_ready or bool(os.environ.get("AQUEST_WINDOWS_CERT_THUMBPRINT"))


def package_windows(
    stage: Path,
    version: str,
    output_dir: Path,
    *,
    unsigned: bool,
    require_signing: bool,
) -> Path:
    """签名（如已配置）并生成解压即用 zip。"""

    signed = not unsigned and windows_signing_ready()
    if require_signing and not signed:
        raise SystemExit("缺少 Windows 代码签名凭据，无法产出正式发布包")
    if not unsigned and any(os.environ.get(key) for key in WIN_SIGN_ENVS) and not signed:
        raise SystemExit("已配置部分 Windows 签名变量，但缺少完整凭据")

    if signed:
        run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ROOT / "packaging" / "windows" / "sign.ps1"),
                "-Root",
                str(stage),
            ],
            cwd=ROOT,
        )

    if not signed:
        print("提示：未配置 Windows 签名凭据，本次产物为未签名包")
    archive_path = output_dir / f"AQuest-{version}-windows-x64.zip"
    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path.unlink(missing_ok=True)
    with zipfile.ZipFile(
        archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
    ) as zf:
        for path in sorted(stage.rglob("*")):
            if path.is_dir():
                continue
            relative = path.relative_to(stage).as_posix()
            zf.write(path, arcname=f"AQuest/{relative}")
    return archive_path


def configure_output_encoding() -> None:
    """将标准输出与错误流切换为 UTF-8，避免 Windows 控制台默认代码页无法编码中文。"""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            # 流不支持重新配置（例如被重定向到非文本流）时保持原样
            pass


def main() -> None:
    """脚本入口。"""

    configure_output_encoding()
    args = parse_args()
    platform_key = detect_platform()
    version = read_version(args.version)
    print(f"构建 AQuest 桌面端：平台={platform_key}，版本={version}")

    build_frontend(args.skip_frontend)
    backend_dir = build_backend()
    postgres_dir = fetch_postgres(platform_key)
    go = find_go()
    output_dir = args.output_dir.resolve()

    if platform_key == "darwin-arm64":
        app_path = stage_macos(version, go, backend_dir, postgres_dir)
        artifact = package_macos(
            app_path,
            version,
            output_dir,
            unsigned=args.unsigned,
            require_signing=args.require_signing,
        )
    else:
        stage = stage_windows(version, go, backend_dir, postgres_dir)
        artifact = package_windows(
            stage,
            version,
            output_dir,
            unsigned=args.unsigned,
            require_signing=args.require_signing,
        )

    print(f"桌面端产物已生成：{artifact}")


if __name__ == "__main__":
    main()
