# 桌面端打包配置

本目录保存桌面端（macOS dmg / Windows 解压即用 zip）的打包配置。

## 组成

- `aquest-backend.spec`：PyInstaller onedir 配置，把 `aquest-backend` 打成单可执行文件（含 `serve` / `worker` / `init-db` 子命令）。
- `backend_entry.py`：冻结可执行文件入口，负责调用 `multiprocessing.freeze_support()`。
- `requirements-build.txt`：构建期工具版本（PyInstaller）。
- `postgres-binaries.lock`：嵌入式 PostgreSQL 19 的版本、来源与 SHA-256。
- `fetch_postgres.py`：下载并解压 PostgreSQL 二进制（`--repo` / `AQEST_MAVEN_REPO` 可切换 Maven 镜像）。
- `licenses/`：随包分发的第三方许可证。

## 构建

在目标平台（macOS arm64 或 Windows x64）上执行：

```bash
python -m pip install -r packaging/desktop/requirements-build.txt
python scripts/build_desktop.py
```

产物输出到 `dist/desktop/`：

- macOS：`AQuest-<version>-macos-arm64.dmg`
- Windows：`AQuest-<version>-windows-x64.zip`

正式发布需要配置签名凭据；没有凭据时默认产出带 `-unsigned` 后缀的包（macOS 会做 ad-hoc 签名以便本机运行）：

```bash
python scripts/build_desktop.py --require-signing
```

## 签名环境变量

macOS：

- `AQUEST_SIGN_IDENTITY`：Developer ID Application 证书名称
- 公证凭据：`AQUEST_NOTARY_PROFILE`，或 `AQUEST_APPLE_ID` + `AQUEST_APPLE_TEAM_ID` + `AQUEST_APPLE_APP_PASSWORD`

Windows：

- `AQUEST_WINDOWS_CERT_PFX` + `AQUEST_WINDOWS_CERT_PASSWORD`，或 `AQUEST_WINDOWS_CERT_THUMBPRINT`
- 可选 `AQUEST_TIMESTAMP_URL`

## 注意

- PostgreSQL 固定与 Docker Compose 一致的 19.x 大版本；跨大版本升级数据目录需要单独迁移，启动器会拒绝直接启动。
- `desktop/webdist/dist` 是构建时复制的前端产物，不要提交真实内容，只保留 `.gitkeep` 占位。
- 后端运行时只走 PostgreSQL，schema 由 `aquest.market_data.postgres_schema` 幂等初始化。
- macOS dmg 的拖拽背景图位于 `packaging/macos/dmg-background.png`，卷图标复用 `AQuest.app/Contents/Resources/AQuest.icns`；`packaging/macos/sign_and_notarize.sh` 会写入 `.background/background.png`、`.VolumeIcon.icns` 与 Finder 布局 `.DS_Store`。无 GUI 的 CI 环境如果 Finder 自动化失败会跳过布局，但仍生成带背景与卷图标的 dmg。
