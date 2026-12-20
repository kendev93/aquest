"""PyInstaller 打包后端的入口脚本。

冻结后的可执行文件支持 ``serve`` / ``worker`` / ``init-db`` 等子命令，
由桌面启动器按需拉起。Windows 下的 spawn 进程池会在入口处重新执行本文件，
因此必须在导入业务模块之前调用 ``multiprocessing.freeze_support()``。
"""

from __future__ import annotations

import multiprocessing
import sys


def main() -> None:
    """冻结可执行文件的入口：先处理 spawn 子进程参数，再进入统一 CLI。"""

    # 冻结解释器可能忽略 PYTHONIOENCODING，直接配置重定向后的日志流。
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    multiprocessing.freeze_support()
    # 桌面包的市场目录依赖此模块，启动验收应能发现打包漏收。
    import baostock  # noqa: F401

    if sys.argv[1:] == ["--check-online-market"]:
        from datetime import date

        from aquest.adapters.baostock_catalog import fetch_all_securities
        from aquest.adapters.online_market_sync import OnlineMarketSync

        if fetch_all_securities(trade_date=date(2025, 11, 7), timeout=45).empty:
            raise SystemExit("桌面行情验收未下载到证券目录")

        frame = OnlineMarketSync().fetch_daily_bars(
            "600000",
            market="SH",
            start_date=date(2025, 11, 3),
            end_date=date(2025, 11, 7),
            timeout=10,
        )
        if frame.empty:
            raise SystemExit("桌面行情验收未下载到日线")
        return

    from aquest.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
