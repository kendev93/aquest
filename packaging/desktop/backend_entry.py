"""PyInstaller 打包后端的入口脚本。

冻结后的可执行文件支持 ``serve`` / ``worker`` / ``init-db`` 等子命令，
由桌面启动器按需拉起。Windows 下的 spawn 进程池会在入口处重新执行本文件，
因此必须在导入业务模块之前调用 ``multiprocessing.freeze_support()``。
"""

from __future__ import annotations

import multiprocessing


def main() -> None:
    """冻结可执行文件的入口：先处理 spawn 子进程参数，再进入统一 CLI。"""

    multiprocessing.freeze_support()
    # 桌面包的市场目录依赖此模块，启动验收应能发现打包漏收。
    import baostock  # noqa: F401

    from aquest.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
