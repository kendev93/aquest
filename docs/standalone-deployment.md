# 独立分发部署（Docker）

面向最终用户的部署方式：用户拉镜像、起容器，容器自己同步行情，不需要本机装过任何外部行情软件。

项目只有这一种形态。历史上曾经支持的"读取外部共享行情库"模式已随 4 个模块一并移除，
默认部署在独立的 PostgreSQL 容器中保存行情和业务记录。

## 快速开始

```bash
export AQUEST_IMAGE=<你的镜像标签>
sh scripts/start.sh
```

`scripts/start.sh` 是日常入口，默认带 `--build`——改完代码直接跑它就会重建镜像：

| 命令 | 作用 |
|---|---|
| `sh scripts/start.sh` | 重建镜像并启动 |
| `sh scripts/start.sh --build-only` | 只构建，不启动 |
| `sh scripts/start.sh --no-build` | 不重建，直接启动 |

它会先跑 `docker compose config --quiet` 预校验再动手；`DATA_DIR` 无论来自环境变量还是
`.env` 都会被识别，并自动叠加绑定挂载覆盖文件。

不用脚本也行，等价命令是 `docker compose up --build -d`。

> ⚠️ 直接敲 `docker compose up -d` **不会**重建已有镜像。代码改了却忘记 `--build`，
> 容器会静默继续跑旧镜像——这是从旧启动脚本迁过来最容易踩的坑。

### 构建时拉不到 Python 依赖

镜像里唯一需要联网装包的是 `pip install --require-hashes -r requirements.txt`。不开代理时
国内直连 pypi.org 常在 TLS 上被掐断，构建会报：

```text
SSLError(SSLEOFError ... /simple/alembic/)
ERROR: No matching distribution found for alembic==1.20.1
```

把这一步的源换成镜像站即可，一行就行（值走 `.env` 里的 `PIP_INDEX_URL` 也一样）：

```bash
PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ sh scripts/start.sh
```

换源不放松校验：`--require-hashes` 会逐文件比对锁文件里的 sha256，镜像站只是另一条传输
通道，文件内容对不上就装不上。不设 `PIP_INDEX_URL` 时默认仍是官方 PyPI，CI 不受影响。
注意它只在构建期生效，不会写进运行中的容器；换了源会让 pip 那一层缓存失效、重装一次依赖。

打开 `http://127.0.0.1:${WEB_PORT:-5173}`。首次进入后触发一次全市场同步，行情会存进数据卷。

## 数据放在哪里

默认是一个 Docker 命名卷 `aquest_aquest-data`，挂到容器的 `/data/market`。

**为什么默认不用绑定挂载**：绑定挂载要求宿主目录允许容器内的 `appuser`(uid 10001) 写入。
在 Docker Desktop（macOS/Windows）上 uid 映射宽松所以没事，但换到 Linux、群晖、NAS
就会出现 `PermissionError`——那正是做 Docker 分发想躲开的问题。命名卷由 Docker 管理属主，
不存在这一层。

想知道数据实际落在宿主机的哪个路径：

```bash
docker volume inspect aquest_aquest-data
```

## 备份与恢复

行情和指标缓存可以从数据源重新同步/重算，**用户的研究成果不能**。所以应用自带备份只导出后者：
回测历史、条件研究、策略发现、选股历史、策略池与模拟盘状态。

一份完整安装里，这些资产只有几十 MB，而数据库本身可能上 GB——比例悬殊。
完整数据库备份请使用下方 PostgreSQL 备份流程。

### 网页界面

`GET /api/v1/data-transfer/export` 下载一个 zip，`POST /api/v1/data-transfer/import` 上传合并。

### 命令行

```bash
# 导出（默认写到当前目录，或用 -o 指定文件/目录）
docker compose -f docker-compose.yml exec backend \
  python -m aquest export -o /data/market

# 导出的文件在数据卷里，拷出来：
docker compose -f docker-compose.yml cp \
  backend:/data/market/aquest-backup-<时间戳>.zip .

# 查看备份里有什么
python -m aquest manifest aquest-backup-<时间戳>.zip

# 导入（合并，已存在的记录跳过，不会覆盖或删除任何东西）
docker compose -f docker-compose.yml cp \
  aquest-backup-<时间戳>.zip backend:/tmp/
docker compose -f docker-compose.yml exec backend \
  python -m aquest import /tmp/aquest-backup-<时间戳>.zip
```

导入是**幂等合并**：同一份备份导入两次，第二次全部记为 skipped。

## PostgreSQL 备份

完整备份涵盖行情、历史、策略状态和模拟盘。导出到 PostgreSQL 数据卷之外：

```bash
docker compose exec -T postgres pg_dump -U aquest -d aquest -Fc > aquest.dump
```

将备份恢复到独立实例后核对行情和业务表。应用数据卷和数据库凭据卷也应保留，以延续部署配置。

如果准备改用本地安装的桌面端 AQuest，可保持容器运行并直接执行 `python3 scripts/migrate_docker_to_local.py`，把 Docker 中的 `aquest` 数据库覆盖迁移到本地内嵌 PostgreSQL（自动保留旧 `pgdata` 备份，失败会回滚），详见 [桌面端分发](desktop-distribution.md#从-docker-compose-迁移已有数据)。确认本地数据无误后再停止 Docker。

## 换成自己管理的目录

想让数据落在一个能直接看到、直接备份的宿主目录，叠加覆盖文件：

```bash
sudo mkdir -p /srv/aquest
sudo chown 10001:10001 /srv/aquest     # ← 必须，否则容器起不来

DATA_DIR=/srv/aquest docker compose \
  -f docker-compose.yml \
  -f docker-compose.bind.yml up -d
```

覆盖文件只改变卷的落盘位置，服务定义不动。**属主必须自己改**：绑定挂载时 Docker 不会
把镜像里的目录属主带过来。

## 升级

```bash
docker compose -f docker-compose.yml pull
docker compose -f docker-compose.yml up -d
```

命名卷在容器重建时保持不变，行情和研究记录都会留着。

> ⚠️ `docker compose down -v`、`docker volume prune`、以及 Docker Desktop 的
> Reset 都会**静默删除命名卷**。在跑这些命令之前先导出一份备份。

## 相关环境变量

首次配置：`cp .env.example .env` 后按需修改；Compose 会自动读取同目录的 `.env`，下表变量直接改值即可，`docker compose up -d` 重建后生效。

| 变量 | 默认 | 说明 |
|---|---|---|
| `AQUEST_IMAGE` | 必填 | 后端与 worker 的镜像标签 |
| `WEB_PORT` | `5173` | 前端端口（绑定 127.0.0.1） |
| `API_PORT` | `8123` | 后端端口（绑定 127.0.0.1） |
| `AQUEST_AUTO_SYNC_ENABLED` | `1` | 启动后自动同步在线行情 |
| `AQUEST_POOL_RESEARCH_ENABLED` | `1` | 跟随自动同步启动到期策略的自动增量研究；设 `0` 单独关闭，手动增量不受影响 |
| `AQUEST_DISCOVERY_WORKERS` | `1` | 默认仅 1 个评估进程，降低 CPU 压力；设置 `auto` 可按可见 CPU 和内存分配 |
| `AQUEST_STRATEGY_POOL_MAX_WORKERS` | `1` | 默认同时研究 1 只；设置正整数或 `auto` 可增加股票并发，评估进程仍受共享预算限制 |
| `OPENBLAS_NUM_THREADS` 等 | `1` | BLAS/OpenMP 线程池上限（另有 `OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`NUMEXPR_MAX_THREADS`）；worker 进程内已默认压到 1，个别负载想放开时显式覆盖 |
| `AQUEST_DISCOVERY_MEMORY_BUDGET_MB` | `auto` | 内存预算 |
| `STRATEGY_WORKER_MEMORY_LIMIT` | 无 | 容器内存上限，如 `6g` |
| `DATA_DIR` | 无 | 仅在叠加绑定挂载覆盖文件时需要 |

BLAS 四变量默认把策略 worker 的「隐形并行」（BLAS/OpenMP 线程池）压到单线程：
单个 worker 不再占满整机 CPU。想让全市场研究提速，应在此基础上调大
`AQUEST_STRATEGY_POOL_MAX_WORKERS` 与 `AQUEST_DISCOVERY_WORKERS`——先压隐形并行、
再放真实并发，顺序不能反。


### 策略池详情与跟踪升级

本次升级新增 `pool_tracking_versions` 表，不改写 OHLC 行情，不改变原策略追踪的空仓上线方式。跟踪账户的曲线、成交和检查点压缩保存；详情分页读取，列表只返回摘要。

已有策略在首次初始化时记录实际上线时间，不沿用历史 `updated_at`。普通重跑相同规则不重置版本；清空重建会归档旧跟踪轮次。承接创建前持仓时，创建至今收益从原买入执行前的账户净值计算，上线后收益单独展示。

回放语义升级会在下一次计划或手动跟踪时重建旧账户检查点；启动时保留策略版本、创建时间和实际上线日期，不会立即重放账户历史。

部署需同步更新后端、前端和策略 worker。新增跟踪消费通道与寻优共享计算预算；旧 worker 不支持新操作。后台自动跟踪默认开启，可用 `AQUEST_POOL_TRACKING_ENABLED=0` 暂停自动提交，手动刷新仍可使用。迁移为新增表，升级前可按原有流程备份数据卷，无须自动复制整个行情库。

## 行情数据源与可选依赖

行情按用途分两层取源（选型实测见 `docs/archive/datasource-survey-2026-09-20.md`）：

- **日线**：腾讯日 K 为主源，东方财富作为容错备用。两者都免费、无需密钥。
- **证券目录**：baostock 的 `query_all_stock`（可选依赖，见下），东方财富目录接口兜底。

同步会先检查本地覆盖范围，自动跳过完整区间并补齐缺失区间。在线通道覆盖沪深主板、科创板、创业板。

### 证券目录依赖（`catalog`）

东方财富的 `clist` 目录接口已被封禁，全市场标的发现现在主要靠 baostock。它放在可选依赖 `catalog` 里：

```bash
python -m pip install -e ".[dev,catalog]"
```

没装也能正常启动，只是目录会退回东方财富——**而那个接口目前是封禁状态，所以表现是「同步成功但拿不到新标的」**，日志里会有明确告警。Docker 镜像已默认安装。

## 页面设置

登录后进入「设置」页（`/settings`），可以用中文调整自动行情同步、后台自动任务、策略池重研周期、研究并发与内存预算、快速回测和版本检查等业务运行参数；每项会标明当前值来自默认值、环境变量还是页面设置。保存后立即对后续调度与任务生效，正在运行的任务不受影响；若某项需要重启服务，页面会明确列出提示。

页面设置保存在数据目录的 `settings.json`（后端与 strategy-worker 共享同一卷），优先级为：页面设置 > 环境变量 > 默认值。数据库连接、端口、数据目录、镜像和 worker 密钥等部署参数仍在 `.env` 或桌面配置中管理。

## 清理历史库里的非股票数据

代码层面已经不再接受 ETF/基金、指数、债券和 B 股，但**升级前同步进来的旧数据还留在库里**。用下面这个脚本清掉（默认只体检，不会改数据；建议先停 backend 避免并发写入）：

```bash
docker compose stop backend
scripts/container_python.sh scripts/prune_non_stock_data.py            # 先看会删什么
scripts/container_python.sh scripts/prune_non_stock_data.py --apply --yes
docker compose start backend
```

指标缓存是可重建的派生数据，会连同被删标的的缓存行一起清掉。删除前如需保留数据，请先按「PostgreSQL 备份」导出整库。

### 榜单模拟盘数据

升级时会保留模拟盘状态和精简信号归档。完整迁移及 PostgreSQL 整库备份覆盖这些表。

新版全市场跟踪扫描完成后会生成可回放的精简榜单。启动时也会尝试补录仍有完整结果的旧信号，
并保留原完成时间。完全没有排序字段的旧版扫描只补录原始榜单顺序，只能按「默认顺序」回放；
年化、夏普、胜率和盈亏比等指标榜单只开放有对应归档指标的交易日。旧记录没有当日关注名单时
保留原信号顺序。模拟盘按已归档的收盘信号和下一交易日
已完成日线的开盘价推进，不会自动开启原本关闭的策略池信号调度。缺失完整信号会等待补齐；
历史信号补齐后按信号所属交易日推进，使用下一交易日开盘价模拟成交。交易使用现有费用与整手规则，缺少开盘报价
时不会成交；和现有回测一样，不模拟盘口、涨跌停排队或成交量冲击。
