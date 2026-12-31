# 桌面端分发（macOS dmg / Windows 解压即用 zip）

桌面端面向不想安装 Docker、Python、Node 或 PostgreSQL 的最终用户：下载一个包，解压/打开后双击即可运行，数据保存在用户目录。

## 产物

| 平台 | 产物 | 使用方式 |
|---|---|---|
| macOS（arm64） | `AQuest-<version>-macos-arm64.dmg` | 打开 dmg，把 `AQuest.app` 拖入「应用程序」，双击启动 |
| Windows（x64） | `AQuest-<version>-windows-x64.zip` | 解压到任意可写目录，双击 `AQuest/AQuest.exe` |

macOS dmg 使用品牌图标作为卷图标与 dmg 文件图标（与 `assets/branding/aquest-mark.png` 一致），并配置了 Finder 拖拽引导界面（品牌背景图、箭头提示与固定的图标位置），背景素材位于 `packaging/macos/dmg-background.png`。macOS 版以菜单栏应用方式运行，启动后不在程序坞显示图标，通过顶部菜单栏的 AQuest 图标打开页面、查看数据或日志目录以及退出。

- Windows 没有安装程序，不写注册表，不需要管理员权限；升级时退出应用后替换解压目录即可。解压目录与数据目录应尽量使用纯英文路径（如 `D:\AQuest`、`D:\AQuestData`），避免内嵌 PostgreSQL 在无法转换为 8.3 短路径时因中文路径启动失败；可通过 `AQEST_DATA_DIR` 或 `--data-dir` 指定纯英文数据目录。
- 未配置签名凭据时产物为未签名包；macOS 仅做 ad-hoc 签名，不能通过 Gatekeeper，Windows 可能出现 SmartScreen 提示。正式发布必须配置签名凭据。

安装并启动 AQuest 后，打开「使用手册」页，点击「下载完整手册（TXT）」即可保存文档。

## 运行结构

```text
浏览器 http://127.0.0.1:<web_port>/market-data
  └─ Go 启动器（静态前端 + /api、/healthz、/readyz 反代）
       ├─ aquest-backend serve  127.0.0.1:<api_port>
       ├─ aquest-backend worker
       └─ 内嵌 PostgreSQL 19    127.0.0.1:<postgres_port>
```

- 默认端口：前端 `5173`、后端 `8123`、PostgreSQL `55432`。启动时若配置端口被占用，会自动选择可用端口并写入 `config.json`。
- 服务只监听 `127.0.0.1`，不向局域网或公网开放。
- 托盘菜单提供「打开 AQuest」「打开数据目录」「打开日志目录」「退出 AQuest」。

## 数据目录

- macOS：`~/Library/Application Support/Aquest/`
- Windows：`%ProgramData%\AQuest\`（默认使用纯英文路径，避免中文用户名导致路径编码问题；旧版 `%LOCALAPPDATA%\Aquest` 退出旧版后，首次启动新版会自动迁移并保留旧目录）
- 可用环境变量 `AQEST_DATA_DIR` 覆盖；启动器也支持 `--data-dir` 参数。

目录内容：

- `config.json`：端口与开关配置
- `postgres-password`：首次运行生成的数据库密码（权限 0600）
- `pgdata/`：PostgreSQL 数据目录
- `logs/`：`launcher.log`、`backend.log`、`worker.log`、`postgres.log`、`init-db.log`
- `strategy-worker-token`：后端与 worker 的认证 token
- `cache/`：numba 等运行期缓存

关闭浏览器不会停止服务。需要彻底退出时使用托盘菜单的「退出 AQuest」，启动器会按 worker → 后端 → PostgreSQL 的顺序停止全部进程。

## 从 Docker Compose 迁移已有数据

此前用 Docker Compose 运行过 AQuest、希望改为直接使用本机安装的 AQuest 时，可以保持 Docker 容器运行，用仓库里的迁移脚本把 Docker 中的 `aquest` 数据库完整覆盖到本地内嵌 PostgreSQL：

1. 通过系统托盘菜单完全退出本地 AQuest，确认本地数据目录没有被占用。
2. 在仓库根目录先查看计划，再执行迁移：

```bash
python3 scripts/migrate_docker_to_local.py --dry-run
python3 scripts/migrate_docker_to_local.py
```

3. 核对输出后输入 `y` 确认（无人值守可加 `--yes`）。脚本会自动定位运行中的 AQuest PostgreSQL 容器、本地数据目录和内嵌 PostgreSQL 二进制；也可以显式指定：

- `--source-container <名称>`：存在多个 PostgreSQL 容器时指定来源容器；
- `--data-dir <路径>`：本地 AQuest 数据目录，默认按 `AQEST_DATA_DIR` 或平台标准目录；
- `--postgres-bin-dir <路径>`：内嵌 PostgreSQL 的 `bin` 目录或根目录，默认自动查找已安装的 AQuest；
- `--source-user` / `--source-db` / `--source-password`：源库连接信息，默认均为 `aquest`。

迁移脚本只依赖 Python 标准库、Docker CLI 与本地已安装的 AQuest：

- 通过 Docker 容器内的 `pg_dump` 流式导出，再由同一镜像的 `pg_restore` 恢复；恢复时临时开放一个本机高端口转发到仅监听 `127.0.0.1` 的本地 PostgreSQL，结束后立即关闭。
- 旧的 `pgdata` 会重命名为 `pgdata.backup-<时间戳>` 保留；迁移失败或中途中断时会自动删除未完成的新目录并恢复旧 `pgdata`，不会破坏原库。
- 恢复后会核对源库与目标库的表数量，并运行本地安装的 `aquest-backend init-db` 校验表结构。日志位于数据目录的 `logs/migrate-*.log`。

迁移完成后启动本地 AQuest 检查数据；确认无误后再手动删除 `pgdata.backup-*` 释放空间，并可停止 Docker 部署（`docker compose down`，不要加 `-v`，否则会删除 Docker 数据卷）。迁移期间磁盘需要同时容纳旧 `pgdata` 备份与新恢复库；建议本地 AQuest 与 Docker 镜像保持同一版本，避免表结构差异导致 `init-db` 校验失败并回滚。

## 更新与卸载

- 更新：退出 AQuest 后替换程序目录（macOS 替换 `AQuest.app`，Windows 覆盖解压目录），用户数据目录保持不变。
- 卸载：删除程序目录即可；如需清理数据，再删除上述用户数据目录。
- PostgreSQL 固定与 Docker Compose 一致的 19.x 大版本；跨大版本升级需要单独迁移数据目录，启动器检测到版本不一致会拒绝启动并提示备份迁移。

## 本地构建

需要在目标平台上分别构建，不能交叉编译 PyInstaller 后端与 PostgreSQL 二进制。

```bash
python -m pip install --require-hashes -r requirements.txt
python -m pip install -r packaging/desktop/requirements-build.txt
python scripts/build_desktop.py --output-dir dist/desktop
```

- `--skip-frontend`：复用现有的 `web-ui/dist`。
- `--unsigned`：强制产出未签名包。
- `--require-signing`：缺少签名凭据时直接失败（发布流水线使用）。
- 前端产物会复制到 `desktop/webdist/dist` 并由 Go 启动器嵌入；该目录的真实内容不提交。
- 后端使用 PyInstaller onedir 打包，运行时只走 PostgreSQL；PostgreSQL 二进制由 `packaging/desktop/fetch_postgres.py` 按 `postgres-binaries.lock` 下载并校验 SHA-256。

### 签名环境变量

macOS：

- `AQUEST_SIGN_IDENTITY`：Developer ID Application 证书名称
- 公证凭据：`AQUEST_NOTARY_PROFILE`，或 `AQUEST_APPLE_ID` + `AQUEST_APPLE_TEAM_ID` + `AQUEST_APPLE_APP_PASSWORD`

Windows：

- `AQUEST_WINDOWS_CERT_PFX` + `AQUEST_WINDOWS_CERT_PASSWORD`，或 `AQUEST_WINDOWS_CERT_THUMBPRINT`
- 可选 `AQUEST_TIMESTAMP_URL`

GitHub Actions 见 `.github/workflows/desktop.yml`，推送 `v*` 标签或手动触发时构建并上传到 Release。更详细的打包目录说明见 `packaging/desktop/README.md`。

## 已知限制

- 第一版使用系统浏览器，不提供 Tauri/Electron 原生窗口。
- 第一版只构建 macOS arm64 与 Windows x64。
- 不支持局域网/公网共享，也不提供登录鉴权。
- 内嵌 PostgreSQL 包只带服务端二进制，业务库 `aquest` 在首次初始化时通过单用户模式创建，不依赖 `psql`/`createdb`。
