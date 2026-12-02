# AQuest 全量代码审查报告

> 审查日期：2026-12-01
> 审查范围：`aquest/`（Python 后端）、`web-ui/src/`（Vue 3 前端）、`scripts/`、`Dockerfile`、CI、配置与测试。
> 基线检查：`ruff check` 全通过；`mypy aquest`（263 个源文件）无问题；`pytest` 2031 项全部通过，行覆盖率 86.57%；`vue-tsc` 通过；`vitest` 817 项全部通过。
> 因此本报告**不重复静态检查已覆盖的风格问题**，只列运行时行为、数据正确性、并发、安全、可维护性方面的问题。

## 0. 阅读说明

- 每条问题都给出**代码证据**（`文件:行号`）与**影响**；标「待验证」的表示结论来自代码推理、尚未在真实数据上复现。
- 严重级别：
  - **P0**：会造成用户资产丢失，或在不报错的情况下产出错误结论。
  - **P1**：功能错误、明显性能退化、可靠性风险。
  - **P2**：可维护性、一致性、可观测性。
- 工作量估算：**S**（< 半天）、**M**（1~3 天）、**L**（> 3 天）。
- `docs/feature-backlog.md` §10「待验证与技术债务」已有 5 条既有待办；本报告只补充其中未记录的部分，重叠处按需引用（例如 B-5 对应 §4.8）。

### 0.1 代码规模

| 区域 | 规模 | 备注 |
| --- | --- | --- |
| Python 源码 | 87,131 行 / 263 个源文件 | `aquest/strategy_pool/service.py` 3,480 行、`adapters/online_market_sync.py` 2,613 行、`market_data/store_bars.py` 2,272 行 |
| 前端 | 53,428 行 / 201 个 `.vue`/`.ts` 文件 | `StrategyPoolPage.vue` 1,984 行、`FormulaScreenPage.vue` 1,608 行、`ConditionResearchPage.vue` 1,592 行 |
| API | 174 个路由 | 只有 26 个声明了 `response_model` |
| 长函数 | 166 个函数 ≥80 行或 ≥9 个参数 | 最长 680 行（`tracking_runner.run`）、参数最多 75 个（`fast_sim._portfolio_kernel_impl`） |
| 测试 | 162 个测试文件 / 2,031 项 | `aquest/cli.py` 覆盖率 0%，`local_import` 路由 38% |

## 一、结论摘要

### 1.1 最该先处理的 10 件事

| # | 问题 | 位置 | 级别 | 工作量 |
| --- | --- | --- | --- | --- |
| 1 | `state.duckdb` 不在任何自动备份里，删掉后会静默回退到拆库当天的旧数据 | `market_data/maintenance.py`、`store_base.py` | P0 | M |
| 2 | 后台自动同步只清一份内存指标缓存，组合回测继续用旧行情算指标 | `market_data/auto_sync.py:305`、`web/app.py:360` | P0 | S |
| 3 | 指标缓存写入借用行情库全局写锁，预计算/清理期间行情读写全部排队 | `market_data/store_indicator_cache_sqlite.py` | P1 | M |
| 4 | 一次小范围 `delete_bars` 会把全库标的的版本号全部改写，触发全市场重算 | `market_data/store_base.py:1735`、`store_bars.py:475` | P1 | S |
| 5 | 同步合并失败时 `finally` 删光全部分片，几小时下载成果无法重试 | `adapters/market_data_sync.py:538` | P1 | S |
| 6 | 合并分片没有去重，重复键会让整批合并撞唯一约束回滚 | `market_data/store_bars.py:1067` | P1 | S |
| 7 | 回测指标存在 999.0 哨兵、缺失指标读成 0、短样本年化爆炸，都会污染排序 | `backtest/performance.py:55,72`、`portfolio_backtest/report.py:120` | P1 | M |
| 8 | 前端轮询无取消/超时，且 `KeepAlive` 下切页不停；多处竞态会让旧响应覆盖新状态 | `web-ui/src/api/client.ts`、`composables/usePolling.ts`、多个页面 | P1 | M |
| 9 | 本地导入与 `universe_file` 接受任意文件系统路径，接口可被当作路径探针 | `market_data/local_adapter.py:53`、多个 router | P1 | S |
| 10 | `/strategy-pool/entries` 全量返回（约 10 MB 级），无分页/条件请求 | `web/routers/strategy_pool.py:316` | P1 | M |

### 1.2 统计

| 级别 | 数量 |
| --- | --- |
| P0 | 2 |
| P1 | 29 |
| P2 | 35 |
| 合计 | 66 |

---

## 二、行情数据层（`aquest/market_data`、`aquest/adapters`）

### D-1【P0】`state.duckdb` 没有任何自动备份，丢失后静默回退旧数据

- **证据**：
  - 全仓唯一的备份调用点是 `aquest/market_data/store_base.py:1424`，只传 `self.database_path`；`maintenance.create_database_backup()`（`maintenance.py:137-151`）也只 `shutil.copy2` 这一个文件。
  - `store_base.py:542-615` 的 `ensure_state_database()` 在 `state.duckdb` 不存在时，会从行情库里**迁移时留下的旧表**重新拷贝一份。
  - 文档明确要求两个文件一起备份：`docs/architecture.md:62`「完整备份必须同时包含 `market.duckdb` 与 `state.duckdb`」。
- **影响**：池条目、特别关注、跟踪版本、`strategy_jobs`、模拟盘账本都只存在 `state.duckdb`。卷丢失、误删目录或部署脚本清理后，系统会"正常启动"，但用户资产静默倒退到拆库那一天，且没有任何告警。
- **建议**：
  1. `backup_database()` 与维护备份把 `state.duckdb` 一起复制（同目录、同时间戳后缀），或 `ATTACH` 后 `COPY FROM DATABASE`。
  2. `ensure_state_database()` 发现 `market.duckdb` 里的旧表比 `state.duckdb` 曾经记录的数据更旧时，拒绝自动重建并提示恢复备份。
  3. 启动时检查两个文件的备份是否成对存在。
- **工作量**：M

### D-2【P0】自动同步后只清一份内存指标缓存，组合回测继续命中旧行情

- **证据**：
  - `market_data/auto_sync.py:305-311` 的 `_drop_indicator_cache()` 只清 `self._indicator_cache`。
  - `web/app.py:242` 另外构造了 `selected_backtest_cache`，`app.py:360` 只把主缓存传给自动同步调度器；`app.py:493` 才登记两份缓存。
  - 路由侧所有写路径都走 `_invalidate_indicator_cache()`（`web/routers/market_data/_shared.py:118-141`），其注释已经写明"只清一份会让回测继续命中上一版行情算出的指标，且不报错"。
  - 同样漏掉的还有 `DELETE /market-data/indicator-cache`：`indicator_cache.py:41` 只调 `_indicator_cache(request).clear_memory()`。
- **影响**：夜间自动同步后，筛选与组合回测来自不同行情版本；"清空指标缓存"按钮对组合回测不生效。两者都不报错。
- **建议**：把"清全部内存缓存"收敛为一个入口（例如 `app.state.indicator_caches` 的 helper），调度器、路由、自动同步统一调用；并由该入口统一触发持久层失效。
- **工作量**：S

### D-3【P1】一次小范围 `delete_bars` 改写全库标的版本号，触发全市场重算

- **证据**：`market_data/store_bars.py:464-480` 删除后调用 `_refresh_instrument_coverage()`；`store_base.py:1735-1764` 的两条 UPDATE 都以全表 `daily_bars` 聚合，并统一写 `updated_at = now`（第一条对每个标的都命中）。而 `store_indicator_cache.py:70-82` 的数据版本号由 `bar_count | last_date | updated_at | 除权摘要` 组成。
- **影响**：修复 20 只票会改写 5,000 只票的 `updated_at`，指标缓存整片失效；两条 UPDATE 各扫千万行且都在写锁内。表现为"删几只票之后，下一次回测像换了新库一样慢"。
- **建议**：把受影响标的集合作为 `VALUES` 传入，只聚合/更新这些标的；只 bump 真正变化的行（`bar_count` / `last_date` 不变时保留 `updated_at`）。
- **工作量**：S

### D-4【P1】同步合并失败会删光全部分片，几小时下载无法重试

- **证据**：`adapters/market_data_sync.py:538-543` 在 `finally` 中无条件 `cleanup_staging_root(stage_root)`；成功路径在 `:429` 已单独清理过一次。
- **影响**：合并可能因锁冲突、磁盘不足、唯一约束失败（见 D-5）。失败后 52 次目录请求 + 5,000 只票的下载成果全部消失，只能整体重下。
- **建议**：只在合并成功后清理；失败时保留分片并提供"仅重试合并"入口（`cleanup_stale_staging` 已有 24h 兜底）。
- **工作量**：S

### D-5【P1】分片合并没有去重，重复键会让整批回滚

- **证据**：`market_data/store_bars.py:1067-1074` 用 `UNION ALL` 直接建 `_staged_online`；`daily_bars` 唯一键为 `(market, code, trade_date, price_basis)`；`1177-1230` 的 `DELETE ... USING` 对重复 incoming 只删一次，随后 `INSERT` 两行即撞约束。逐只写入路径已经踩过同一个坑并加了 `drop_duplicates`（`store_bars.py:604-610`），合并路径没跟上。
- **影响**：上游目标列表重复、或跨 provider 重复时，8 分片合并整体回滚，再叠加 D-4 就是"下载几小时，最后一无所有"。
- **建议**：建临时表时 `SELECT DISTINCT`，或 `QUALIFY row_number() OVER (PARTITION BY market,code,trade_date,price_basis ORDER BY imported_at DESC) = 1`；补一条重复键合并的回归测试。
- **工作量**：S

### D-6【P1】备份文件无空间检查、无完整性校验，失败残留会顶掉上一份好备份

- **证据**：`maintenance.py:137-151` 直接 `shutil.copy2`，没有 `disk_usage` 预检、没有写入后校验；`cleanup_database_backups()`（`maintenance.py:100-134`）按 mtime 只保留最新一份。对比压缩路径有表行数与 schema 校验（`maintenance.py:445-449`）。
- **影响**：磁盘不足时 `copy2` 中途失败，留下截断的 `market.bak-*.duckdb`；清理逻辑会把它当最新备份保留，并删掉更旧的真备份。需要回滚时才发现唯一一份打不开。
- **建议**：先检查可用空间（≥ 文件大小 × 1.05）；写 `*.partial` → 用只读连接跑 `SELECT COUNT(*)` 校验 → 原子改名；清理只认校验通过的成品。
- **工作量**：M

### D-7【P1】整理/压缩用 `os.replace` 换掉活库文件，跨进程只有进程内锁

- **证据**：`maintenance.py:185-197` 先硬链接/拷贝备份，再 `os.replace(temp, path)`；`_WRITE_LOCK`（`store_base.py:120`）是进程内 `RLock`；唯一的忙检查是 `runner.has_active_jobs()`（`maintenance.py:788-792`）。
- **影响**：策略 worker 以只读方式打开行情库（`strategy_discovery/worker.py:560`），换文件后它们仍指向旧 inode，短时间内读到旧快照（可接受）；但若同时存在第二个写进程（CLI `aquest import`、第二个 backend、外部脚本），其写入会落到已被改名、不再有目录项的文件里，重启后消失。
- **建议**：换文件前做目录级跨进程锁或写入禁入标记；或在检测到其它进程持有数据库时只做 `CHECKPOINT`，不做文件级替换。文档里明确"维护期间禁止第二写者"。
- **工作量**：M

### D-8【P1】指标缓存写入借用行情库全局写锁，长时间阻塞行情读写

- **证据**：`market_data/store_indicator_cache_sqlite.py:710、821、908、988、1106` 都 `with _WRITE_LOCK:`，而这个锁定义在 `store_base.py:120`，同时被 `locked_write_connection`（`:453`）与 `locked_read_session`（`:468`）使用。缓存表已经在独立 SQLite 文件中。
- **影响**：全量预计算要写上万批；`prune_stale_generations` 的 docstring 自己写着"朴素写法 5 GB 库实测一小时跑不完"。这段时间内日线合并、状态页、选股读取全部排队。`locked_write_transaction` 甚至在拿到锁之后才做最长约 3.9s 的连接重试，等待被放大。
- **建议**：缓存库使用自己的锁（独立文件、独立连接），长事务期间不持行情写锁；`prune` 分批提交。
- **工作量**：M

### D-9【P2】只读实例仍可能写缓存 / 写入缺少 `_require_writer()`

- **证据**：`store_indicator_cache_sqlite.py:1098-1106` 的 `prune_stale_generations()` 没有 `_require_writer()` 就直接 `BEGIN IMMEDIATE` + `DELETE`；`store_bars.py:800-822` 的 `upsert_online_bars_many()` 也没有，而同文件的逐只写入方法都有。
- **影响**：`read_only=True` 的 worker 调用这些路径时，报错是 DuckDB 锁冲突而不是"只读连接不能写入"；prune 会真的删掉共享卷上别的进程正在用的缓存行。
- **建议**：补 `_require_writer()`；并把"只读路径不得调用"写进方法名或类型（例如拆出 `ReadOnlyStore` 协议）。
- **工作量**：S

### D-10【P2】目录请求的 45s 预算不是硬预算

- **证据**：`adapters/online_market_sync.py:1073-1089` 在 `self._request(...)` **返回后**才检查 `deadline`；而 baostock 分支的单次超时下限是 150s（`:82`、`:1688`）。
- **影响**：目录页在 baostock 分支下单次可阻塞 150s，取消/进度在这段时间内无响应，重试预算失效。
- **建议**：`timeout = min(page_timeout, max(1.0, deadline - monotonic()))`。
- **工作量**：S

### D-11【P2】超时被当成"限流"，请求间隔单调放大

- **证据**：`market_data/staging.py:263-278` 的 `is_throttling_error()` 把 `timeout` / `timed out` / `超时` 与 429 一并归类；`:178-187` 命中后 `interval *= 2` 并累加 `rate_limit_events`。
- **影响**：一次 DNS/连接超时就把该 provider 的请求间隔翻倍（直到上限），只有连续成功才缓慢回落；报表里 `rate_limit_events` 虚高，排障会被误导。
- **建议**：超时按"失败重试"处理、不调间隔；只有 429 / 明确限流文案才进入退避计数。
- **工作量**：S

### D-12【P2】合并计数在事务外、DML 在事务内

- **证据**：`store_bars.py:1078-1174` 的 `staged_row` / `existing_online_row` / `merged_row` 在 `BEGIN`（`:1175`）之前查询。
- **影响**：并发写入时 `merged_rows` 与实际写入量不一致，而它会进 `MarketSyncReport.written_bars`。
- **建议**：把计数与 DML 放进同一个事务，或用 `RETURNING` / 变更前后 `COUNT(*)` 差值。
- **工作量**：S

---

## 三、回测与研究内核（`aquest/backtest`、`portfolio_backtest`、`indicators`、`formulas`）

### B-1【P1】指标口径存在 999.0 哨兵与"缺失读成 0"

- **证据**：`backtest/performance.py:72-82`：Sortino 分母为 0 且均值为正时返回 `999.0`；Calmar 在回撤 <1e-10 且年化为正时返回 `999.0`。`backtest/performance.py:204-215` 的 `_empty_metrics()` 把"没有样本"也写成 `0.0`；`portfolio_backtest/report.py:120-121` 又用 `raw_performance.get(key, 0.0)` 兜底。
- **影响**：零回撤候选会拿到 999 并进入候选摘要、策略池对比与"明显更差"判定；缺失指标与真实 0 无法区分。两者都会让排序结论失真。
- **建议**：统一用 `None` 表示"无法计算"，前端显示 `n/a`；比较函数显式处理 `None`；报告里附 `sample_days`。
- **工作量**：M

### B-2【P1】年化收益按 bar 根数机械折算，短样本会给出天文数字

- **证据**：`backtest/performance.py:55-56`：`(1 + total_return) ** (252 / len(daily_returns)) - 1`，没有最小样本门槛。`strategy_pool/simulation_metrics.py:21` 对同类指标有 `RISK_SAMPLE_MIN_DAYS = 20` 的门槛，两处容忍度不同。
- **影响**：2 根净值（1 个有效收益）会被年化成极端值，而 `annual_return` 正是策略池的排序目标之一；短窗口候选会被抬到榜首。
- **建议**：样本 < 20 时 `annual_return = None` 并输出 `sample_days`；排序侧显式拒绝 `None`。
- **工作量**：S

### B-3【P1】夏普/波动存在两套口径，同一策略两个页面数字不同

- **证据**：`backtest/performance.py:17,63-68`：`ANNUAL_DAYS = 252`、`np.std(ddof=0)`、扣无风险利率；`strategy_pool/simulation_metrics.py:23,247-253`：`TRADING_DAYS_PER_YEAR = 250`、`statistics.stdev(ddof=1)`、不扣无风险。
- **影响**：回测报告与模拟盘面板的夏普必然对不上，用户无法判断差异来自策略还是口径。
- **建议**：抽一个 `metrics` 模块做唯一实现；年化天数用区间内实际交易日数；`ddof=1`；无风险利率显式配置。
- **工作量**：M

### B-4【P1】两套回测引擎静默择一，结果取决于跑了多少只股票

- **证据**：`portfolio_backtest/fast_sim.py:1441-1447` 在 `n_symbols * n_days > _MAX_CELLS` 时返回 `None`；`:1470-1475` 在任意内核异常时回退；调用方随后走 `simulation.py` 的手写状态机。仓库已有对拍测试（`tests/unit/test_fast_portfolio_sim.py` 的 `test_fast_portfolio_sim_matches_original` 等），但覆盖的是固定场景。
- **影响**：同一策略在"池子小/窗口短"与"全市场/长窗口"下由不同实现计算；任何单边修复都会让结果静默漂移，用户侧只有进程内计数器和一次 warning。
- **建议**：保留一条生产路径，Python 实现只作为测试基准；在报告 metadata 里写 `engine`；把对拍升级为随机行情 × 随机规则的属性测试（逐笔 `size/price/pnl/挂单` 全等）。
- **工作量**：L

### B-5【P1】涨跌停/成交量冲击未建模，但结论被当作可交易绩效

- **证据**：`portfolio_backtest/models.py:52-54` 自述"不模拟涨跌停撮合、停牌成交限制或成交量冲击"；`fast_sim.py:598-611,716-742` 按开盘价成交，滑点只是固定每股金额。
- **影响**：追涨、次日开盘抢筹类策略的回测收益系统性偏高，而这些收益正是策略池排序的依据。`docs/feature-backlog.md` §4.8 已讨论过，但当前报告没有任何"不可成交笔数/占比"的暴露度指标。
- **建议**：短期在报告里输出可成交率诊断（按板块涨跌停价判定、一字板、无成交量 bar），长期再决定是否改变成交模型。
- **工作量**：M

### B-6【P1】ST/退市过滤使用当前名称，构成历史回测前视

- **证据**：`market_data/risk_warning.py:1-11` 明确写着"行情库只保存当前名称，没有历史名称快照……对历史回测偏严格"；`portfolio_backtest/context.py:501-514` 据此剔除。`excluded_st` 已算出但没有进入报告。
- **影响**：等于用"后来会变成 ST"的信息筛历史样本，收益被美化；用户在报告里看不到剔除了多少只、剔除了谁。
- **建议**：短期把 `excluded_st` 的数量/名单写进报告与候选记录，并在 UI 标注"按当前名称剔除，含前视"；长期补财报期驱动的 ST 判定或历史名称快照。
- **工作量**：S（暴露）/ L（数据）

### B-7【P1】移动止盈在同一条 bar 内先抬最高价、再判最低价

- **证据**：`portfolio_backtest/fast_sim.py:153-172`（`simulation.py:1096-1097` 的 `_risk_trigger` 同款）：先 `pos_highest` 并入当日 `high`，再用当日 `low` 判断移动止盈。
- **影响**：当日"先创新高再回落"被无条件判成触发，而真实盘口可能先触发止损再创新高；寻优会挑到恰好卡在 bar 内噪声上的参数，样本外衰减。
- **建议**：移动止盈只用 T-1 及之前的最高价判定，当日 high 收盘后再并入；或在报告口径里显式说明并做敏感性展示。
- **工作量**：M

### B-8【P2】指标缓存落库 float32，多处规则用精确相等

- **证据**：`indicators/cache.py:55-57` `_VALUE_DTYPE = np.float32`；受影响的判定如 `formulas/indicator_two.py:77` `close == MYTT.HHV(close, 20)`、`formulas/technical.py:305` `change == 0`。
- **影响**：**待验证**。价格本身是两位小数，float32 通常能精确表示到 1e-6 相对误差，绝大多数情况不会翻转；但复权价、指标值经过 float32 截断后，边界样本的布尔信号可能与现算结果不同，导致"缓存预热过"和"冷算"结果不可复现。
- **建议**：这类"是否相等"的判定改成容差（`np.isclose(..., atol=1e-9)`）；或值列保持 float64（信号已单独按 bool 存，体积主要不在信号上）。先写一条随机数据的对拍测试再决定。
- **工作量**：S（测试）/ M（改口径）

### B-9【P2】空行情序列会让 `_build_inputs` 抛 `IndexError`，随后被当成"内核不支持"

- **证据**：`portfolio_backtest/fast_sim.py:1091-1095`：`clipped = np.minimum(pos, len(ctx_dates) - 1)`，`len == 0` 时 `clipped == -1`，下一行 `ctx_dates[clipped]` 抛 `IndexError`，再被 `except Exception` 归为 `kernel_error`。
- **影响**：一只当天完全没有 bar 的标的（新上市、长期停牌）会让整次模拟回落到另一套引擎，而不是跳过该标的；真正的编程错误也被同一个出口吞掉。
- **建议**：`if len(ctx_dates) == 0: continue`；"形态不支持"只返回 `None`，其它异常向上抛。
- **工作量**：S

### B-10【P2】新旧策略复核的两个阶段异常兜底方向相反

- **证据**：`strategy_pool/service.py:2437-2439` 验证段异常 → `return True`（保留旧策略）；`:2464-2466` 全段异常 → `return False`（接受新策略）。
- **影响**：同一个底层故障（例如某类候选在全段回测必崩）会在第一阶段保护旧策略，在第二阶段却放行新策略——用"崩掉"换掉一个还能跑的策略，只留一条 `logger.exception`。
- **建议**：两个阶段都返回"无法判定"，由调用方按"保留旧策略 + 标记待复核"处理。
- **工作量**：S

### B-11【P2】全区间指标回测失败被 `continue` 吞掉，记录静默缺字段

- **证据**：`strategy_pool/service.py:668-678`。
- **影响**：只有部分股票带 `full_period`，前端把缺失读成 0/None，"全区间收益 0%"与"没算出来"混为一谈。
- **建议**：写入 `full_period: None` + `full_period_error`，任务结果统计 `metrics_backfilled/failed`。
- **工作量**：S

### B-12【P2】预计算用宽泛 `TypeError` 兜底批量读取，异常路径悄悄换口径

- **证据**：`indicators/precompute.py:507-512`：批量读取抛 `TypeError` 时退化成 `reader(refs)`（无窗口、无预热），且无日志。
- **影响**：适配器签名不匹配时不是报错，而是换了一种读取语义；指标值仍是合法数字，但含义已变。
- **建议**：用 `inspect.signature` 判断能力；失败明细（symbol + reason）进 `IndicatorPrecomputeReport`。
- **工作量**：S

### B-13【P2】`avg_holding_days` 按自然日，策略参数按交易日

- **证据**：`portfolio_backtest/report.py:451-453` 注释明确"卖出日减买入日，不是交易日"；而 `max_hold_days` / `cooldown_days` 是交易日（`models.py:91-95` 自己写了"两者数值不可直接比较"）。
- **影响**："最长持有 5 天"的策略可能报出 `avg_holding_days = 7.2`，读者会得出相反结论。
- **建议**：改名为 `avg_holding_calendar_days`，或统一成交易日口径并只留一处实现。
- **工作量**：S

---

## 四、策略池与任务编排（`aquest/strategy_pool`、`strategy_discovery`）

### S-1【P1】任务状态落库没有 owner/状态守卫，被接管的旧 worker 能覆盖新属主

- **证据**：`strategy_discovery/duckdb_job_store.py:948-955` 的 `UPDATE strategy_jobs ... WHERE job_id = ?`，没有 `worker_id` 或 `status` 条件；stale 回收会把任务退回 `queued` 并允许别的 worker 认领（`:612-660`）。
- **影响**：原 worker（网络分区恢复、长 GC 后醒来）的心跳/失败/完成上报会写进同一个 `job_id`：能把 `completed` 改写回 `running`，或把新属主已提交的结果覆盖成旧 state，任务永久卡住或结果错乱。
- **建议**：所有写路径加 `AND status='running' AND worker_id=?`，用影响行数判断是否仍持有；被接管则丢弃本地结果并退出。
- **工作量**：M

### S-2【P1】取消只对未启动的任务生效，进程池关闭会等整批跑完

- **证据**：`strategy_pool/tracking_runner.py:889-892` 只 `future.cancel()` 待执行项；`ProcessPoolExecutor` 通过 `ExitStack` 关闭（`:849-856`），默认 `shutdown(wait=True)`；`cancel_futures` 未设置。
- **影响**：用户点取消后，进程池仍要跑完当前 batch（单只回放可到分钟级），HTTP 侧表现为"取消无效"。
- **建议**：`shutdown(wait=False, cancel_futures=True)` + 子进程轮询共享 `multiprocessing.Event`（或 `terminate()`），并把"取消中"作为独立状态回传。
- **工作量**：M

### S-3【P1】部分标的失败仍以 `completed` 发布"今日面板"

- **证据**：`strategy_pool/tracking_runner.py:721-741,989-996`：单组失败只累加 `failed` 并置 `holding_snapshot_complete = False`，任务整体仍 completed。
- **影响**：`BrokenProcessPool` 这类整批崩掉时，页面显示"部分标的今日数据 + 其余旧快照"，唯一的提示是一个布尔字段；用户容易据此调仓。
- **建议**：失败率超阈值（如 >5% 或整批失败）时置为 `partial/failed`，payload 带 `partial=True, failed_symbols`，前端强制提示。
- **工作量**：M

### S-4【P2】stale 任务回收只挂在读路径上

- **证据**：`duckdb_job_store.py:431`、`job_backend.py:196-231`、`web/routers/strategy_worker.py:115`，只在 `get/result/active_snapshots/claim` 时扫描。
- **影响**：没有 worker 轮询、也没有前端调用这些读接口时（研究进程重启期间），任务一直 `running`；`MAX_CLAIM_REQUEUES` 后的 failed 判定也必须有人触发。
- **建议**：加一个独立的周期清扫（调度器 tick 或后台线程），并把 `recover_stale_running` 的查询收敛为 `AND heartbeat_at < ?`。
- **工作量**：S

### S-5【P2】模拟盘推进失败被吞成一条 warning，净值永久停更仍显示"运行中"

- **证据**：`strategy_pool/simulations.py:984-990`：异常后读回上次状态、写 `warning`，状态不变；`:1040-1043` 还有确定性提前返回。
- **影响**：一次坏归档会让这个盘再也推不动，`run()` 每 60 秒重试，页面看到的是"横盘"的净值曲线；对比基准、上线后衰减判定都建立在这条停滞曲线上。
- **建议**：连续 N 次失败或落后 N 个交易日时置为 `degraded` 并在列表/详情置顶，`equity` 末行带 `stale_days`。
- **工作量**：M

### S-6【P2】`strategy_pool/service.py` 3,480 行的拆分边界

- **证据**：`_run_full_research`（`:782-1188`，约 400 行）、`run`（`:1189-1551`，约 360 行）、`_scan_signals`（`:1866-2127`，约 260 行）；`_TickerProgress`（`:204-277`）与 `_PoolProgressCoordinator`（`:278-462`）与业务无关。
- **影响**：单文件承担参数归一、调度、并发、落库、进度、比较规则，任何改动都要在 3,500 行里定位；并发修改容易互相冲突。
- **建议**：按现有天然边界拆出 `progress.py`（两个进度类）、`candidate_rules.py`（`:2783-3160` 纯函数区）、`research_run.py`（`_run_full_research` 的复用判定/提交/落库三段）。只搬家不改行为，配合现有测试做保护。
- **工作量**：L

---

## 五、Web API 与安全（`aquest/web`）

### W-1【P1】本地导入接受任意目录

- **证据**：`web/routers/market_data/local_import.py:72` → `_shared.py:150-152` → `market_data/local_adapter.py:53-69`：`map_host_path()` 只要 `resolved.is_dir()` 为真就原样返回，没有白名单；`market_data/local_import.py:106` 只校验 `root.is_dir()`。请求体字段 `vipdoc_path` 只有 `max_length=1024`（`schemas/screening.py:211`）。
- **影响**：`/`、`/Users`、`/etc` 等任意目录都会被递归遍历并挑 `*.day` 入库。默认部署只绑 `127.0.0.1`，风险有限；一旦把容器端口暴露出去，等于开放服务器文件系统遍历与 IO/CPU DoS。
- **建议**：只允许 `AQUEST_VIPDOC_PATH`、`/host`、`/data` 之下的路径，`resolve()` 后校验 `is_relative_to(root)`，否则 422。
- **工作量**：S

### W-2【P1】`universe_file` 是用户可控任意路径

- **证据**：`web/routers/strategy_discovery.py:146,210`、`portfolio_backtest.py:108`、`formula_screen.py:133`、`strategy_fitness.py:83` 都是 `Path(payload.universe_file).expanduser().is_file()`。
- **影响**：任意文件会被当作股票列表读取；`is_file()` 让接口成为服务器文件系统探针（存在/不存在可区分）。
- **建议**：限制在固定数据目录内，或改为上传文件/直接传代码列表。
- **工作量**：S

### W-3【P1】`/strategy-pool/entries` 全量返回，无分页/条件请求

- **证据**：`web/routers/strategy_pool.py:316-330` 无 `limit/offset`；`strategy_pool/store.py:346-372` 读取全部条目。代码注释自述投影后约 2.9 KB/行，条目数 3,000~4,000 级别。
- **影响**：每次刷新整表读 + 投影 + 序列化（约 10 MB 级），与策略 worker 落库抢 DuckDB 连接；前端还要对 4,000 行做过滤/排序。
- **建议**：短期加 `ETag`/`If-None-Match` 与 `limit` 上限；中期做服务端排序/过滤 + keyset 分页（按 `(updated_at, market, code)`）。
- **工作量**：M

### W-4【P1】请求体与解压后体积都没有上限

- **证据**：`web/routers/strategy_pool.py:84` 的 `candidate: dict[str, object]` 直接落库；`strategy_worker.py:64-66` 的 `WorkerPoolCheckpoint.entry` 无长度上限，`entry["snapshot_blob"]` 在 `:224-229` 直接执行 `str()`；`data_transfer.py:36` 只限制上传 zip 的 1 GiB，`market_data/transfer.py:331-345` 解压时不校验 `ZipInfo.file_size`。
- **影响**：无鉴权的 overrides 接口可写入超大嵌套 JSON 把状态库撑大；持有 worker token 的一方可写爆磁盘；几百 KB 的 zip 可解出数十 GB 行，打满磁盘并长时间占写作锁。
- **建议**：给 `candidate/entry/snapshot_blob` 设大小上限；加全局 body 限制中间件；导入前用 `ZipInfo.file_size` 求和预检，并在流式解压时累计上限。
- **工作量**：M

### W-5【P1】服务端故障被归为 422，并回显异常原文

- **证据**：`web/routers/market_data/local_data.py:40-44,90-94`：`except (OSError, ValueError, MarketDataStoreError, duckdb.Error)` → 422 + `str(exc)`；`swing_research.py:189-192` 把未预期异常塞进 SSE 的 200 事件流。
- **影响**：DuckDB/IO 故障被计成客户端错误（监控与前端重试策略都会错），绝对路径与 DuckDB 内部消息直达浏览器；SSE 把 500 伪装成成功响应。
- **建议**：只有 `ValueError` 回 422，其余 503 + 固定文案；SSE 最终事件带 `code`（`invalid_input`/`internal_error`），意外异常只回固定文案。
- **工作量**：S

### W-6【P1】清空指标缓存接口漏清组合回测缓存

- **证据**：`web/routers/market_data/indicator_cache.py:41` 只 `_indicator_cache(request).clear_memory()`，而全清的实现是 `_shared.py:118-141`。
- **影响**：点"清空指标缓存"后，组合回测仍命中旧的 512 条内存指标，出现"筛选/回测与清缓存结果不一致"且不报错。
- **建议**：改调 `_invalidate_indicator_cache(request)`。
- **工作量**：S

### W-7【P2】`/data-transfer/manifest` 为计数遍历全表

- **证据**：`web/routers/data_transfer.py:57`：`sum(1 for _ in _rows(store, table))`，`_rows` 走 `store.iter_history_rows()`（`market_data/store_history.py:115-137`，`SELECT *` 全量流式 + Python 端 JSON 解码）。
- **影响**：只为一个数字做全表扫描，同步路由在线程池里长时间占线程。
- **建议**：用 `SELECT COUNT(*)`（同一连接已具备能力）。
- **工作量**：S

### W-8【P2】任务错误原文直出、备份响应泄露服务器路径

- **证据**：`web/app_errors.py:36` 直接返回 `exc.message`，来源是 `portfolio_backtest.py:226`、`strategy_discovery.py:459,508` 的 `state.error`；`data_transfer.py:131` 返回的 `summary.to_dict()` 含 `"path": str(self.path)`（`market_data/transfer.py:66`）。
- **影响**：后台线程异常文本（可能含路径、SQL 片段）与临时目录布局回给客户端。
- **建议**：任务侧只存 `error_code + 脱敏 message`，原文只进日志；响应里删掉 `path`。
- **工作量**：S

### W-9【P2】模块导入即产生写盘副作用

- **证据**：`web/app.py:519` 在模块级执行 `app = create_app()`；`create_app` 在 `:161-167` 调 `ensure_state_database()`（建库/拷贝表），`:150-153` 调 `logging.basicConfig()`。
- **影响**：任何 `import aquest.web.app`（脚本、测试、一次性 CLI）都会对真实数据库做写操作并改全局日志配置。
- **建议**：把拆库/建表挪进 `lifespan`（已有位置），模块级只保留惰性工厂；需要 ASGI app 时用 `create_app()` 的显式调用或 `uvicorn --factory`。
- **工作量**：M

### W-10【P2】模块级可变状态在锁外读写

- **证据**：`web/routers/market_data/_shared.py:102-107` 懒加载 `local_day_import_service`（`getattr` → 判断 → `setattr`）；`web/routers/strategy_pool.py:148-170` 的 `_job_state_cache` 是模块级字典，跨 app 实例共享且 cancel 不主动失效（`:786-790`）。
- **影响**：并发首次请求会建出两份 service；同进程多 app 实例共享任务缓存；用户取消后最多 4 秒仍显示 `cancel_requested: false`。
- **建议**：在 `create_app`/`lifespan` 一次性初始化；缓存挂到 `app.state`，cancel 成功后主动 pop。
- **工作量**：S

### W-11【P2】路径参数缺约束，与同文件其它模型不一致

- **证据**：`web/routers/strategy_pool.py:482-489`（`market.upper()` 无枚举校验）、`:795-798`、`:815-819`、`:852-855`、`:1088-1091`（`market: str` / `code: str` / `version_id: str` 无 pattern）；同文件 `:455-459` 的 `FocusMemberRequest` 已是 `Literal["SH","SZ"]` + `^\d{6}$`。
- **影响**：非法 market/code 直接落进存储层，OpenAPI 契约比实现宽松。
- **建议**：统一 `Literal["SH","SZ"]` 与 `Path(pattern=r"^\d{6}$")`。
- **工作量**：S

### W-12【P2】只有 26/174 个路由声明 `response_model`

- **证据**：`aquest/web/routers/`；strategy_pool 的请求/响应模型直接定义在 router 文件里（`:35,81,418,455,496,501`），`schemas/` 下没有对应模块。
- **影响**：返回结构与键名靠约定；`/entries` 的字段集合由三份 frozenset 白名单隐式决定（`strategy_pool.py:180-218`），改字段不会在类型层报错。
- **建议**：至少给核心读取路径补 Pydantic 响应模型；列表统一 `{items,total}` 包装（当前 `local_data.py:46-54` 返回 `{"data": [items], "meta": {...}}`，与其它接口的 `{"data": {"items": [...], "total": n}}` 不一致）。
- **工作量**：L

### W-13【P2】CORS 白名单与路由方法不一致

- **证据**：`web/app.py:509` `allow_methods=["GET","POST","DELETE"]`；实际存在 `PUT`（`strategy_pool.py:444,523,537`）与 `PATCH`（`candidate_library.py:76` 等 6 处）。
- **影响**：前端开发与生产都走同源 `/api`（Vite 代理 / nginx 反代），所以当前用户路径不受影响；但任何直接跨源调用后端（例如外部工具、独立前端）会在 preflight 被拒。
- **建议**：补 `"PUT","PATCH"`，或改成 `["*"]` + 严格来源白名单。
- **工作量**：S

---

## 六、前端（`web-ui/src`）

### F-1【P1】请求没有超时/取消，后台轮询可能永久停摆

- **证据**：`api/client.ts:89-103` 的 `fetchOnce()` 不传 `signal`、不设超时；全仓无 `AbortController`（只有 4 处直接 `fetch`）。`composables/usePolling.ts:162-172` 的 `useBackgroundPoll.tick()` 是 `await fn()` 之后才 `schedule()`。
- **影响**：任何一次永不返回的请求（后端卡住、代理 half-open）会让 5s/1s 的状态刷新永久停止，页面显示冻结数据；`pollUntil` 的预算靠 `Promise.race` 只停止等待，请求仍在后台跑。
- **建议**：`createRequestClient` 增加可选 `timeoutMs` + 内部 `AbortController`（按接口设置，不要全局 10s，`/entries` 这类本来就要几秒）；`useBackgroundPoll.tick()` 用 `finally` 保证一定重新调度。
- **工作量**：M

### F-2【P1】`KeepAlive` 下轮询不随切页停止

- **证据**：`App.vue:51-53` 用 `<KeepAlive>` 缓存页面；`FormulaScreenPage.vue:664-694`（`intervalMs: 250`）、`:727-742`（同步任务同为 250ms）在页面 deactivated 后继续跑；`MarketDataPage.vue:1074-1079` 的两个 `useBackgroundPoll` 只注册 `onUnmounted`（`usePolling.ts:174`），KeepAlive 下不会卸载；全仓只有 `PoolSimulationsPage` 用了 `onDeactivated`。
- **影响**：扫描/同步期间切到别的页面，仍以 4 次/秒（两个任务并存时 8 次/秒）请求后端；行情页即使离开，也以 1 次/秒持续拉活动任务。后端本来就在和 DuckDB 锁竞争。
- **建议**：给 `pollUntil` / `useBackgroundPoll` 增加 `shouldContinue` 或 `signal`，页面用 `onDeactivated` 中止；或把轮询间隔按"页面可见"分级。
- **工作量**：M

### F-3【P1】模拟盘定时刷新会覆盖用户刚选中的盘

- **证据**：`pages/PoolSimulationsPage.vue:215-218` 每 30s 执行 `select(detail.value.id, offset.value)`；`select()`（`:133-141`）开头 `++detailRequest`。用户点 B、B 的响应还没回来时，定时器用 A 发请求并抢到更大的 token，B 的响应被丢弃，界面从 B 跳回 A。
- **影响**：用户操作被自己的自动刷新"撤销"，且没有任何提示。
- **建议**：定时刷新只允许刷新"同 id"的详情（独立 token），或在 `select` 时记录用户操作时间并跳过本轮。
- **工作量**：S

### F-4【P1】列表刷新没有请求序号，删除/重命名后可能"复活"

- **证据**：`pages/PoolSimulationsPage.vue:128-131`：`items.value = (await request(...)).data`，无 token；`remove()`（`:186-196`）、`rename()`（`:173-184`）各自再调 `refresh()`。
- **影响**：定时器那一路 `refresh()` 先发后到时，刚删掉的盘会重新出现在列表里直到下个 tick。
- **建议**：与 `loadDays` 一致加 `++listRequest` 守卫。
- **工作量**：S

### F-5【P1】切换目标时的整页刷新无 token

- **证据**：`pages/StrategyPoolPage.vue:697-707` 的 `selectObjective()` 直接 `void refreshPage(true)`；`refreshPage`（`:709-731`）没有 `canApply`/`objectiveToken`，而旁边的 `refreshPoolEntries`（`:734-742`）已有正确写法。
- **影响**：连点两个目标会让两次 `fetchStrategyPoolEntries` 并发，后到的旧目标响应覆盖新目标，表头写着 sharpe、行里却是 annual_return 的数据。
- **建议**：`refreshPage` 接受 `canApply`，或引入 `objectiveToken`；同一时刻只允许一个 entries 请求。
- **工作量**：S

### F-6【P1】`pollBackfillJob` 是唯一没接轮询守卫的循环

- **证据**：`pages/StrategyPoolPage.vue:1086-1096`：`while (true)` 里每轮无条件 `activeJob.value = state`，没有 `canApply()`、没有总预算、没有切页判断。
- **影响**：用户取消或另起任务后，它仍会写进度，甚至把新任务的 `activeJob` 覆盖成旧补齐任务的状态。
- **建议**：改为 `pollUntil` + `retryableError`，或至少引入与 `pollJob` 同源的 token。
- **工作量**：S

### F-7【P2】详情页绕过统一 client，错误文案退化

- **证据**：`pages/StrategyPoolDetailPage.vue:81-96` 自建 `get/post`，直接 `response.json()`；这是 42 个 api 文件收口到 `createRequestClient` 后仅剩的两处例外之一（另一处是 `api/swingResearch.ts:95` 的 SSE，属合理例外）。
- **影响**：网关/Nginx 返回 HTML 时抛 `SyntaxError`，页面显示 "Unexpected token '<'…"；也没有 offline/invalidBody/retryGet 语义。
- **建议**：改用 `createRequestClient`，SSE 保持现状并注明原因。
- **工作量**：S

### F-8【P2】打开详情页会自动排一个后端任务

- **证据**：`pages/StrategyPoolDetailPage.vue:141-151`：当前版本没有账户快照时，`loadVersion` 结束就自动 `POST /strategy-pool/jobs`，随后最多 120×1.5s 的串行 GET（`:155-183`），轮询不随切页停止。
- **影响**：连点几个"详情"会往队列里塞多个 `signals` 任务；每次重新打开页面都会再排一次。
- **建议**：改成显式"初始化模拟账户"按钮，或加跨页面共享的 in-flight 去重；轮询改用 `pollUntil` + 中止。
- **工作量**：S

### F-9【P2】大数组放进深响应式 `ref`，且用 spread 求极值

- **证据**：`pages/StrategyPoolPage.vue:719,739` 的 `entries`（数千行 × 30+ 字段）用 `ref()`；`sortedEntries`/`filteredEntries` 每次刷新全量重算。`pages/PoolSimulationsPage.vue:238` 用 `Math.min(...values.map(...))`。
- **影响**：每个嵌套对象都被 Proxy 包裹；净值点数到 10 万级时 spread 传参可能 `RangeError: Maximum call stack size exceeded`。
- **建议**：`shallowRef` 存 entries（整体替换语义已满足）；极值用 `reduce`；按 `id + 日期` 签名缓存图表坐标。
- **工作量**：M

### F-10【P2】用中文文案子串判断"是不是错误"

- **证据**：`pages/StrategyFitnessPage.vue:568`、`StrategyDiscoveryPage.vue:787`、`PortfolioBacktestPage.vue:689`、`ConditionResearchPage.vue:847`。
- **影响**："已取消，任务未完成"会显示为成功绿；不同页面的关键词例外开始互相打架。
- **建议**：统一成 `message: { text, isError }`（项目里已有 `messageIsError` 模式，见 `FormulaScreenPage` / `CandidateLibraryPage`）。
- **工作量**：S

### F-11【P2】格式化函数仍有多份，语义已分叉

- **证据**：`utils/format.ts` 已提供 `formatPercent/formatSignedPercent/formatNumber/formatMoney`，但 `utils/instrumentLab.ts:17`、`utils/conditionResearch.ts:57,61`、`utils/candidateLibrary.ts:42`、`pages/SwingResearchPage.vue:399`、`pages/StrategyTrackingPage.vue:341` 各留一份，默认精度/有限数处理不同。
- **影响**：同一数值在不同页面显示不同；`utils/format.ts` 头部注释声称已收敛，与实际不符。
- **建议**：删除页面本地实现，统一走 `format.ts`；确实语义不同的（Swing 的输入已是百分数）改名避免同名误导。
- **工作量**：S

### F-12【P2】`| string` 稀释了后端字面量约束

- **证据**：`types/strategyPool.ts:94,111,217` 等 12 处 `status: 'queued' | 'running' | ... | string`。
- **影响**：union 失效，新增后端状态时编译器不会提醒任何 switch/分支；只能靠运行时 Set 兜底。
- **建议**：去掉 `| string`，未知状态在解析层收窄并上报。
- **工作量**：S

### F-13【P2】localStorage 没有统一封装，个别写入未兜异常

- **证据**：全仓 119 处 `localStorage`，6 个 key 散落在 `utils/formulaScreen.ts:24-26`、`components/PageGuide.vue:11`、`components/AppTopbar.vue`、`pages/StrategyPoolPage.vue:69`；只有 `formulaScreen` 做了 v1→v2 迁移；`StrategyPoolPage.vue:699` 的 `setItem` 没有 `try/catch`（其余 5 处都包了）。
- **影响**：Safari 隐私模式/配额满时，`selectObjective` 会在改完 `objective` 后抛错，后续 `refreshPage` 不执行，页面停在半更新状态；换 schema 时只能靠人记得去改 4 个文件。
- **建议**：建 `utils/storage.ts`，集中 `readJSON<T>(key, guard, fallback)` / `safeSetItem`，key 常量化并统一前缀/版本。
- **工作量**：M

### F-14【P2】巨型页面

- **证据**：`StrategyPoolPage.vue` 1,984 行、`FormulaScreenPage.vue` 1,608 行、`ConditionResearchPage.vue` 1,592 行、`MarketDataPage.vue` 1,369 行；`StrategyPoolPage` 有 138 个顶层声明、54 个 ref/computed。
- **影响**：页面同时承担请求编排、轮询、表单、表格、图表、文案；任何改动都容易触发无关回归，测试也只能覆盖片段。
- **建议**：按已有天然边界抽 composable（策略池：entries 加载/任务轮询/信号面板；公式选股：表单持久化/扫描轮询/结果表），先搬逻辑不动模板，配现有 spec 做保护。
- **工作量**：L

### F-15【P2】可增删的条件行用 index 当 key

- **证据**：`pages/FormulaScreenPage.vue:1169`（错误提示也按 `condition-${index}` 定位，`utils/formulaScreen.ts:253-258`）、`components/RuleGroupEditor.vue:166`。
- **影响**：删除中间一行后 Vue 按 index 复用 DOM/组件实例，`<select>` 选中项与 `:id`/`for` 绑定会错位；校验错误停在新行的同一序号上，用户看到"别的那一行的红字"。
- **建议**：条件对象加稳定 `id`（`createSavedConditionSet` 已在用 `crypto.randomUUID()`），key 与 errors 都用 id。
- **工作量**：S

### F-16【P2】前端没有 linter

- **证据**：`web-ui/package.json` 只有 `typecheck/build/test/e2e`，没有 ESLint / Prettier 配置；CI 只跑 `vue-tsc` + Vitest + Playwright。
- **影响**：未使用变量、`v-for` 缺 key、`any` 断言、模板里误用 `==` 等只能靠人眼和测试发现；43k 行前端无静态规则。
- **建议**：引入 `eslint-plugin-vue` + `typescript-eslint` 最小规则集（不要一次性开全量），先只检查 `no-unused-vars`、`vue/no-mutating-props`、`vue/require-v-for-key`。
- **工作量**：M

---

## 七、工程化、配置与测试

### E-1【P1】测试覆盖的薄弱点集中在"危险路径"

- **证据**（来自本次覆盖率报告）：
  - `aquest/cli.py` 0%（70 条语句）——`aquest export/import/manifest` 完全没测。
  - `web/routers/market_data/local_import.py` 38%。
  - `web/app_settings.py` 52%。
  - `portfolio_backtest/auto_tracking.py` 54%。
  - `web/routers/market_data/maintenance.py` 56%、`precompute.py` 62%、`indicator_cache.py` 62%。
- **影响**：这些恰好是"会写盘/会删数据/会生成 token"的路径；主流程覆盖率高，但故障路径与 CLI 入口是盲区。
- **建议**：优先补 `cli`（export→import 往返）、本地导入路径白名单、token 生成并发、维护备份校验的测试。
- **工作量**：M

### E-2【P2】`ruff` 目标版本与项目声明不一致

- **证据**：`pyproject.toml:86` `target-version = "py310"`，而 `requires-python = ">=3.14,<3.15"`（`:11`），mypy 用 3.14（`:93`）。
- **影响**：`UP` 规则不会启用 3.11+ 的现代化建议，静态检查口径比运行时保守；未来升级到 3.14 语法时规则不会提示。
- **建议**：改为 `"py314"`（若 ruff 版本支持，否则改用当前最高可用版本并注明）。
- **工作量**：S

### E-3【P2】`requirements.in` 头注释仍写 Python 3.12

- **证据**：`requirements.in:1-3`「Runtime dependency constraints for the Python 3.12 release lock. Compile requirements.txt in Python 3.12」；`AGENTS.md` 也说明锁是在 3.12 下编译的。
- **影响**：新增依赖时容易按错误解释器解析出不同的 wheel/版本；需要人工记得重新生成。
- **建议**：在 Python 3.14 下重新编译锁并更新注释；或加一条 CI 检查（锁文件里的 `python_version` 标记 / 关键包 wheel tag）。
- **工作量**：S

### E-4【P2】`.env.example` 与代码读取的变量有漂移

- **证据**：代码读取但 `.env.example` 未记录的变量包括 `AQUEST_DATA_DIR`、`AQUEST_VIPDOC_PATH`、`AQUEST_STRATEGY_WORKER_API_URL/ID/TOKEN_FILE`、`AQUEST_DISCOVERY_ALLOW_FALLBACK`、`AQUEST_CONDITION_RESEARCH_WORKERS/MEMORY_BUDGET_MB`、`FACTOR_PANEL_MAX_MEMORY_BYTES`、`SWING_PANEL_MAX_MEMORY_BYTES` 等（部分在 `docs/standalone-deployment.md` 有说明，但项目约定 `.env.example` 是配置基准）。
- **影响**：部署者不知道这些开关存在；排障时也无法从单一入口确认默认值。
- **建议**：要么把 `.env.example` 补齐（分节：部署/研究资源/调试），要么在文件头明确"完整清单见 docs/standalone-deployment.md"。
- **工作量**：S

### E-5【P2】CLI 的 `prog` 仍是旧名字

- **证据**：`aquest/cli.py:20` `argparse.ArgumentParser(prog="selector-app", ...)`，而包名/命令已是 `aquest`。
- **影响**：`aquest --help` 的 usage 行显示 `selector-app`，与文档、包名不一致。
- **建议**：改成 `prog="aquest"`，顺手补 CLI 的 `--version`。
- **工作量**：S

### E-6【P2】Docker 健康检查的 60 分钟宽限期掩盖真实启动失败

- **证据**：`Dockerfile:72-73` `--start-period=3600s --retries=3`；注释已说明这是为整库压缩留的余量。
- **影响**：真正的启动失败也要等满 60 分钟才被标红；`depends_on: service_healthy` 的 worker 会长时间卡在 Created。
- **建议**：把"压缩中"写成显式状态文件/端点，健康检查区分"正在压缩"与"已卡死"；或把压缩挪到容器启动前的独立步骤。
- **工作量**：M

### 7.7 其余模块的抽样结论

以下模块本次做了结构与关键路径抽查，**没有发现新的 P0/P1**，只留两条结构性观察（不单独编号，避免与上面的清单重复计数）：

- **筛选任务（`aquest/screening`）**：`ScreenJobRunner` 有 `max_results`、`_evict_if_needed_locked`、互斥组与协作式取消（`screening/jobs.py:155-271`），没有任务状态无限增长的问题。
- **条件研究 / 个股研究 / 波段研究**：三者都做了内存预检（`factor_test/panel.py:82-98`、`swing_research/service.py:128-142`），失败会给出可执行文案。可优化点是编排骨架重复：`condition_research/service.py:161` 的 `run` 约 395 行、`individual_research/service.py:149` 的 `run` 约 406 行、`swing_research/service.py:237` 的 `indicator_study` 约 272 行，都在各自实现"准备 → 切分 → 进度 → 落库"；可参考 S-6 的做法抽公共骨架。
- **候选库 / 方案 / 分组（`candidate_library`、`screen_presets`、`research_presets`、`stock_groups`）**：路由很薄，统一走 `store_guard`，未发现越权或路径问题。
- **路由访问器重复**：14 个 router 各有一份 `_service(request)`（`grep` 可数），可以合并到 `web/routers/_deps.py`；属于纯整理，不急。

---

## 八、建议的修复顺序

### 第 1 批：低风险、立刻能做（1~2 天）

1. D-2 自动同步/清缓存统一失效两份缓存（S）
2. D-3 `delete_bars` 只更新受影响标的（S）
3. D-4 合并失败保留分片（S）
4. D-5 合并前去重（S）
5. W-6 清缓存接口改调统一入口（S）
6. B-2 年化短样本返回 `None`（S）
7. F-3/F-4/F-5/F-6 前端轮询/刷新的 token 守卫（S×4）
8. W-13 CORS 补 `PUT/PATCH`（S）
9. E-5 CLI `prog`（S）

### 第 2 批：需要设计但影响大（1 周）

1. D-1 `state.duckdb` 纳入备份（M）
2. D-6 备份校验 + 空间预检（M）
3. D-8 指标缓存独立锁（M）
4. W-1/W-2 路径白名单（S~M）
5. W-4 请求体/解压上限（M）
6. B-1/B-3 指标口径统一（M）
7. F-1/F-2 请求超时 + KeepAlive 轮询治理（M）
8. W-9 去掉导入期副作用（M）

### 第 3 批：结构性（按需排期）

1. B-4 回测引擎单一路径 + 属性对拍（L）
2. B-5 涨跌停暴露度报告（M）
3. S-1 任务状态 owner 守卫（M）
4. W-3 `/entries` 分页/ETag（M）
5. S-6 / F-14 巨型文件拆分（L）
6. F-16 前端 lint（M）

---

## 九、建议补充的回归测试

| 测试 | 目的 | 对应问题 |
| --- | --- | --- |
| `test_state_database_backup_roundtrip` | 备份含 `state.duckdb`，恢复后池/跟踪/任务不倒退 | D-1 |
| `test_auto_sync_invalidates_all_caches` | 自动同步后两份缓存都清空 | D-2 |
| `test_delete_bars_only_bumps_affected_instruments` | 删 20 只票不改变其它标的 `updated_at` | D-3 |
| `test_merge_online_stages_deduplicates` | 重复 `(market,code,date)` 不触发唯一约束 | D-5 |
| `test_merge_failure_keeps_staging` | 合并失败后分片仍在 | D-4 |
| `test_backup_rejects_truncated_file` | 截断备份不被当成最新有效备份 | D-6 |
| `test_annual_return_none_for_short_sample` | 1~5 个净值点不给年化 | B-2 |
| `test_entry_list_etag_and_limit` | 列表支持条件请求与上限 | W-3 |
| `test_cli_export_import_roundtrip` | CLI 入口与往返 | E-1 |
| `test_local_import_rejects_path_outside_root` | 路径白名单 | W-1 |
| 前端：`pool-simulations.spec.ts` 定时器 | 定时刷新不覆盖用户选择 | F-3 |
| 前端：`strategy-pool.spec.ts` 目标切换 | 旧目标响应不覆盖新目标 | F-5 |

---

## 十、已核对为健康、不建议改动的部分

以下内容本次重点看过，实现与注释/文档一致，**不建议**在本次修复中改动：

- **worker token 鉴权**：`secrets.compare_digest`，未配置时 fail-closed 返回 503，token 文件权限 `0o600`（`web/routers/strategy_worker.py:74-89`、`app_settings.py:57-61`）。唯一小隐患是 `O_CREAT|O_TRUNC` 无 `O_EXCL`（两进程同时首启会互相覆盖），可顺手加。
- **SQL 注入面**：表名走 `_require_asset_table` 白名单（`market_data/store_history.py:127`），其余查询参数化；未发现用户输入拼接表名/排序字段。
- **价格口径**：库里只存 raw，除权在计算期用事件表消除（`store_base.py:52-62`），实现与文档一致。
- **两套回测引擎的对拍**：`tests/unit/test_fast_portfolio_sim.py` 已覆盖原实现/JIT/纯 Python 三条路径的逐字段相等，本次只建议扩大随机场景，不建议删除 Python 实现。
- **全局错误映射**：`web/app_errors.py` 的 409/422/500 映射正确，未发现"500 被映射成 200"的处理器缺陷；SSE 是唯一例外（W-5）。
- **前端 XSS**：全仓没有实际使用 `v-html`（`HighlightText.vue` 的注释解释了为什么不用），未发现注入面。

---

## 十一、第一批修复记录（2026-12-01）

第一批 9 项已全部落地，验证结果：

- Python：`ruff`、`mypy` 通过；`pytest` 2037 项通过，行覆盖率 86.61%。
- 前端：`vue-tsc`、`vite build` 通过；`vitest` 819 项通过。
- 新增回归测试 6 个（见下表），并补了 2 个前端用例。

| 条目 | 状态 | 落地内容 |
| --- | --- | --- |
| D-2 | 已修 | `AutomaticMarketSyncScheduler` 接受 `indicator_caches`，自动同步逐份清理；`app.py` 传入 `app.state.indicator_caches`。 |
| W-6 | 已修 | `DELETE /market-data/indicator-cache` 改调 `_invalidate_indicator_cache()`，两份内存缓存一起清。 |
| D-3 | 已修 | `delete_bars` 先收集本次删到的 `(market, code)`，`_refresh_instrument_coverage()` 只重算这些标的；不再全表改写 `updated_at`。 |
| D-4 | 已修 | 合并失败时保留分片目录并打 warning；成功路径与下载前失败仍按原逻辑清理，`cleanup_stale_staging` 24h 兜底。 |
| D-5 | 已修 | `_staged_online` 建表时按 `(market, code, trade_date, price_basis)` 取 `row_number() = 1`，保留最后导入的一行。 |
| B-2 | 已修 | `PerformanceAnalyzer` 在收益点 <20 时 `annual_return = None`；`_empty_metrics()` 同样不再用 0 冒充；报告链路 `_finite_number()` 支持 `None`。 |
| F-3 | 已修 | 模拟盘定时刷新改走 `refreshDetail()`：不递增用户请求序号，且只在 `detail.id` 未变时应用。 |
| F-4 | 已修 | 模拟盘列表刷新加 `listRequest` 序号。 |
| F-5 | 已修 | 策略池 `refreshPage()` 加 `pageRequest` + 目标一致性守卫。 |
| F-6 | 已修 | 补齐任务轮询加 `backfillPollToken`，卸载/接管后不再写 `activeJob`。 |
| W-13 | 已修 | CORS 允许方法补 `PUT`、`PATCH`。 |
| E-5 | 已修 | CLI `prog` 改为 `aquest`。 |

**新增回归测试**：`test_auto_sync_invalidates_the_cache_and_precomputes_incrementally`（改为两份缓存）、`test_clearing_indicator_cache_clears_every_instance`、`test_delete_bars_only_bumps_affected_instruments`、`test_merging_stages_deduplicates_overlapping_keys`、`test_merge_failure_keeps_staged_files_for_retry`、`test_annual_return_is_none_for_short_samples` / `…after_enough_samples`；前端 `PoolSimulationsPage.spec.ts` 与 `StrategyPoolPage.spec.ts` 各 1 条竞态用例。

**已知连带影响（下一批处理）**：`strategy_discovery` 的资格判定仍要求 `annual_return` 是有限数。自定义研究窗口短于约 21 个净值点时，年化变成 `None`，会得到“没有找到满足约束的策略候选”而没有任何解释。建议下一批二选一：在该路由入口校验每段窗口的最小交易日数并明确报错；或让 `evaluation._passes()` 在年化缺失但 `sharpe`/成交数可用时放行，并在结果里标注“年化样本不足”。现有测试把合成数据扩到 400 天，避免用短窗口掩盖这条路径。

---

## 十二、第二批修复记录（2026-12-01）

第二批完成 7 项、部分完成 1 项、主动延后 1 项。验证结果：

- Python：`ruff`、`mypy` 通过；`pytest` 2052 项通过，行覆盖率 86.64%。
- 前端：`vue-tsc` 通过；`vitest` 822 项通过。

| 条目 | 状态 | 落地内容 |
| --- | --- | --- |
| D-1 | 已修 | `create_database_backup()` 增加 `state_database_path`：行情库与状态库按同一时间戳成对备份；`_backup_file()`/`cleanup_backups()` 自动带上 `state.duckdb`；清理时删除配套状态库备份与孤立状态库备份。 |
| D-6 | 已修 | 备份先写 `.partial`，用只读 DuckDB 连接执行 `PRAGMA database_size` 校验后再原子改名；复制前检查可用空间（文件大小 ×1.05 + 8 MiB），失败不会留下半份备份。 |
| D-8 | 已修 | 指标缓存 SQLite 改用独立的 `_CACHE_WRITE_LOCK`，不再借用行情库 `_WRITE_LOCK`；预计算/prune 期间行情读写不再排队。顺带给 `prune_stale_generations()` 补 `_require_writer()`（D-9 的一部分）。 |
| W-1/W-2 | 已修 | 新增 `market_data/paths.py`：`ensure_local_path()` 将路径 `resolve()` 后校验是否位于允许根目录；默认 `/data`、`/host`、cwd、`~/vipdoc`、`AQUEST_VIPDOC_PATH`、`AQUEST_DATA_DIR`，可用 `AQUEST_LOCAL_DATA_ROOTS` 覆盖。`vipdoc_path` 与 5 个路由的 `universe_file` 都改走该校验；符号链接逃逸也会被拒绝。`.env.example` 已补该变量。 |
| W-9 | 已修 | `ensure_state_database()` 从 `create_app()` 移入 `lifespan`：`import aquest.web.app` 与普通 `create_app()` 不再建库/拷表，写盘只发生在真正启动时。 |
| B-1 | 已修 | 零下行波动 / 零回撤的 Sortino、Calmar 从 `999.0` 改为 `None`；报告链路原样透出 `None`，不再被当成真实数值参与候选比较。 |
| F-1 | 已修 | API client 默认 90 秒超时（`timeoutMs` 可按模块覆盖，传 0 关闭），内部 `AbortController` 中止请求；超时有独立文案。 |
| F-2 | 已修 | `useBackgroundPoll` 在 KeepAlive `deactivated` 时暂停、`activated` 时续跑，并用 `finally` 保证异常后仍会调度下一轮；`pollUntil` 新增 `shouldContinue`，行情页与公式选股页切走后不再以 1s/250ms 发请求，切回来继续等。 |
| W-4 | 部分完成 | 解压后总字节超过 8 GiB 的备份直接拒绝（`MAX_UNCOMPRESSED_BYTES`）；worker 跟踪快照超过 8 MiB、手动覆盖候选超过 1 MiB 返回 422。**未做**全局请求体大小中间件，留待下一批。 |
| B-3 | 延后 | 夏普/波动存在 252/250、`ddof` 0/1、是否扣无风险三处口径差异。统一会同时改变回测报告与模拟盘面板的历史数字，属于产品口径决策；建议先确定口径（推荐实际交易日数、`ddof=1`、rf 显式配置）再一次性迁移，避免分批改造成两套数字并存。 |

**新增回归测试**：`test_backup_includes_state_database_and_cleans_the_pair`、`test_backup_refuses_when_disk_is_full`、`test_backup_rejects_an_unreadable_copy`、`test_path_inside/outside_allowed_root`、`test_symlink_cannot_escape_the_allowed_root`、`test_universe_file_requires_an_existing_file_inside_the_root`、`test_create_app_defers_state_split_to_startup`、`test_zero_downside_and_drawdown_use_none_instead_of_sentinel`、`test_import_rejects_an_archive_that_expands_past_the_limit`、`test_api_payload_limits` 中的 4 条；前端新增 `aborts a hung request…`、`pauses while KeepAlive…`、`pollUntil pauses…` 3 条。

**后续去向**：W-4 全局 body 上限、S-1 owner 守卫已在第三批落地（见 §十三）；B-3 仍需先定指标口径，W-3 `/entries` 分页/ETag 属于 API 契约变更，另行排期。

---

## 十三、第三批修复记录（2026-12-02）

按「不需要先确认产品口径」筛选，完成 15 项、部分完成 1 项，分 8 次提交，避免多个改动挤在同一份文件里互相覆盖。验证结果：

- Python：`ruff`、`mypy` 通过；`pytest` 2068 项通过，行覆盖率 86.74%。
- 前端：`vue-tsc`、`vite build` 通过；`vitest` 826 项通过。

| 条目 | 状态 | 落地内容 |
| --- | --- | --- |
| D-9 | 已修 | `upsert_online_bars_many()` 补 `_require_writer()`，只读实例不再允许批量写入；补齐上一批已修的 `prune_stale_generations()`。 |
| D-10 | 已修 | 目录重试的单次请求超时收敛为「剩余预算」，45 秒预算不再被 150 秒默认超时一次耗尽。 |
| D-11 | 已修 | `is_throttling_error()` 不再把 timeout/超时算作限流，避免 DNS 抖动导致请求间隔翻倍与限流误报。 |
| B-9 | 已修 | `fast_sim._build_inputs()` 遇到空行情序列直接跳过该标的，不再抛 `IndexError` 后静默回退另一套引擎。 |
| B-10 | 已修 | 新旧策略全区间复核失败改为保留旧策略，与验证段的「无法判定」方向一致。 |
| B-12 | 已修 | 指标预计算改用 `inspect.signature` 判断批量读取是否支持窗口参数；真实 `TypeError` 不再悄悄换成全历史口径。 |
| W-4 | 已修（补全） | 新增纯 ASGI `BodySizeLimitMiddleware`：默认 16 MiB，1 GiB 的备份导入路径豁免；`Content-Length` 与流式接收双重检查，超限返回 413。上一批已修解压体积与字段级上限。 |
| W-7 | 已修 | `/data-transfer/manifest` 改用 `SELECT COUNT(*)`，不再为了计数流式读全表并 JSON 解码。 |
| W-8 | 部分完成 | 备份导出响应不再回传服务器临时路径。**未做**任务失败原文脱敏：需要同时确定 `error_code → 用户文案` 映射与日志口径，避免把可操作的业务错误也抹掉。 |
| W-11 | 已修 | 策略池路径参数统一 `Literal["SH","SZ"]`、`^\d{6}$` 与 `version_id` 长度约束；非法值现在由 OpenAPI 层 422 拦下。 |
| S-1 | 已修 | 任务状态/结果写入改为条件 `UPDATE ... WHERE status='running' AND worker_id=? RETURNING`；旧 worker 的过期读不能覆盖被接管后的新属主。 |
| W-5 | 已修 | 本地行情接口把 `ValueError` 留作 422，IO/DuckDB 故障改为 503 + 固定文案并记日志；SSE 错误事件带 `invalid_input` / `internal_error`，前端按 code 映射 400 / 503。 |
| W-10 | 已修 | `LocalDayImportService` 在 `create_app()` 装配；策略池任务状态缓存改为按 app 实例持有，取消成功后主动清除。 |
| E-4 | 已修 | `.env.example` 补齐 `AQUEST_DATA_DIR`、`AQUEST_VIPDOC_PATH`、worker 通信、研究资源与面板内存上限等 10 个变量；新增校验测试防止再次漂移。 |
| F-9 | 已修 | 策略池大列表改 `shallowRef`；模拟盘图表极值改用单次遍历 `extent()`，避免 10 万级点数触发 spread 调用栈上限。 |
| F-12 | 已修 | 策略池状态类型去掉 `| string`，同时把真实存在的 `insufficient_history`、`held_stale`、`cancelling` 补成字面量；后端新增状态时编译期会报错。 |

**本批提交**：

```
d2aee21 fix: 收紧同步适配器的只读、超时与限流口径
f28dfdd fix: 修复空上下文回退与复核失败方向
193b67c fix: 限制请求体大小并收紧 Web 输入边界
76a93ef fix: 任务写入增加 owner 与状态条件守卫
cb10c88 fix: 区分本地行情与流式的参数错误和服务端故障
4992b63 fix: 把共享状态收归 app 实例并主动失效取消缓存
4a98ed1 docs: 补齐环境变量示例并加同步校验
a539bf5 refactor: 收紧策略池状态类型并降低大数组开销
```

**新增/扩展回归测试**：`test_timeouts_are_not_counted_as_rate_limiting`、只读批量写入、空行情上下文、新旧策略复核失败、`_reader_accepts_window`、请求体上限与路径参数校验、owner 竞态（模拟 SELECT/UPDATE 之间被接管）、本地行情/流式错误分类、`app.state` 隔离与取消失效、环境变量同步校验、`extent()` 大数组用例；前端新增 `internal_error` 帧的 503 映射。

**主动延后（需要口径确认或结构性设计）**：

- **口径/产品决策**：B-3 指标年化与夏普口径、B-5 涨跌停暴露度、B-7 盘中顺序、B-8 float32 相等容差、B-13 `avg_holding_days` 改名、S-3 失败率阈值、S-5 `degraded` 状态文案、F-8 详情页是否自动建任务。
- **API/UX 契约**：W-3 `/entries` 分页/ETag、W-12 响应模型、F-7 详情页统一 client、F-10 错误态对象、F-13 localStorage 封装、F-15 条件行稳定 key。
- **结构性/环境**：B-4 单回测引擎、S-2 进程池取消、S-4 stale 周期清扫、S-6 / F-14 巨型文件拆分、W-8 任务错误脱敏、E-1 危险路径补测、E-2 `ruff py314`（会触发 40+ 条 UP 自动修复，适合单独一次机械迁移）、E-3 在 Python 3.14 下重编锁、E-6 Docker 健康检查状态化、F-16 前端 lint。

---

## 十四、待确认口径清单与推荐做法（2026-12-02）

> 用法：A 组会改变**历史数值、对外契约或产品行为**，必须先确认；B 组是我为了先落地而暂定的参数，建议复核但不阻塞；C 组不需要口径，可直接继续。回复时按编号给「同意 / 改成 X」即可，未回复的 A 组条目默认不动。

### A. 需要你拍板

#### A1 · B-3｜夏普 / 波动 / 年化的唯一口径（优先级最高）

- **决策点**：① 年化天数用固定 252 还是区间内实际交易日数；② 标准差 `ddof=0` 还是 `ddof=1`；③ 是否扣无风险利率、默认值多少；④ 统一后是否允许历史数值变化。
- **现状**：`backtest/performance.py:17,63-68` = 252 + `np.std(ddof=0)` + 可配 rf；`strategy_pool/simulation_metrics.py:23,247-253` = 250 + `statistics.stdev(ddof=1)` + 不扣 rf。同一策略在回测报告与模拟盘面板的夏普必然不同。
- **我的推荐**：抽 `aquest/metrics.py` 作为唯一实现；固定 `TRADING_DAYS_PER_YEAR = 252`（业界惯例，便于跨期比较），`ddof=1`（样本标准差），`risk_free_rate` 显式配置且默认 `0.0`；两处都调用它。已落库的 `full_period` 指标加 `metrics_version`，旧值保留但前端标注"旧口径"，避免新旧数字混排。
- **备选**：以模拟盘口径为准（250 / ddof=1 / 不扣 rf），改动最小，但 250 缺乏依据且与主流回测工具不一致。
- **影响面**：回测报告、策略池排序、模拟盘面板、风险优化历史。需要一次口径迁移 + 抽样 20 只标的的迁移前后差异报告。
- **若暂不确认**：维持现状，两个页面的夏普继续对不上。

#### A2 · B-7｜同一根 K 线内的风控触发顺序

- **决策点**：移动止盈是否允许用「当日 high 更新后的最高价」+「当日 low」在同一根 bar 内判定触发；止损与止盈同时命中时谁优先。
- **现状**：`portfolio_backtest/fast_sim.py:153-172`（`simulation.py:1096-1097` 同款）先抬 `pos_highest` 再判 `low`，等于假设"一定先创新高再回落"。
- **我的推荐**：**保守口径**——移动止盈只用 T-1 及之前的 `pos_highest`，当日 high 在收盘后才并入；同 bar 内止损优先于止盈；报告 metadata 写 `intrabar_policy: conservative`。同时跑一次"激进 vs 保守"敏感性对比，把收益差分布放进报告，让口径变化可量化。
- **备选**：保持现状，但在报告与候选质量里显式披露"bar 内顺序乐观"，并给策略池排序加敏感性标记。
- **影响面**：所有带 trailing stop / ATR 止盈的候选收益、寻优结果、历史榜单；需要两套实现逐笔对拍。

#### A3 · B-5｜涨跌停 / 成交量冲击算不算"可交易绩效"

- **决策点**：先只做诊断，还是直接改成交模型；"不可成交"的判定口径（板块 ±10%/±20%、一字板、零成交量 bar）；是否把不可成交笔数纳入收益与排序。
- **现状**：`portfolio_backtest/models.py:52-54` 自述不模拟涨跌停撮合、停牌成交限制或成交量冲击；`fast_sim.py:598-611,716-742` 按开盘价成交，滑点只是固定每股金额。
- **我的推荐**：**两阶段**。阶段 1 只加诊断字段 `unfillable_buys / unfillable_sells / unfillable_ratio / limit_locked_bars`，不改成交价、不进排序，报告与候选质量卡片展示为"可成交率暴露度"；阶段 2 等你看到真实暴露度后再决定是否重放涨停买不进 / 跌停卖不出。
- **备选**：直接改成交模型，收益会大幅重算，策略池榜单整体洗牌。
- **影响面**：阶段 1 零数值变化；阶段 2 改变所有策略收益。阶段 1 用历史涨停日样本核对计数即可验收。

#### A4 · B-6｜ST / 退市过滤的历史口径

- **决策点**：接受"按当前名称剔除、含前视"并披露，还是投入做历史名称快照 / 财报期驱动的 ST 区间。
- **现状**：`market_data/risk_warning.py:1-11` 明确说行情库只有当前名称；`portfolio_backtest/context.py:501-514` 据此剔除，`excluded_st` 已算出但没进报告。
- **我的推荐**：短期把 `excluded_st` 的**数量与名单**写进报告和候选记录，UI 标注"按当前名称剔除，含前视"；长期若公告数据可用，建按生效日期的 ST 区间表，回测按当时状态过滤。排序不做补偿。
- **影响面**：短期零数值变化；长期会改变历史样本集与收益。

#### A5 · B-4｜两套回测引擎，哪个数字算数

- **决策点**：生产只保留 `fast_sim`，还是把 Python 状态机当权威；内核异常时允许静默回退还是直接失败。
- **现状**：`fast_sim.py:1441-1447` 超出 `_MAX_CELLS` 返回 `None`、`:1470-1475` 任意异常也回退，调用方改走 `simulation.py`；结果取决于标的数 × 窗口长度。
- **我的推荐**：生产只走 `fast_sim`；Python 实现降级为测试基准，不参与生产；任何内核异常**直接失败并告警**，不静默回退；报告 metadata 写 `engine`；把现有对拍升级为随机行情 × 随机规则的属性测试（逐笔 `size/price/pnl/挂单` 全等）。
- **备选**：保留回退，但把 `engine=python_fallback` 写进报告与任务结果，前端提示本次结果来自另一套实现。
- **影响面**：超大窗口可用性、结果一致性、对拍测试规模。

#### A6 · B-13｜`avg_holding_days` 的单位

- **决策点**：保留自然日但改名，还是统一成交易日；旧字段如何兼容。
- **现状**：`portfolio_backtest/report.py:451-453` 是自然日；`models.py:91-95` 的 `max_hold_days` / `cooldown_days` 是交易日，注释自己写"两者数值不可直接比较"。
- **我的推荐**：新增 `avg_holding_trading_days`（与策略参数同口径），旧字段改名 `avg_holding_calendar_days` 并保留一个过渡期，schema 加 `holding_days_unit`；前端优先显示交易日值，自然日值作为次要信息。
- **备选**：只改文档不加字段（改动最小，但"最长持有 5 天却显示 7.2 天"仍在）。
- **影响面**：报告 / API 字段、前端展示、历史记录兼容。

#### A7 · B-8｜float32 缓存与精确相等的容差

- **决策点**：容差阈值、值列是否升回 float64、是否接受缓存版本失效重算。
- **现状**：`indicators/cache.py:55-57` 用 `np.float32`；`formulas/indicator_two.py:77`、`formulas/technical.py:305` 用 `==`。影响目前是**待验证**，不是已证实线上错误。
- **我的推荐**：先写 1000 组随机数据的"预热 vs 冷算"对拍，确认是否真的翻转；若会，相等判定改 `np.isclose(rtol=0, atol=1e-6)`（两位小数价格足够），并把值列升到 float64（信号仍是 bool，体积影响可控），缓存加版本号触发一次全量失效。
- **备选**：只加容差、不改存储（改动小，但复权价边界仍可能不一致）。
- **影响面**：缓存格式、命中率、一次重算开销。

#### A8 · S-3｜部分失败何时不算"完成"

- **决策点**：失败率阈值、`partial` 还是 `failed`、前端是否强制阻断据此调仓。
- **现状**：`strategy_pool/tracking_runner.py:721-741,989-996` 单组失败只累加 `failed` 并置 `holding_snapshot_complete=False`，任务整体仍 `completed`。
- **我的推荐**：`failed_symbols > 0` 且（`failed/total > 5%` 或整批失败）→ 状态 `partial`；payload 带 `partial=True, failed_symbols, failed_ratio`；前端信号面板顶部红色提示并默认禁用"据此调仓"操作；阈值做成 `AQUEST_POOL_PARTIAL_FAILURE_RATIO` 可配。
- **备选**：只把布尔字段透出，不改状态（用户体验问题仍在）。
- **影响面**：任务状态机、前端、历史任务结果；需注入 `BrokenProcessPool` 与单组失败的集成测试。

#### A9 · S-5｜模拟盘何时算"已经坏了"

- **决策点**：连续失败次数 N、落后交易日数 N、状态名与文案、是否自动暂停。
- **现状**：`strategy_pool/simulations.py:984-990` 异常后写 `warning` 但状态不变，净值永久停更仍显示"运行中"。
- **我的推荐**：连续 3 次推进失败或落后 ≥3 个交易日 → `degraded`；列表/详情置顶"净值已停止更新 N 个交易日"，`equity` 末行带 `stale_days`；**不自动暂停**（避免静默停盘），但对比基准与上线后衰减判定跳过 degraded 盘。
- **影响面**：模拟盘状态字段、调度器、前端展示。

#### A10 · F-8｜打开详情页要不要自动排任务

- **决策点**：自动初始化 vs 显式按钮；页面关闭后任务是否继续。
- **现状**：`pages/StrategyPoolDetailPage.vue:141-151` 无账户快照就自动 `POST /strategy-pool/jobs`，之后最多 120×1.5s 串行 GET，轮询不随切页停止。
- **我的推荐**：改成显式"初始化模拟账户"按钮 + 跨页面 in-flight 去重（同一 version 只排一次）；轮询改 `pollUntil` 并在页面失活时暂停。任务本身继续由后端跑完。
- **备选**：保留自动但加去抖与可见提示"正在初始化"。
- **影响面**：前端交互、任务队列负载。

#### A11 · W-3 / W-12｜列表接口的响应契约

- **决策点**：`/entries` 能否改变响应形状；是否引入 ETag / keyset 分页；老前端兼容期多长。
- **现状**：`web/routers/strategy_pool.py:316-330` 无 `limit/offset`，一次回 3,000~4,000 行约 10 MB；`local_data.py:46-54` 的 `{"data":[items], "meta":{...}}` 与其它接口的 `{"data":{"items":[...],"total":n}}` 不一致；只有 26/174 个路由声明 `response_model`。
- **我的推荐**：先做**非破坏性**第一步——加 `ETag` / `If-None-Match` 与 `limit/offset`，响应体保持现有数组，总数放响应头；确认后再引入统一的 `{data:{items,total}}` 包装并给前端一个版本开关。W-12 只给核心读取路径补 Pydantic 响应模型，不强求全量 174 个路由。
- **备选**：直接改包装（一次到位，但要同步改所有调用方与 E2E）。
- **影响面**：前端请求层、缓存、E2E、OpenAPI。

#### A12 · W-8｜任务错误哪些能原文给用户

- **决策点**：业务错误（"行情不足""参数不合法"）与内部错误（路径、SQL、栈）的边界；是否保留 `error_code → 文案` 白名单。
- **现状**：备份响应已不再回传服务器路径（第三批已修）；任务失败仍是 `TaskFailedError(state.error)` 原文直出。
- **我的推荐**：后端按 `error_code` 白名单映射，白名单外统一"任务执行失败，请查看任务记录"；原始异常只进日志；`TaskFailedError` 增加 `public` 标志，业务校验错误显式置 `public=True`。
- **影响面**：错误提示文案、排障方式（日志仍完整）。

#### A13 · E-2 / E-3 / E-6｜工具链与部署口径

- **E-2**：`ruff target-version` 是否从 `py310` 升到 `py314`。实测会触发 40+ 条 UP 自动修复（`datetime.UTC` 等）。**推荐**：单独一次机械提交完成，不混在业务修复里；若不接受就保持 `py310` 并在 `pyproject.toml` 注明原因。
- **E-3**：是否允许在 Python 3.14 下重编 `requirements.txt`（会改 wheel/hash）。**推荐**：允许，并加一条 CI 一致性检查；重编前先确认 CI 镜像已是 3.14。
- **E-6**：Docker 健康检查 60 分钟宽限期是否改为状态化。**推荐**：`/healthz` 增加 `status: compacting`，worker 的 `depends_on` 改用 `service_started`，把"压缩中"与"卡死"区分开；或把压缩挪到容器启动前的独立步骤。

### B. 已落地、但阈值由我暂定（建议复核，不改也能跑）

| 参数 | 现值 | 依据 / 备选 | 需要你确认的点 |
| --- | --- | --- | --- |
| B-2 年化最小样本 | 20 个收益点 | 与 `RISK_SAMPLE_MIN_DAYS=20` 对齐；备选 10 / 60 | 自定义研究窗口 <约 21 个净值点时 discovery 会"没有候选"，是否接受，还是改为入口显式报错 |
| W-4 请求体上限 | 16 MiB | 备份导入路径豁免；备选 32 MiB | 是否有超大 but 合法的单次 JSON 请求 |
| W-4 解压上限 | 8 GiB | 上传 zip 上限 1 GiB；备选 16 GiB | 你的整库备份实际解压体积 |
| W-4 worker 快照 / 候选 | 8 MiB / 1 MiB | 正常快照几十 KB | 是否有异常大的候选规则树 |
| F-1 请求超时 | 90 秒 | 冷缓存回测与 10 MB 列表；备选 120 秒 / 0 关闭 | 慢机器上整表加载是否会超 |
| W-11 路径白名单默认根 | `/data`、`/host`、cwd、`~/vipdoc` 等 | 可用 `AQUEST_LOCAL_DATA_ROOTS` 覆盖 | 是否要收紧成只允许 `/data` |
| W-10 任务状态缓存 | TTL 4 秒 / LRU 8 | 沿用原值，第三批只改作用域 | 取消后是否要立即失效（已做） |

### C. 不需要口径、可以直接继续

- **正确性**：S-2 进程池取消（`shutdown(wait=False, cancel_futures=True)` + 子进程 Event）、S-4 独立 stale 清扫、D-7 跨进程维护锁、B-11 写 `full_period: None` + `full_period_error`（若接受这个字段名）。
- **前端整理**：F-7 详情页统一 client、F-10 消息态对象、F-11 格式化函数收敛、F-13 localStorage 封装、F-15 条件行稳定 key、F-16 最小 ESLint 规则集。
- **结构**：S-6 / F-14 巨型文件按现有边界抽 composable、E-1 危险路径补测。

**最短决策路径**：如果只想回一轮，建议至少确认 A1、A2、A3、A8、A9（它们直接决定"哪个收益数字算数"和"什么时候该拦住用户"）；其余 A 组按推荐执行即可，B 组保持现值也不会阻塞。

---

## 十五、路线图评审结论与执行顺序（2026-12-02）

> §十四 作为修复路线图成立，但**不全部照原建议改、不一次上线**。用户评审后确定：会改变交易结果的项先试验，再决定是否切换默认行为。

### 硬约束

提速、统一口径、收敛回测引擎的改动，**不得改变入选策略、绩效或逐笔成交**。等价性判断必须比较逐笔成交、退出原因、换仓对象和净值，不能只看最终收益。这与 10 月 `risk_trials` 实测（1000 档会丢好参数）和内核决策（`_PendingSell.reason` 多原因拼接必须保留 Python 路径、不做有损转换）一脉相承。

### 对 §十四 的修订

| 项 | 结论 |
| --- | --- |
| A1 | 统一实现 / 252 / `ddof=1` / rf 默认 0 / 加版本均同意；**旧结果不覆盖，新旧口径不混排、不用于换策比较**。先量化对排名的影响（Top-N 重叠、名次变动分布）。「不混排」要落到后端资格判定与排序，不只是 UI。 |
| A2 | 先做保守版**对照**，比较逐笔成交、退出原因、换仓对象、净值；保守版是缺盘中顺序时的假设，**现行默认保留**。 |
| A3 | 先做诊断：涨跌停、无报价、委托量过大**分开统计**；日线只能提示疑似风险，不能证明委托实际成交，也不进排序。 |
| A4 | 先披露当前名称筛选的限制；长期补历史 ST 时还要核对**当时可选股票池是否含后来退市标的**，否则幸存者偏差仍在。 |
| A5 | **撤回「生产只走 fast_sim」**。区分「正常需要明细、内核不覆盖」与「原本支持但异常」；前者保留明确执行路径，后者记录实际引擎与回退原因。覆盖矩阵、逐笔对拍、性能都通过后再收敛生产路径。 |
| A6 | 新增自然日/交易日两个字段；过渡期保留 `avg_holding_days` 原语义，已有筛选与配置保持原口径。 |
| A7 | **撤回 `isclose` 顺手修复**：它会改变 `==`/`!=` 的规则含义。先对拍；若确实翻转，先验证 float64 能否恢复冷算一致性；要支持近似相等需定义独立操作符或公式版本。 |
| A8 | 5% 只是**默认警戒线**，还要看缺失的是谁：漏掉当前持仓的退出判断，0.1% 也不能当作「没有卖出信号」；买入榜不完整可阻止补仓；有独立完整依据的已知卖单可继续。 |
| A9 | 默认 3 次 / 3 个交易日告警、不自动暂停；**失败按不同应处理的交易日计，同日轮询重试不累加**；休市、等待首批信号、用户主动暂停分开显示；历史净值可看并标注截至日。 |
| A10 | 改显式按钮；**去重由后端按策略版本兜底**，前端只显示已有任务并暂停无效轮询。 |
| A11 | 先做 ETag；分页做成**可选参数**，旧调用保留原行为。前端若切分页，搜索/筛选/排序/全市场计数必须统一由服务端完成，避免把「当前页前五」当成「全市场前五」。 |
| A12 | 白名单保留用户能处理的具体文案（样本不足、状态库繁忙、行情未同步）；未知异常只给通用提示 + 任务 ID，现场信息留日志。 |
| A13 | 拆独立提交；健康检查区分**进程已启动**与**服务已就绪**；worker 仍要等迁移与必要维护结束再领任务，避免为解除启动等待反而增加库锁冲突。 |
| B | 20 个收益点门槛**先保留**；入口显式报错已在 `6b61b9b` 落地，暂不改成「缺年化就按夏普放行」（会改变候选资格）。其余阈值看日志与命中率再调。 |
| C | 分批做，优先跨进程维护锁、取消与过期回收、全区间回放失败原因；**取消与回收一起验**，确保迟到结果不覆盖新任务、仍在续租的任务不误回收。大文件拆分最后且独立提交。 |

### 执行顺序

0. **验收夹具**（可与第 1 批并行、不改生产行为）：固定 golden 数据集 + 逐笔全等 + 策略哈希 / Top-N 一致，把硬约束变成 CI 门禁；A1/A2/A5/A7 的试验都跑它，避免「先试验」退化成人工判断。
1. **任务与数据可靠性**：D-7 跨进程维护锁、S-2 取消、S-4 过期回收、B-11 全区间失败原因。
2. **诊断与可观测性**：A3 可成交率暴露度、A4 披露、A12 错误文案、A11 ETag；并补**风控寻优 / 换策复核 / 进度上报 / 落库等待**四段耗时。埋点先定边界避免重叠：落库等待拆 DuckDB 锁等待 vs 序列化/网络，进度上报拆内存更新 vs 写库；建议任务级 `phase_durations_ms` 聚合 P50/P95 进 `JobState.metadata`，不改任何回测数值。现有只有逐股 `stage_durations_seconds`（`strategy_pool/service.py:606-630`）。
3. **会改变交易结果的口径试验**：A1/A2/A5/A7 等统一走影子开关（默认 off，同一输入同时产出 baseline 与 variant 差异摘要，只写报告/日志，不写主结果、不参与排序），逐项单独提交后再评估是否切默认。

### 已核实与残余缺口

- `6b61b9b`（寻优提交前提示窗口样本不足）确为当前 HEAD 祖先，按 `MIN_ANNUALIZED_SAMPLE_DAYS + 1` 校验 search / validation 窗口，与评审描述一致。
- HEAD 另有 `ec43d18`（压缩维护保留最近一套双库备份）与 `f7016cc`（版本 0.3.0 + CHANGELOG），属于并行落地；`ec43d18` 补的是压缩路径的成对备份，§十二 D-1 记录的是 `create_database_backup` 路径，两者不冲突。
- 残余缺口：`_validate_annualization_windows()` 用**全市场日期并集**校验且只覆盖 search / validation（代码注释已承认「够天数也不保证个股有足够样本」），新股 / 长期停牌标的仍可能通过入口后因年化 `None` 被资格判定淘汰；holdout 段也未校验。建议归入第 1 批：补个股实际样本数与 holdout 的提示，避免再次出现「没有找到满足约束的策略候选」的误导。

---

## 十六、第四批修复记录（2026-12-02）

按 §十五 的执行顺序推进，**只做已定且不会改变入选策略 / 绩效 / 逐笔成交的项**；会改交易结果的口径试验（A1/A2/A3 第二阶段、B-5/B-7、B-8 口径切换）一律未动。分 12 次提交，避免同一份文件被多处改动互相覆盖。

### 验证结果

- Python：`ruff`、`mypy` 通过；`pytest` 2098 项通过，行覆盖率 86.81%。
- 前端：`vue-tsc`、`vite build` 通过；`vitest` 826 项通过。

### 落地内容

| 批次 | 条目 | 内容 |
| --- | --- | --- |
| 可靠性 | B-11 | 全区间回放失败写 `full_period: None` + `full_period_error`（稳定错误码，原文只进日志），补算失败也会落库；任务结果新增 `full_period_failures`，不再把「没算出来」当成 0 收益。 |
| 可靠性 | S-4 / S-2 联验 | 新增 `StaleJobSweeper` 独立周期回收，`recover_stale_running` 的两次查询收敛成 `heartbeat_at < ?`；联验覆盖「续租中不误回收」「回收→新 worker 接管→旧 worker 迟到写入被 owner 守卫拒绝」。 |
| 可靠性 | D-7 | 新增 `maintenance_lock.py`：所有行情库写会话持共享 `flock`，`swap_in_compacted_database` 持排他锁 + `.maintenance` 标记；拿不到锁记为 `skipped/busy` 而不是 `failed`，不换活库文件。 |
| 可观测性 | 四段耗时 | `PhaseTimings` 采集风控寻优（`stage_durations_seconds.risk_search`）、换策复核、进度上报、落库等待，P50/P95 随每次进度上报进 metadata，任务结果也带一份；纯观测，不参与任何评分。 |
| 可观测性 | A5 | 两条回测生产路径**保持不动**；`jit.last_outcome` + `classify_outcome` 把回退分成 `unsupported`（明确执行路径，含 `checkpoint_unsupported` / `details_requested`）与 `error`（`kernel_error`），模拟结果写 `engine` / `engine_outcome` / `engine_outcome_kind`。覆盖矩阵与逐笔对拍仍留作收敛生产路径的前置条件。 |
| 已定小项 | A6 | 新增 `avg_holding_calendar_days` 与 `avg_holding_trading_days`；`avg_holding_days` 保留自然日原语义，所有筛选/配置口径未改；无资金曲线日期时交易日字段为 `None`。 |
| 已定小项 | A7 | 新增 float32 预热/冷算对拍（两位小数价格 + 复权因子、HHV 相等与 `change == 0`）。**当前样本未复现布尔信号翻转**，因此不改 `==`、不引入 `isclose`，也不动缓存 dtype；若日后复现，先验证 float64 再谈独立操作符。 |
| 已定小项 | A10 | 详情页去掉自动排任务，保留显式「初始化该股模拟账户」按钮并暂停切页后的无效轮询；后端按 `market + code + objective + version_ids` 复用已有任务，返回 `deduplicated=True`。 |
| 已定小项 | A11 | `/entries` 加弱 ETag（条目 `updated_at` + 跟踪版本 + 最新收盘价共同参与），命中 `If-None-Match` 返 304；响应形状与分页行为不变，**未引入分页参数**（等服务端排序/计数方案一起做）。 |
| 已定小项 | A12 | `TaskFailedError` 支持 `error_code` / `public` / `job_id`；白名单与受控关键词保留可操作文案（样本不足、窗口不足、无成交明细、状态库忙、行情未同步等），未知异常只给通用提示 + 任务 ID，原文进日志。 |
| 已定小项 | A13（第一步） | 新增 `/readyz`，把「进程已启动」(`/healthz`) 与「状态库拆分 / 池表 / 模拟盘 / 启动期缓存维护完成」分开；阶段状态写在 `app.state.readiness`。 |

### 关键结论：这批没有改变任何交易结果

- A5 只加记录字段，`assert_same` 的逐笔对拍与 66 条 fast_sim 用例全部通过；生产仍按形态在两条路径间择一，未收敛。
- A6 只增加字段，旧字段语义与全部筛选/配置不变；因新增字段在 `summary_only` 模式不可计算，相应回归用例已显式允许该字段为 `None`。
- A7 对拍通过，缓存 dtype 与 `==` 规则均未改。
- A1/A2/B-3 等会改数字的试验按约定全部留到下一轮，且需要先有 §十五 的第 0 批验收夹具。

### 本批提交

```
5a1704b fix: 全区间回放失败留下明确原因与任务统计
5526e41 fix: 过期任务按心跳独立周期回收并联合验收迟到结果
9e53b26 fix: 维护换库加跨进程锁与写入禁入标记
2f61bc6 feat: 增量更新补四段耗时观测
4b29386 feat: 记录实际回测引擎与回退原因分类
ac71b51 feat: 持仓天数双口径字段与 float32 缓存对拍
6dad0d9 test: 适配持仓天数双字段在仅指标模式下的空值
d207891 feat: 策略池列表支持弱 ETag 条件请求
5e8f865 fix: 任务失败文案按白名单脱敏并带任务 ID
597a09a fix: 详情初始化改显式按钮并由后端按版本去重
9e63b72 feat: 新增 readyz 区分进程启动与服务就绪
ba429e9 fix: 保留业务校验失败文案并适配仅指标模式的交易日空值
```

### 仍需你确认后再动

- **会改变结果的试验**：A1 统一口径实现（先出排名影响报告）、A2 保守版 bar 内顺序对照、A3 第二阶段成交模型、B-5/B-7、B-8 若复现翻转后的 float64 切换。
- **阈值与状态语义**：A8 部分失败的失败率阈值与「漏掉持仓退出判断」的阻断规则、A9 `degraded` 的展示文案与按交易日计数细节、S-5 的具体状态机。
- **部署编排**：A13 第二步——worker 等待 `/readyz` 后再领任务、Dockerfile `HEALTHCHECK` 的 `start-period` 调整、supervisord 依赖；本轮只加了端点，没动 worker 与镜像配置，避免为了解除启动等待反而增加库锁冲突。
- **API 契约**：W-3 分页（需服务端统一搜索/筛选/排序/全市场计数）、W-12 响应模型、B-13 字段改名。
- **工程化**：E-1 危险路径补测、E-2 `ruff py314`（40+ 条机械修复，单独提交）、E-3 Python 3.14 重编锁、E-6 健康检查状态化、F-7/F-10/F-11/F-13/F-15/F-16 前端整理、S-6/F-14 大文件拆分。
- **第 0 批验收夹具**：固定 golden 数据集 + 逐笔全等 + 策略哈希 / Top-N 一致的 CI 门禁，是所有口径试验的前置条件，尚未落地。

---

## 十七、剩余待讨论项与建议（2026-12-02，第四批后复核）

> 以 `dc3b3fc` 的当前代码逐条核实，取代 §十六 末尾的简表。**已完成的不再列**：B-11、S-4/S-2 联验、D-7、四段耗时埋点、A5 引擎记录、A6/A7、A10/A11/A12、A13 第一步、W-8 任务错误脱敏。
> 不含 `docs/feature-backlog.md` §10 的既有待办，末尾单列。

### 1. 必须先拍板：会改变交易结果或产品行为

| 编号 | 待你决定的点 | 我的建议 |
| --- | --- | --- |
| **A1 / B-3** | 年化天数、`ddof`、是否扣无风险利率；旧结果怎么处理；跨版本能不能比较 | 抽 `aquest/metrics.py` 唯一实现，固定 252 / `ddof=1` / rf 默认 0 且可配；结果加 `metrics_version`。**先只出「排名影响报告」**（Top-N 重叠率、名次变动分布），不覆盖旧结果、不混排、不用于换策比较。等报告看过再谈切默认。 |
| **A2 / B-7** | 同一 bar 内先创新高还是先回落；保守版是否切默认 | 保守版做成默认 off 的影子对照，比较**逐笔成交、退出原因、换仓对象、净值**四项（不能只看最终收益）；现行默认不动。 |
| **A3 / B-5（第二阶段）** | 是否把涨跌停 / 成交量冲击写进成交模型 | 现阶段**只做诊断、不改模型**。日线只能提示「疑似不可成交」，不能证明某笔委托实际能否成交；是否重放涨停买不进 / 跌停卖不出，等真实暴露度数据出来再定。 |
| **A8** | 部分失败何时不算完成；5% 阈值够不够；哪些操作要被拦住 | 5% 只做默认警戒线，且做成可配；另外按「缺失的是谁」分：漏掉当前持仓的退出判断，0.1% 也不能当作「没有卖出信号」；买入榜不完整可阻止补仓；有独立完整依据的已知卖单可继续。需要 `failed_symbols` 从计数升级为名单 + 与持仓集合求交集。 |
| **A9 / S-5** | `degraded` 的判定粒度、文案、是否自动暂停 | 默认 3 次 / 3 个交易日告警、不自动暂停；**按应处理的交易日计，同一天轮询重试不累加**；休市、等待首批信号、用户主动暂停分开显示；历史净值可看并标截至日。 |
| **A5（收敛前置）** | 什么时候算「覆盖矩阵、逐笔对拍、性能都通过」，可以收敛到单一生产路径 | 先定通过标准（覆盖矩阵逐格有归宿 + 随机行情逐笔全等 + 性能不低于现行），并明确「正常需要明细」是保留路径而非回退。当前只加了 `engine` / `engine_outcome` 记录，**两条路径仍保留**。 |

### 2. 需要先定契约或部署编排

| 编号 | 待你决定的点 | 我的建议 |
| --- | --- | --- |
| **W-3** | `/entries` 能否改响应形状；分页上线顺序 | ETag 已落地。分页先做**可选参数**、旧调用保持原行为；前端真要切分页时，搜索 / 筛选 / 排序 / 全市场计数必须统一由服务端完成，避免「当前页前五」被当成「全市场前五」。需要定一个前端版本开关与兼容期。 |
| **W-12 / B-13** | 响应模型覆盖范围；`avg_holding_days` 旧字段何时弃用 | W-12 只给核心读取路径补 Pydantic 模型，不强求 174 个路由；B-13 新增字段已就位，**旧字段与已有筛选/配置保持原语义**，是否弃用、弃用周期由你定。 |
| **A13（第二步）** | worker 何时领任务、健康检查怎么改 | `/readyz` 已落地，但 worker 仍不等它、Dockerfile 仍是 `--start-period=3600s`、compose 仍是 `service_healthy`。建议新增就绪门闩，让 worker 等迁移与必要维护结束再领任务；`/healthz` 只表示进程活着。这步会改启动行为，需要一起确认，避免为解除启动等待反而增加库锁冲突。 |
| **E-2 / E-3 / E-6** | 是否接受工具链改动 | 三者都单独提交：E-2 `ruff py314` 会触发 40+ 条 `UP017` 等机械修复；E-3 在 Python 3.14 重编 `requirements.txt`（会改 wheel/hash）；E-6 把 60 分钟宽限期改成状态化健康检查。 |

### 3. 需要真实数据才能定（不是口径，是证据）

- **增量更新降速剖面（当前最关心）**：四段耗时 `phase_durations_ms` 已埋点，但**还没有消费端、也没有一次真实运行数据**。建议先在部署容器跑一轮增量更新，导出四段 P50/P95（或按 10 月剖面结论用 py-spy 采样那 7.4 分钟非模拟开销），按实测占比排序动手；在此之前不动任何提速逻辑。
- **B 组暂定阈值**：20 个收益点、16 MiB 请求体、8 GiB 解压、8 MiB 快照 / 1 MiB 候选、90 秒超时、路径白名单默认根、缓存 TTL 4s。按你的意见先看日志与实际命中率再调，暂不改。
- **A7 条件项**：float32 对拍当前未复现布尔翻转，缓存 dtype 与 `==` 都没动。若日后复现，先验证 float64 能否恢复冷算一致，再谈独立操作符/公式版本，不要顺手改 `==`。
- **A4 长期历史 ST**：后端 `excluded_st_codes/count` 与前端「ST/退市已排除」已有，但补历史 ST 区间前要先确认公告数据可得，并核对**当时可选股票池是否包含后来退市标的**，否则幸存者偏差仍在。
- **噪声门槛置换口径**：`scripts/perm_caliber_regression.py` 已备好只读脚本，但结论必须用真实行情跑（合成数据结论是反的）。要不要统一「逐单元格置换」与「按交易日块置换」，等跑完再定。

### 4. 已定但还没做、不需要你再参与（我按批次补）

- **A3 第一阶段诊断**：涨跌停价、一字板、无报价 / 零成交量、委托量过大分开计数，输出 `advisory_only` 的暴露度，不进排序、不改收益。第四批只做了四段耗时与引擎记录，这一项漏了。
- **A4 短期披露**：在结果面板补一句「按当前名称剔除，含前视」，字段已全，纯文案。
- **第 0 批验收夹具**：固定 golden 数据集 + 逐笔全等 + 策略哈希 / Top-N 一致的 CI 门禁；判定标准默认从严，若需放宽请说明。它是 A1/A2/A5 所有试验的前置条件，建议与下一批可靠性改动并行做。
- **工程整理**：E-1 危险路径补测、F-7/F-10/F-11/F-13/F-15/F-16 前端整理、S-6 / F-14 巨型文件拆分（放最后、独立提交便于找回归）。

### 5. `docs/feature-backlog.md` §10 的既有待定项

- **10.1 因子面板 universe 幸存者偏差**：待用已退市证券 + 历史窗口验证后再决定是否改 universe，当前不能声称已存在。
- **10.3 剩余**：`swing_research` / `instrument_lab` 走请求线程 SSE，不受互斥组约束，并发峰值未重测。
- **10.4 快照构建时间预算**：明确标注「待产品 / 作业预算口径决定」，与 A9 的预算类决策一起定更省事。
- **10.5 多副本调度**：部分已修，剩余项按该文档记录推进。

**最短决策路径**：如果只想回一轮，先定 **1 组的 A1、A2、A8、A9** 和 **2 组的 A13 第二步**；3 组需要你跑一次真实增量更新，4 组我可以直接开工。所有会改变结果的项保持默认 off、单独提交，不一次上线。

---

## 附录：本次审查未覆盖

- 未在生产规模数据上运行基准；所有性能结论来自代码路径与既有注释中的实测数字。
- 未逐行阅读全部 87k 行 Python 与 53k 行前端；审查以核心链路、写路径、并发路径、外部输入路径为主。
- 未评估第三方依赖的 CVE（`requirements.txt` 已用 `--require-hashes` 锁定，建议另跑 `pip-audit`）。
- 未做浏览器端实际交互验证（按项目约定，Playwright/E2E 由用户执行）。
