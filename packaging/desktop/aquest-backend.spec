# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir 配置：把 FastAPI 后端与策略 worker 打成一个可执行文件。

输出目录包含 ``aquest-backend``（Windows 为 ``aquest-backend.exe``）与 ``_internal``，
由 ``scripts/build_desktop.py`` 复制到安装包的 ``runtime/`` 目录。使用 onedir 而不是
onefile：避免每次启动解压数百 MB 依赖，也减少杀毒软件误报。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parents[1]

# 运行期强制走 PostgreSQL，不打包 DuckDB；SQL 文件被 Postgres 初始化逻辑按包路径读取。
datas = collect_data_files("aquest", includes=["**/*.sql"])
binaries = []

# 这些依赖带有数据文件或动态库，显式收集避免 PyInstaller 的自动分析漏掉。
for package in ("numba", "llvmlite", "lightgbm", "baostock"):
    if importlib.util.find_spec(package) is None:
        continue
    datas += collect_data_files(package)
    binaries += collect_dynamic_libs(package)

hiddenimports = collect_submodules("aquest") + [
    "scripts.init_postgres_runtime",
    "scripts.export_postgres_market",
    "scripts.export_postgres_tracking",
    "scripts.postgres_history_schema",
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]
# scipy 1.18 用 __import__(__package__ + ".fft") 动态加载 fft 子模块，PyInstaller 自带
# 的 scipy hook 仍按旧路径收集；显式收集 _external 下的子模块避免运行期缺包。
hiddenimports += collect_submodules("scipy._external", on_error="ignore")

analysis = Analysis(
    [str(ROOT / "packaging" / "desktop" / "backend_entry.py")],
    pathex=[str(ROOT), str(ROOT / "scripts")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    excludes=[
        "duckdb",
        "tkinter",
        "pytest",
        "coverage",
        "mypy",
        "ruff",
        "IPython",
        "matplotlib",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
    ],
    noarchive=False,
)

pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="aquest-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

collect = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="aquest-backend",
)
