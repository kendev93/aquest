# 桌面端分发（macOS dmg / Windows 解压即用 zip）

桌面端面向不想安装 Docker、Python、Node 或 PostgreSQL 的最终用户：下载一个包，解压/打开后双击即可运行，数据保存在用户目录。

## 产物

| 平台 | 产物 | 使用方式 |
|---|---|---|
| macOS（arm64） | `AQuest-<version>-macos-arm64.dmg` | 打开 dmg，把 `AQuest.app` 拖入「应用程序」，双击启动 |
| Windows（x64） | `AQuest-<version>-windows-x64.zip` | 解压到任意可写目录，双击 `AQuest/AQuest.exe` |

macOS dmg 使用品牌图标作为卷图标与 dmg 文件图标（与 `assets/branding/aquest-mark.png` 一致），并配置了 Finder 拖拽引导界面（品牌背景图、箭头提示与固定的图标位置），背景素材位于 `packaging/macos/dmg-background.png`。

- Windows 没有安装程序，不写注册表，不需要管理员权限；升级时退出应用后替换解压目录即可。
- 未配置签名凭据时产物带 `-unsigned` 后缀；macOS 仅做 ad-hoc 签名，不能通过 Gatekeeper，Windows 可能出现 SmartScreen 提示。正式发布必须配置签名凭据。

## 运行结构

```text
浏览器 http://127.0.0.1:<web_port>/aquest
  └─ Go 启动器（静态前端 + /api、/healthz、/readyz 反代）
       ├─ aquest-backend serve  127.0.0.1:<api_port>
       ├─ aquest-backend worker
       └─ 内嵌 PostgreSQL 19    127.0.0.1:<postgres_port>
```

- 默认端口：前端 `5173`、后端 `8123`、PostgreSQL `55432`。首次运行若默认端口被占用，会自动选择可用端口并写入 `config.json`。
- 服务只监听 `127.0.0.1`，不向局域网或公网开放。
- 托盘菜单提供「打开 AQuest」「打开数据目录」「打开日志目录」「退出 AQuest」。

## 数据目录

- macOS：`~/Library/Application Support/Aquest/`
- Windows：`%LOCALAPPDATA%\Aquest\`
- 可用环境变量 `AQEST_DATA_DIR` 覆盖；启动器也支持 `--data-dir` 参数。

目录内容：

- `config.json`：端口与开关配置
- `postgres-password`：首次运行生成的数据库密码（权限 0600）
- `pgdata/`：PostgreSQL 数据目录
- `logs/`：`launcher.log`、`backend.log`、`worker.log`、`postgres.log`、`init-db.log`
- `strategy-worker-token`：后端与 worker 的认证 token
- `cache/`：numba 等运行期缓存

关闭浏览器不会停止服务。需要彻底退出时使用托盘菜单的「退出 AQuest」，启动器会按 worker → 后端 → PostgreSQL 的顺序停止全部进程。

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
- 后端使用 PyInstaller onedir 打包（排除 DuckDB，运行时只走 PostgreSQL）；PostgreSQL 二进制由 `packaging/desktop/fetch_postgres.py` 按 `postgres-binaries.lock` 下载并校验 SHA-256。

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
