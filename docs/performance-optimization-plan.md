# 性能优化开发计划（2026-12-25）

> 来源：2026-12-25 对当前代码库的 compute/性能路径评估。本文是待排期清单与验收口径，
> 不代表已经立项或排期；历史性能实测与已被推翻的结论见 `docs/research-performance-log.md`
> （2026-10，当时仍是 DuckDB/SQLite 存储，部分环境变量与结论已过期）。
>
> 近期更新：PERF-3 完成批量日线 COPY 读取，PERF-6 完成置换重评分的布尔计数优化。新增基准使用本机合成数据。策略池同股风控进程池复用已落地并完成并发对拍。

## 一、边界与已确认结论

- 运行环境参考：Apple M1 Pro，8 核（6 性能核 + 2 能效核），16 GiB 统一内存；当前本地
  开发环境为 Python 3.14.9 / arm64、Numba 0.68。内存是并发上限，性能日志实测全市场
  研究约 1.2 GiB/股、评估 worker 常驻约 128 MiB。
- **不做 GPU / Metal 加速。** 本项目 Numba 走 CPU-only `njit(cache=True)`，LightGBM
  surrogate 也是 CPU 单线程；任务粒度小、以逐候选串行为主，Metal 没有低成本的可用路径。
- **不改数值口径。** 所有内核、指标和批处理优化都必须与现有实现逐位/逐键对拍；
  不改变 trial 数、采样序列、约束与评分，不删除 Python 状态机（保留为内核回退路径）。
- **DuckDB 清理已完成，无代码删除项。** 提交 `be4961f`（移除 DuckDB 与 SQLite 存储并统一
  PostgreSQL）之后，`aquest/`、`scripts/`、`tests/`、`desktop/`、`packaging/`、依赖与配置中
  均无 DuckDB 引用；仅 `CHANGELOG.md` 与 `docs/archive/` 等历史文档保留文字记录。

## 二、优先级总览

| 编号 | 方向 | 优先级 | 预期收益 | 主要位置 | 风险/前置 | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| PERF-1 | 复用 spawn 进程池，消除每任务/每阶段重启 | **P1** | 消除多阶段/多标的重复启动与 import 开销；减少 spawn 风暴 | `strategy_discovery/service.py`、`condition_research/parallel.py`、`individual_research/parallel_validation.py`、`strategy_discovery/replay_service.py` | 中：快照临时目录生命周期、BrokenProcessPool 隔离、预算租约 | 部分完成。同股风控与单次条件研究已复用池 |
| PERF-2 | 压掉寻优/规则对路径的每候选固定开销 | **P1** | 直接缩短单个候选评估与规则对验证的墙钟 | `strategy_discovery/service.py:_evaluate_candidate`、`portfolio_backtest/report.py:_build_search_summary`、`snapshot.py` | 中：指标口径必须与 `PerformanceAnalyzer` 差分对拍 | 部分完成。共享规则对配置，减少现有绩效分析的输入转换 |
| PERF-3 | PostgreSQL 批量读写路径 | **P1/P2** | 全市场快照读取与指标缓存批量读的 I/O 与 Python 对象化开销 | `market_data/postgres_state.py`、`store_bars.py`、`store_indicator_cache.py` | 中低：可用 `EXPLAIN (ANALYZE, BUFFERS)` 与大数据量 fixture 验证 | 部分完成。指定标的预热、批量日线 COPY（`992f078`）已落地，缓存索引待评估 |
| PERF-4 | 快照与指标构建热点 | **P2** | 缩短首次构建/缓存未命中时的 `snapshot_seconds` 与 `indicator_compute_seconds` | `strategy_discovery/snapshot.py`、`indicators/precompute.py`、`portfolio_backtest/context.py` | 低：输出必须与现快照逐值一致 | 已实测。暂缓，先量全市场峰值内存 |
| PERF-5 | 并发默认值与过订阅 | **P2** | 8 核（6P+2E）下减少重进程争抢 P 核与主进程饥饿 | `concurrency.py`、`strategy_pool/service.py`、`condition_research/resources.py` | 需实测 6/7/8 worker 与不同形状，先量后改 | 已实测。维持现有默认并发 |
| PERF-6 | 低优先级微优化（挖掘循环、掩码拼接等） | **P3** | 视 profile 而定 | `condition_research/mining.py`、`screening/engine.py`、`fast_sim.py`/`fast_engine.py` | 低；无 profile 证据前不动 | 部分完成。置换重评分已改用布尔计数 |

排序原则：先消除数量级上的重复启动与每候选固定税，再动存储 I/O 与构建，最后才是并发
默认值和内核微优化。每一项开始前先跑基准取得改前数字，完成后把提交号、改前/改后实测
数字与未做项补回本文对应小节。

## 三、详细计划

### PERF-1 复用 spawn 进程池（P1）

**已完成（`da5260b`）**：单次条件研究复用一个池，阶段参数由各 worker 按阶段加载一次。
12 个合成标的、每标的 240 根 K 线、4 个 worker，基线和新版各跑 3 次。研究墙钟中位数
从 3.630 秒降至 1.686 秒，6 次结果逐字段相同。该样本挖出 2 个候选，均未进入滚动复验，
试验台账使用只读连接。跨任务常驻池、策略发现和个股规则对验证仍待评估。

**追加实验**：使用策略发现的真实 worker 入口，4 个进程先后运行 3 批、每批 8 个候选，
共用同一份 48 标的只读快照。每批重建池与复用池的墙钟中位数为 **3.649 秒 → 1.237 秒**，
候选指标和交易指纹一致。跨 DSN、快照替换及失效、回退和进程预算仍待验证。

**策略池增量实测**：通过 `MarketStrategyPoolService.run(mode="full")` 跑手动增量，
临时 PostgreSQL 内有 4 个合成标的，每个 1,450 根日线。2 个结果未到期直接复用，
2 个进入重研。一只运行 6 组风控寻优，另一只运行 10 组。单标的外层并发，
每组最多 1,000 trials，风控评估预算为 2 个进程。下面是同一队列各运行一次的结果。

| 方案 | 整轮墙钟 | 两只股票风控寻优合计 | 风控进程池创建次数 |
| :--- | ---: | ---: | ---: |
| 当前实现 | 49.16 s | 42.98 s | 16 |
| 仅同股复用进程池 | 35.20 s | 28.60 s | 2 |
| 仅额外复用快照底座 | 49.57 s | 43.39 s | 16 |
| 两者叠加 | 35.78 s | 29.10 s | 2 |

四组的 16 次寻优榜单、指标、交易指纹、快照数组和最终入池候选一致。抽取 4 个候选
按其验证窗口跑普通回测，成交指纹、总收益、年化收益、夏普、最大回撤和成交笔数一致。
基线的 16 组风控寻优已共用两份快照，每只股票一份。16 组增量请求的必选买卖条件均为空。
同一只股票切换规则组时仍命中快照缓存，因此暂缓这条路径的快照拆分。

**策略池实现与复测（`e75fa1e`）**：一次个股研究的风控寻优阶段内，同一份缓存快照可复用评估池。
更换或重建快照前先关闭旧池。其他标的排队或共享预算调整后，规则组边界让出已有租约。
取消、进程失败和离开风控阶段时回收池。规则对验证与独立策略发现任务继续使用原有池生命周期。

沿用 4 标的、2 复用、2 到期重研的合成数据，每种配置跑一次 A/B。并发对照的外层上限为
2，实验将扩容观察间隔缩短至 0.2 秒，确认两个标的的重研区间实际重叠。每个风控池最多
2 个评估进程。每 0.4 秒采样基准 Python 进程和后代的 RSS 之和，包含进程间共享映射的
重复计量。

| 外层执行方式 | 逐组建池墙钟 | 同股复用墙钟 | 风控池创建次数 | 进程树峰值 RSS |
| :--- | ---: | ---: | ---: | ---: |
| 单标的串行 | 46.06 s | 40.85 s | 16 → 2 | 627.9 → 599.7 MiB |
| 两标的并发 | 30.17 s | 23.19 s | 16 → 2 | 961.7 → 936.1 MiB |

同模式的 A/B 保持 16 组候选榜单、指标、成交指纹、快照数组和入池结果一致。抽检的
4 个候选用普通回测复现了验证段成交指纹和核心绩效。实际增量在完成首组风控后取消时，
未写入待重研标的且全部评估租约已释放。仍需在生产全市场数据上测实际提速，跨标的常驻
池和个股规则对验证的复用暂缓。

`sh scripts/verify_ci.sh python` 通过，2031 项测试通过，覆盖率 87.18%，Ruff 与 mypy 通过。

**现状与问题**

- `aquest/strategy_discovery/service.py:_evaluation_executor`：每次策略发现运行新建
  `ProcessPoolExecutor(mp_context=spawn)`。同股风控寻优已复用，独立任务仍按次关闭工作进程。
- `aquest/condition_research/parallel.py:research_executor` + `condition_research/service.py:_run_phase`：
  单次条件研究的每个阶段各建一个 spawn 池（train、基线验证、基线留出、候选验证、候选留出，
  至少 5 个阶段），每阶段都重新付一遍进程启动与初始化成本。
- `aquest/individual_research/parallel_validation.py:evaluate_rule_pairs`：每个标的的规则对
  验证调用都新建一个 spawn 池。
- `aquest/strategy_discovery/replay_service.py:_evaluation_executor`：每次全量复核新建一个池。

**改动方向**

1. 引入按数据库 DSN 键控的常驻 worker 管理器，任务参数携带快照路径/实验配置（worker 侧
   按路径缓存只读快照句柄与 `PortfolioBacktestService`），跨任务、跨阶段复用进程。
2. 条件研究至少先把进程池提到 `_run_phase` 之外，一次研究共用一个池；由于当前
   `research_executor` 的 `payload` 放在 initializer 里，跨阶段复用时需改成按任务传递
   payload（或为每阶段显式 reset 状态）。
3. 规则对验证复用单次个股研究期间的池；`evaluate_batch` 不再每个候选一个 submit /
   `chunksize=1`（可与 PERF-2 合并实施）。

**验收与测试**

- 基准：`scripts/benchmark_research_search.py` 与策略池单股路径；记录单次条件研究/单股研究
  的 spawn 进程数、阶段耗时、墙钟。
- 回归：保留 `BrokenProcessPool` 隔离与任务失败不拖垮整批的测试；覆盖快照目录关闭后 worker
  不会持有失效 memmap、复用池跨不同 DSN/快照正确失效；不改变同 seed 的候选与结果。
- 注意：内存仍是并发上限，常驻 worker 数量必须继续受 `EvaluationWorkerBudget` 约束。

### PERF-2 每候选固定开销（P1）

**数组指标原型暂缓**：合成输入下，数组指标原型的摘要计算快约 3–13 倍，但空成交、单点净值、
拒单和换手率存在差分。`report.py` 的指标原型已撤销。`snapshot.py` 的缓存原型尚未得到
独立收益数据，实验改动也已撤销。后续如继续开发，先分别测量热点，并补上逐字段与寻优回放对拍。

**追加实验**：风险参数仅变动止损比例时，128 个候选的完整配置对拍一致。每候选配置构造
中位数从 **36.2 µs → 15.3 µs**，上下文 JSON 键另耗 **7.8 µs**。4 个真实评估 worker
处理 96 个候选时，8 个候选一包使估算的 pickle 输入从 200,160 B 降到 50,532 B，
墙钟仅 **219.4 ms → 214.0 ms**，指标和交易指纹一致。16 个候选时同样分包只形成两个任务，
墙钟 **38.8 ms → 72.7 ms**。固定分包暂缓。

**已完成（规则对验证与指标输入）**：规则对配置提交 `e709c59`，绩效输入提交 `a42e55c`。
标的和训练、验证配置在进程初始化时传入，每个任务
只传两条规则，顺序和在途上限沿用原实现。绩效仍调用同一个 `PerformanceAnalyzer`，
减少成交表中指标计算用不到的列，持仓天数按列迭代，标准八位日期直接解析。保留原有
FIFO 配对、拒单口径、除权刷新和成交明细。

1,450 根合成日线，225 个规则对，各并发数运行三轮取中位数。逐组指标、数据指纹和顺序均一致。
逐任务 pickle 估算从 477,225 B 降至 80,325 B，另有每个 worker 一次初始化传输。

| 评估进程数 | 旧版 | 新版 |
| --- | ---: | ---: |
| 1 | 2.732 s | 2.527 s |
| 2 | 1.920 s | 1.830 s |
| 4 | 1.872 s | 1.543 s |

同一合成策略池，4 标的中 3 个复用、1 个到期重研，规则组沿用各自 seed，每组上限 1,000 trials。
新旧版榜单、绩效、快照、成交指纹和入池条目一致，抽检的两个榜首候选可由普通回测复现。
另对拍 120 组完整绩效摘要，覆盖空成交、单点净值、拒单、多个标的与日期缺口，逐字段一致。
全流程对拍使用独立源码目录，Numba 编译缓存状态不同，整轮墙钟不作为提速结论。

**风控配置复用已实现（`0e31091`）**：固定买卖规则及窗口，且已有独立卖出规则时，一个评估服务只保留
一份已验证的配置底座。风险字段复用 API 请求的校验定义，配置构造仍校验风险字段之间
的关系，遇到校验问题回到完整请求校验。更换固定配置或日期窗口后重新验证。
用本机行情快照的 96 个实际风险候选对拍，7 轮中位数 **272.03 → 262.97 ms**，
绩效与交易指纹一致。该次对照为单 worker、暖快照，生产重研墙钟待测。

`sh scripts/verify_ci.sh python` 通过，2041 项测试通过，覆盖率 87.40%，Ruff 和 mypy 通过。

**现状与问题**

- `aquest/strategy_discovery/service.py:_evaluate_candidate`：同一固定配置及窗口的
  风控候选可复用配置。其他候选和首次命中仍走完整请求校验。
- 同文件 `evaluate_batch`：每个候选 job 都 pickle 完整的 `request`、
  `database_path`、检查点，并用 `executor.map(..., chunksize=1)`；建议批量提交候选，
  `request` 每批只传一次。
- `aquest/portfolio_backtest/report.py:_build_search_summary`：`metrics_only=True` 仍为每个
  候选构造 pandas 的净值/成交 DataFrame 并调用 `PerformanceAnalyzer(...).compute()`
  （历史日志记录约 5.6 ms/候选）。收益来自用 NumPy 数组直接计算相同的绩效字段（净值总量
  数组 + 成交 pnl/名义金额数组），完整 `PerformanceAnalyzer` 仍留给最终完整回测。
- `aquest/strategy_discovery/snapshot.py:_context_config_cache_key`：`risk_only` 复用路径
  每个候选做一次 `json.dumps` 生成上下文缓存键；候选结构不变时可复用键。
- `aquest/individual_research/parallel_validation.py:config_payload`：已将两份公共配置移入 worker
  初始化。规则对验证中每次重查公司行动的耗时可独立测量，需保留公司行动刷新语义。

**验收与测试**

- 新增数组指标实现与 `_build_search_summary` 旧实现的差分测试：覆盖空成交、单笔、多笔、
  拒单、不同初始资金/手续费、停牌缺口等边界，逐字段一致（含 NaN/None 口径）。
- 同 seed、同 trial 数的寻优前后对比：入选候选、`performance`、`trades`、指纹一致。
- 基准记录 `strategy_discovery` 每候选耗时与 `_build_search_summary` 占比。

### PERF-3 PostgreSQL 批量读写路径（P1/P2）

**已完成（`40126fd`）**：指定标的列表时，预热改为逐标的 `LATERAL … LIMIT` 查询。
约 122 万条合成行情的 SQL 对照中，6 组查询结果全部相同。50 标的、60 根预热的查询及
结果取回中位数从 60.03 ms 降至 7.13 ms，500 标的同口径从 358.50 ms 降至 88.81 ms。
本次预热优化只覆盖指定标的，无数据库迁移。

**已完成（`992f078`，批量日线 COPY）**：`read_many_bars` 在全市场或显式请求至少 32 个不同标的时，使用
CSV COPY 读取。小范围显式查询继续使用普通游标。CSV 暂存超过 16 MiB 时转到临时文件，
保留行情顺序、字符串、日期与时间戳列类型以及浮点精度，无数据库迁移。

从实际仓储入口进行 A/B，含 60 根预热。64 标的、8 万行从 **416 ms → 325 ms**，
进程峰值 RSS 从 **227.0 MiB → 170.8 MiB**。200 标的、25 万行从 **923 ms → 607 ms**，
峰值 RSS 从 **510.8 MiB → 228.0 MiB**。结果指纹和列类型一致。
160 标的按默认批次构建快照，墙钟中位数从 **2.450 秒 → 2.330 秒**，进程峰值 RSS 从
**317.2 MiB → 285.5 MiB**。生成的数组文件哈希及除计时统计外的 manifest 一致。

两项已实施改动一起在隔离目录通过 `sh scripts/verify_ci.sh python`。2025 项测试通过，
覆盖率 87.29%，Ruff 和 mypy 通过。

**追加实验**：

- 大结果集：25 万条合成 OHLC 行，排序、取回与 DataFrame 构造均计时。现有取回路径与
  CSV COPY 原型的墙钟中位数为 **555.7 ms → 301.3 ms**，独立进程峰值 RSS 为
  **348.7 MiB → 306.6 MiB**。当前样本的字段值逐值一致。开发前需覆盖空值、日期、价格精度
  和 Pandas 类型，并测真实查询结果的行宽与峰值内存。
- 指标缓存：19.2 万条缓存、约 10% 请求未命中。100 标的批读时，原查询、拆 OR 和按
  指纹前缀建表达式索引分别耗时 **65.32 / 71.20 / 22.02 ms**。500 标的分别为
  **168.86 / 187.30 / 104.04 ms**，返回行一致。增加索引后，合成表索引占用从
  21.59 MiB 增至 35.80 MiB。优先验证 COPY 在真实快照上的收益，缓存索引随后衡量写入和迁移成本。

**现状与问题**

- `aquest/market_data/postgres_state.py:PostgresCursor.df()`：`fetchall()` 成 Python 元组再
  `pd.DataFrame.from_records`；全市场多年线读取时对象化内存与 CPU 开销大。
- `PostgresStateSession.register()`：每次调用建/删临时表并逐行
  `copy.write_row(tuple(_frame_value(v) ...))`；`_postgres_sql()` 每次 `execute` 都跑多层
  正则替换。
- `aquest/market_data/store_bars.py:read_many_bars`（约 L1914 起）：`warmup_bars > 0` 时用
  未指定标的的全市场查询仍用 `ROW_NUMBER() OVER (PARTITION BY market, code ORDER BY trade_date DESC)`
  选取预热行。该分支的查询计划与索引收益待单独测量。
- `aquest/market_data/store_indicator_cache.py:read_indicator_caches_batch`（约 L261 起）：
  连接条件含 `OR substr(cache.data_fingerprint, ...) = ...`，容易让索引失效；拆成精确匹配
  与年度块匹配两条查询，或引入可索引的规范化版本列。

**改动方向**

1. 批量日线 COPY 已完成。其他大结果集、`_postgres_sql` 查询改写缓存和 `register` 批量类型转换待测。
2. 用 `EXPLAIN (ANALYZE, BUFFERS)` 验证 `read_many_bars` 与指标缓存批量查询的执行计划；
   按需补索引或改写查询。
3. 对读写路径做真实规模基准（全市场窗口读取、指标缓存批量命中/未命中），记录内存峰值。

**本次验证**：`sh scripts/verify_ci.sh python` 通过。2027 项测试通过，覆盖率 87.30%，
Ruff 与 mypy 检查通过。

**验收与测试**

- 现有存储/快照/指标缓存测试全绿；新增针对 warmup 窗口边界、停牌缺口、年份块指纹匹配的
  回归测试。
- 基准给出改前/改后查询耗时与峰值内存。

### PERF-4 快照与指标构建（P2）

**实验结果**：160 个合成标的、默认每批 64 个标的，分别测试日期整数转换和略去批末 GC，
保留最终 GC。基线、日期方案和 GC 方案的暖态墙钟中位数分别为 **2.603 / 2.561 / 2.530 秒**，
峰值 RSS 分别为 **300.7 / 312.1 / 307.8 MiB**。数组文件哈希及除计时统计外的 manifest
一致。7 个内置公式在单份合成输入上去掉深拷贝后逐数组相同，250 根、1,500 根的总用时
差异低于 1%，5,000 根约快 5%。目前保留现有实现，指纹复用需先验证原始行情与复权行情的适用范围。

**现状与问题**（`aquest/strategy_discovery/snapshot.py` 构建循环，约 L760-930）

- `_prepare_frame` 已把 `date` 转成 datetime，循环内又 `timestamps = pd.to_datetime(...)`，
  随后 `timestamps.iloc[positions].dt.strftime("%Y%m%d")` 逐行字符串格式化；可用一次
  `.to_numpy()` 加整数运算生成 YYYYMMDD（需保持与现有日期整数逐值一致，含无效日期过滤口径）。
- 每个标的 `frame_fingerprint(prepared)` 对整段窗口重新哈希；可复用读取/已计算指纹，
  或在批级别合并计算。
- 每批末尾 `gc.collect()` 会造成多次全量 GC 停顿；改为按数量/时间间隔触发并用实测确认。
- `aquest/indicators/precompute.py:_compute_year`：每个公式都 `prepared.copy(deep=True)`
  后再算；可明确公式只读输入契约避免重复深拷贝。预计算用的是 `ThreadPoolExecutor`，
  若公式路径受 GIL 限制，可评估进程池（同时计入内存上限）。
- `aquest/portfolio_backtest/context.py:_calculate_results` 的无指标缓存回退分支同样对每个
  公式 `frame.copy(deep=True)`。

**验收与测试**

- 构建同一请求前后快照 manifest、每行行情/指标值、`data_fingerprint`、`total_rows` 完全一致；
  对比 `build_metadata.snapshot_seconds`、`indicator_compute_seconds` 与缓存命中口径。
- 指标缓存写入/读取数量与现有测试一致，缓存失效语义不变。

### PERF-5 并发默认值与过订阅（P2）

**实验结果**：48 个合成标的，6、7、8 个 worker 各跑 3 轮，循环换序。短窗口墙钟中位数
依次为 **6.820 / 6.540 / 7.117 秒**，长窗口为 **8.210 / 7.931 / 8.228 秒**，
同窗口的结果逐字段一致。7 个 worker 两种窗口都略快于 6 个，幅度为 3%–4%。
现有样本只覆盖一次条件研究，维持当前默认值。策略池外层并发形状和全进程总峰值内存仍待测。

**现状与问题**

- `aquest/concurrency.py:MAX_WORKERS = 8`；`strategy_discovery` 自动 worker 数为
  `visible_cpu_count()`（8）；`condition_research/resources.py` 默认按 `visible_cpu_count() // 2`；
  评估进程预算自动约 12.8 GiB。
- M1 Pro 是 6P+2E：8 个 CPU 密集型进程会占满 P 核并挤占协调/主进程或落到 E 核；
  `strategy_pool/service.py` 的标的级 `ThreadPoolExecutor`（约 L940 起）与内层
  discovery/validation 进程池通过 `EvaluationWorkerBudget` 共用租约，需核实总可运行并发。

**改动方向**

- 实测 6/7/8 个重 worker 以及「少量标的 × 每标的多进程」形状的吞吐、墙钟、内存与失败率；
  根据结果给重进程池一个更保守的默认值或显式保留协调核。
- 若调整默认值，同步 `.env.example` 和文档；不改变已有显式配置的语义。

**验收与测试**

- 基准对比表（不同 worker 数/形状的墙钟、CPU 利用率、峰值内存、失败数）；无回归后更新默认值。
- 租约/预算相关单测通过；多任务并发不出现总进程数超过预算。

### PERF-6 低优先级微优化（P3，profile 驱动）

**已完成（`d7749cb`，置换重评分）**：对同一批布尔标签直接计数，再除以候选匹配行数。已落地代码在
同 seed 的合成基准上对拍了候选及其字段。1,600 行、14 个特征、20 次置换，整段挖掘墙钟
中位数从 **88.6 ms → 81.4 ms**。采样序列、候选池和置换次数保持原口径。

掩码逐条归约对 `all` 有微秒级收益，5,000 行、32 条规则的 `at_least` 从
**111.8 µs 增至 118.6 µs**。掩码与仿真内核优化暂缓。

- `aquest/condition_research/mining.py`：特征对枚举与置换循环仍为 Python 双层循环，可在
  profile 指向后向量化或用 Numba 改写。
- `aquest/screening/engine.py:combine_masks` 的 `np.vstack` 拷贝、逐条件掩码拼接可减少临时分配。
- `aquest/portfolio_backtest/fast_sim.py`、`aquest/backtest/fast_engine.py` 已是
  `njit(cache=True)` 串行内核，外层用进程池并行方向正确；**不建议**加 `parallel=True`
  或 GPU（Numba 无 Metal 后端、LightGBM 不支持 Apple GPU，且会改变数值/复杂度语义）。
  若做，只把多个候选合并为单个 worker 任务以摊薄上下文与报告开销。

**验收**：先给出 profile 证据与可复现基准，再改；所有内核改动必须有与现有实现的差分测试。

### 策略池与模拟盘入口优化

**本批已完成**

策略池对应提交 `78e111a`，模拟盘对应提交 `9001523`。

- **任务提交与列表**：全市场任务只检查是否存在已完成的股票日线。信号任务只检查策略池是否非空。
  策略池列表按返回标的查询最新已完成收盘，标的目录也逐标的取最近一根。
- **清空重建、逐股重跑与增量预估**：重建的 Worker 快照只取研究设置。逐股重跑只取目标标的的旧条目
  和状态。全市场增量预估用最大的有效交易日作为队列判定输入，减少整段日历读取。
- **模拟盘读取与推进**：同一列表请求的多个账户共用一次基准行情查询，各自按净值日期切片。
  持仓等权缓存区分完整净值日序列和策略起始日。详情中的再平衡预览批量读取持仓收盘；
  回放只加载本轮最多 20 步涉及的信号归档。

约 117 万条合成日线的 SQL 对照，统计已完成标的是否存在从 452.968 ms 降到 0.135 ms，
500 标的最新收盘从 111.413 ms 降到 5.028 ms。两组结果一致。这些数字覆盖 SQL 查询与
返回行取回。模拟盘归档用 250 日、每条 64 KiB 的合成数据复测。单轮读取 20 条，取回耗时从
19.78 ms 降到 1.71 ms，前 20 条归档与原查询一致。生产页面和任务的端到端墙钟需另测。

**验证**：全量 pytest 2034 项通过，覆盖率 87.05%。隔离目录通过 Ruff、mypy 和 152 项定向用例。
策略池与模拟盘页面的 96 项非浏览器单测及类型检查通过。

**第二批已完成（`a6b27c8`）**：策略跟踪继续按原有分析器计算绩效和基准。生成快照报告时省掉已由检查点
保存的净值明细、成交、持仓状态和排行事件的第二次构建。单只标的刷新从策略版本表直接查
该标的的当前版本 ID。无需改数据库结构、检查点结构或引擎版本。

合成单股追加一个交易日的对照，检查点内有 2,733 个净值日和 132 笔成交。交替暖机 2 轮，
再比较 7 轮中位数。回放收尾从 **73.72 ms → 22.68 ms**，单股回放从 **101.48 ms → 48.52 ms**。
A/B 的完整跟踪快照相同，包含检查点、绩效、基准、信号与持仓。重复刷新同一交易日并命中快照
时已跳过回放，生产全市场的新增交易日墙钟仍需测量。

`sh scripts/verify_ci.sh python` 通过，2036 项测试通过，覆盖率 87.38%，Ruff 与 mypy 通过。

**第三批已完成（`15c085b`）**：行情列类型稳定时，旧前缀与本轮完整历史共用行哈希，随后按各自长度
计算原格式的指纹。对象型价格等输入继续分别规范化。上下文日期按数组批量转换，保留
原有本地交易日。已有检查点沿用，历史行情或除权事件影响已处理前缀时仍重建。

本机沿用 2,733 个净值日、132 笔成交的合成单股样本。两版都从升级前的同一份检查点追加
一个交易日。每种场景交替测量，去掉 2 轮暖机后取 7 轮中位数。

| 场景 | 旧版 | 新版 |
| --- | ---: | ---: |
| 上下文缓存命中，前缀校验与收尾 | 8.91 ms | 6.87 ms |
| 上下文缓存命中，整段单股回放 | 49.25 ms | 46.95 ms |
| 每轮清空上下文缓存，上下文构建 | 167.55 ms | 4.18 ms |
| 每轮清空上下文缓存，整段单股回放 | 212.00 ms | 47.16 ms |

追加交易日后，两版完整快照一致。补改历史量和补录除权事件时，两版都触发重建，
除重建时间戳外输出一致。全量 Python 2038 项通过，覆盖率 87.39%，Ruff 和 mypy 通过，
另单独验证了含时区日期的本地交易日边界。

**增量预估快速路径**：在候选读取前检查已有状态、配置指纹和基准是否齐全。
没有标的需要进入候选级复用判定时，直接沿用原有队列筛选，省去全池候选及跟踪摘要读取。
已有符合条件的标的时仍走完整预筛。5000 条合成候选中，SQL 内拆 JSON 虽使读出结构
从约 26.7 MB 降至 2.6 MB，取数加榜尾排序却从 45.83 ms 升至 210.69 ms，因此撤销原型。

**快照压缩已优化（`943e26c`）**：从默认 zlib 级别切换到级别 1，编码格式和读旧快照方式保持兼容。
16 个合成标的、每标的 1,600 根日线，从同一初始快照追加一天。每档 3 轮，
全市场信号入口的中位数为 **1.583 → 1.525 秒**，各 worker 累计编码 **0.252 → 0.164 秒**，
落库等待 **0.046 → 0.049 秒**，本轮快照体积 **1,668,226 → 1,867,581 B**。
解压后的完整快照、信号、持仓和榜单一致。复用的快照无需重编码。跟踪回放使用本轮读取的完整行情构建上下文，修复复用服务时
预处理缓存可能漏掉新增交易日的问题（`eeaa973`），仍保留原有预热窗口。

完整 Python 验证 2054 项通过，覆盖率 87.24%，Ruff 与 mypy 通过。

**模拟盘增量账本已实现（`850e85b`）**：逐日追加净值和成交，在同一事务内更新持仓、现金、挂单和游标。
已有 3,000 日的合成账本追赶 20 步，稳态写入约 **137.69 → 6.23 ms**，发送 JSON
**4.89 MB → 5.1 KB**。完整读取耗时基本一致。首次保存时原子迁移旧账本，升级备份
和回退注意事项见 `docs/research-performance-log.md` 的“模拟盘账本增量写入”。

**待实测**：生产全市场新增交易日的端到端耗时、全市场增量的轻量预筛、模拟盘明细的
响应拆分、列表的快速 ETag 与分页。

## 四、通用验证与基准方法

- 代码改动后运行：`sh scripts/verify_ci.sh python`（含 pytest + coverage、Ruff、mypy；
  需要 PostgreSQL 测试库，可用本地 `build/desktop/postgres` 或设置 `AQUEST_TEST_POSTGRES_DSN`）。
- 性能基准：
  - 策略发现：`scripts/benchmark_strategy_discovery.py`
  - 条件研究/搜索：`scripts/benchmark_research_search.py`
  - 快照构建：读取 manifest `build_metadata` 中的 `snapshot_seconds`、
    `indicator_compute_seconds`、缓存命中数与计算数
  - 内核命中与回退：`aquest/jit.py` 的 outcome 统计（`fast_sim_stats`）
- A/B 要求同 seed、同 trial 数、同输入标的；对比墙钟、每阶段耗时、峰值内存，并确认结果与
  入选候选逐位一致。验证/提交按仓库 hooks 执行，不绕过校验。
- 并发改动额外记录 `visible_cpu_count()`、实际 worker 数、租约预算与 `ps`/系统采样峰值进程数。

## 五、状态记录约定

- 立项/开工时在对应条目下补「负责人 / 目标版本 / 改前基准数字」。
- 完成后补：提交号、改前/改后实测、测试命令与结果、明确未做项；若方案被实测推翻，
  写入 `docs/research-performance-log.md` 的决策记录并在本文件标注状态。
- 新的功能需求仍只进 `docs/feature-backlog.md`；本文件只收性能/计算优化项。
