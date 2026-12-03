# 独立分发部署（Docker）

面向最终用户的部署方式：用户拉镜像、起容器，容器自己同步行情，不需要本机装过任何外部行情软件。

项目只有这一种形态。历史上曾经支持的"读取外部共享行情库"模式已随 4 个模块一并移除，
数据边界因此变得很窄：**本机 DuckDB 是唯一的行情事实源**。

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

信号日期列表升级会在后端启动时为 `strategy_jobs` 添加并补齐结果存在标记，保留原有任务和结果。首次启动需要检查历史结果是否存在，旧库较大时可能延长启动。该迁移不自动生成整库备份，升级前可按下述流程备份状态库（未拆库时备份行情库）。

特别关注升级采用新增表，原关注表直接作为默认分组，原有顺序和名单无需复制；自建分组与成员关系也包含在用户资产备份中。升级前建议按下述流程导出用户资产或备份行情库与状态库。导入时同名分组会合并，若合并后某组超过 100 只则拒绝导入，请先整理分组。

行情和指标缓存可以从数据源重新同步/重算，**用户的研究成果不能**。所以备份只导出后者：
回测历史、条件研究、策略发现、选股历史。

一份完整安装里，这些资产大约 **13 MB**，而数据库本身约 **4 GB**——比例约 1:300。
把两者放在同一个文件里、靠整库拷贝来保护资产，代价过高。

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

## 磁盘占用

数据库会随行情和缓存增长（全市场日线约 4 GB 量级）。默认配置**不保留整库备份**：
`AQUEST_DB_BACKUP_RETENTION_DAYS=0` 表示压缩期间临时留一份用于回滚，成功后立即删除。

要保留几天就设成天数，但注意**每份备份都和数据卷一样大**：

```bash
AQUEST_DB_BACKUP_RETENTION_DAYS=3 docker compose -f docker-compose.yml up -d
```

压缩用的是硬链接而不是整库拷贝，所以压缩期间的峰值是两份库大小而不是三份。

### 启动时正在压缩，不是起不来

全库压缩跑在**绑定端口之前**（交换数据文件必须在还没有读取者的时候做），所以这段时间里
`/healthz` 只会拿到 502，`docker compose ps` 显示 `health: starting`，而 `docker compose up`
可能在等待超时后报 `dependency backend failed to start`——**容器里的进程仍在正常干活，别
`stop` 也别 `down`**。中途杀掉这一轮的写入全部作废（下次启动会清掉那份 `.compact` 临时文件并
记一次 `recovered`），而碎片条件没变，回来还得照样重压一次。

一次压缩要多久取决于卷的写入速度：本轮实测（4.69GB 压到 3.06GB）约 6 分钟，共享卷被宿主
负载拖慢时可达几十分钟，所以健康检查的宽限期给了 60 分钟。判断它确实在干活而不是死等：

```bash
docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}'   # CPU 打满、内存上涨
docker exec aquest-backend-1 ls -l /data/market                            # 有 market.compact-*.duckdb
docker logs --tail 20 aquest-backend-1                                     # 还停在 Waiting for application startup.
```

别用临时文件的大小估算进度：DuckDB 的写入先落在缓冲里，文件大小会长时间不动。

等应用日志出现 `Uvicorn running on http://0.0.0.0:8123` 并且 `docker compose ps` 转为
`(healthy)`，再执行一次 `docker compose up -d`，被 `depends_on: service_healthy` 挡住的
worker 才会起来。触发条件：文件不小于 512MB 且空块比例达到 20%（首次压缩），或自上次压缩
以来体积增长 50%。删掉大批行情再重下（行情页的「一键修复」「删除并重下全部历史」）最容易
把空块比例顶过那条线。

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
| `AQUEST_DB_BACKUP_RETENTION_DAYS` | `0` | 整库备份保留天数，0 表示不保留 |
| `AQUEST_AUTO_SYNC_ENABLED` | `1` | 启动后自动同步在线行情 |
| `AQUEST_POOL_RESEARCH_ENABLED` | `1` | 跟随自动同步启动到期策略的自动增量研究；设 `0` 单独关闭，手动增量不受影响 |
| `AQUEST_DISCOVERY_WORKERS` | `1` | 默认仅 1 个评估进程，降低 CPU 压力；设置 `auto` 可按可见 CPU 和内存分配 |
| `AQUEST_STRATEGY_POOL_MAX_WORKERS` | `1` | 默认同时研究 1 只；设置正整数或 `auto` 可增加股票并发，评估进程仍受共享预算限制 |
| `AQUEST_DUCKDB_THREADS` | `1` | DuckDB 查询线程数，仅注入策略 worker；研究查询都是单标的小查询，默认 1 把 CPU 让给股票并发，设 `0` 恢复 DuckDB 默认 |
| `OPENBLAS_NUM_THREADS` 等 | `1` | BLAS/OpenMP 线程池上限（另有 `OMP_NUM_THREADS`/`MKL_NUM_THREADS`/`NUMEXPR_MAX_THREADS`）；worker 进程内已默认压到 1，个别负载想放开时显式覆盖 |
| `AQUEST_DISCOVERY_MEMORY_BUDGET_MB` | `auto` | 内存预算 |
| `STRATEGY_WORKER_MEMORY_LIMIT` | 无 | 容器内存上限，如 `6g` |
| `DATA_DIR` | 无 | 仅在叠加绑定挂载覆盖文件时需要 |

`AQUEST_DUCKDB_THREADS` 与 BLAS 四变量默认把策略 worker 的「隐形并行」（DuckDB
查询线程与 BLAS 线程池）压到单线程：单个 worker 不再占满整机 CPU。想让全市场
研究提速，应在此基础上调大 `AQUEST_STRATEGY_POOL_MAX_WORKERS` 与
`AQUEST_DISCOVERY_WORKERS`——先压隐形并行、再放真实并发，顺序不能反。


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

## 导入通达信本地日线（可选）

容器自带行情同步能力，不依赖任何外部行情软件；这一节只在你想用通达信已下载的日线做覆盖或补全时才需要。

在通达信里执行「盘后数据下载」下载日线，然后把 vipdoc 目录挂进容器：

```bash
TDX_VIPDOC_PATH=/你的/通达信/vipdoc docker compose \
  -f docker-compose.yml -f docker-compose.tdx.yml up -d
docker compose build backend && docker compose \
  -f docker-compose.yml -f docker-compose.tdx.yml up -d
```

也可以只挂上级目录 `TDX_HOST_ROOT=...`（挂到容器内 `/host`），之后在页面上填 `/host` 下的任意子路径即可。后端跑在容器里，只能看到已挂载的路径，直接填电脑上的原始目录是找不到的。

之后在「本地行情」页（`/market-data`）点「自动检测」，找到的目录会自动填入；导入按同一只股票同一天覆盖库里已有的行情，目录里没有的日期保持原样。

## 清理历史库里的非股票数据

代码层面已经不再接受 ETF/基金、指数、债券和 B 股，但**升级前同步进来的旧数据还留在库里**。用下面这个脚本清掉（默认只体检，不会改数据；必须先停 backend，DuckDB 是单写者）：

```bash
docker compose stop backend
scripts/container_python.sh scripts/prune_non_stock_data.py            # 先看会删什么
scripts/container_python.sh scripts/prune_non_stock_data.py --apply --yes
docker compose start backend
```

删除前会在库文件旁边写一份 `market.duckdb.prune-backup-<时间戳>`，确认无误后自己删掉备份即可（脚本不会自动清理）。指标缓存是可重建的派生数据，会连同被删标的的缓存行一起清掉。

### 榜单模拟盘数据

升级时会创建模拟盘状态表和精简信号归档表，不改写原有策略或交易数据。拆库部署请将
`state.duckdb` 和行情库一并备份，单库部署只需备份行情库。既有用户资产导出不包含模拟盘账本。

新版全市场跟踪扫描完成后会生成可回放的精简榜单。启动时也会尝试补录仍有完整结果的旧信号，
并保留原完成时间。完全没有排序字段的旧版扫描只补录原始榜单顺序，只能按「默认顺序」回放；
年化、夏普、胜率和盈亏比等指标榜单只开放有对应归档指标的交易日。旧记录没有当日关注名单时
保留原信号顺序。模拟盘按已归档的收盘信号和下一交易日
已完成日线的开盘价推进，不会自动开启原本关闭的策略池信号调度。缺失完整信号会等待补齐；
开盘后生成的历史信号不用于模拟已经过去的开盘。交易使用现有费用与整手规则，缺少开盘报价
时不会成交；和现有回测一样，不模拟盘口、涨跌停排队或成交量冲击。

## PostgreSQL 迁移演练

迁移演练使用独立的 Compose 项目和命名卷。数据库容器没有网络，演练命令通过
`docker compose exec` 调用容器内的 `psql`。输入使用已离线备份的状态库副本。

```bash
docker compose -f scripts/postgres-rehearsal.compose.yml up -d --wait
set -o pipefail
.venv/bin/python scripts/export_postgres_tracking.py /path/to/offline/state.duckdb \
  | docker compose -f scripts/postgres-rehearsal.compose.yml exec -T postgres \
      psql -X -U postgres -d aquest_rehearsal
```

导入在单事务中创建完整的九张状态表，包括策略任务、策略池条目、自选分组、研究设置、跟踪版本、
榜单信号和模拟盘。提交前校验各表的源与目标行数。请使用尚未创建这些表的演练库。
建议为每次独立演练使用不同的 Compose 项目名，并对所有 Compose 命令指定相同的 `-p` 值。
运行中的任务状态按源库原样导入，演练容器只用于数据对照。正式切换应先确认允许停止在途任务。

### 切换策略状态库

`docker-compose.postgres.yml` 是正式编排的可选叠加文件。它使用 PostgreSQL 19.0 和独立
命名卷，数据库通过容器内网络访问。基础编排继续使用 DuckDB。这个阶段切换范围是状态库
九张表，行情及指标缓存仍由现有存储管理。

镜像需包含 PostgreSQL 运行时。已有部署确认允许停机后，从项目目录执行一次：

```bash
./scripts/switch_postgres.sh
```

脚本生成本机 `.env.postgres`，启动 PostgreSQL，停止旧应用的写入，备份并导入已有状态。
新安装会初始化空状态库。脚本在导入成功后启动应用并检查就绪；重复执行时会跳过已完成的导入。
备份目录默认在用户目录，也可通过 `AQUEST_POSTGRES_BACKUP_DIR` 指定已存在的目录。
如果导入失败，应用保持停止，原 DuckDB 数据及离线备份均可用于恢复。

后续启动或更新保持使用 PostgreSQL 叠加文件和同一份凭据。若仓库配置了 `.env`，启动命令如下：

```bash
docker compose --env-file .env --env-file .env.postgres \
  -f docker-compose.yml -f docker-compose.postgres.yml up -d
```

切换完成前保留离线备份。若 PostgreSQL 已接收业务写入，回退前须先处理新增状态，再恢复旧部署。

### 行情迁移演练

0.4.0 的全量 PostgreSQL 迁移还在开发中。可将离线 `market.duckdb` 副本中的证券目录、
日线、交易日历及其覆盖范围、基准日线和公司行动导入 PostgreSQL 19 演练库：

```bash
set -o pipefail
.venv/bin/python scripts/export_postgres_market.py /path/to/offline/market.duckdb \
  | docker compose -f scripts/postgres-rehearsal.compose.yml exec -T postgres \
      psql -X -U postgres -d aquest_rehearsal
```

这六张表可和策略状态表共存。导入前目标库不能已有这六张表。导入在一个事务里完成，
提交前逐表核对行数，并由目标约束校验唯一键和日历覆盖范围。旧行情库中的策略状态副本
不在本次导入范围内，已切换的部署继续以 PostgreSQL 状态库里的任务和信号为准。

演练时可加 `--include-history`，在同一事务中迁移回测及研究历史、保存策略、跟踪净值及成交、
候选库、预设和股票分组。这些历史表和行情表一起写入目标库，避开已切换的策略状态表。

历史业务读写已在 PostgreSQL 19 隔离环境验证。正式 0.4.0 还需要切换行情和指标读写，
替换行情同步的 DuckDB 分片暂存，并验证全市场信号与回测结果。届时旧用户拉取新镜像后只需运行一次迁移命令。旧数据库的读取能力放在离线升级工具中。
