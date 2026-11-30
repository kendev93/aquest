/** 界面术语表：主文案一律用中文，英文名只在悬浮说明里出现。 */

export interface TermDefinition {
  /** 中文名，界面上直接显示。 */
  name: string
  /** 英文原名与缩写，放在悬浮说明里，方便和用户讨论或查资料时对照。 */
  english: string
  /** 一句白话解释，不堆公式。 */
  intro: string
}

export const TERMS: Record<string, TermDefinition> = {
  ic: {
    name: '信息系数',
    english: 'Information Coefficient（IC）',
    intro:
      '把同一个交易日的股票按某个指标排个名次，再看它们之后的收益排第几，' +
      '两组名次的吻合程度就是信息系数。取值 −1 到 1，越接近 1 说明这个指标越能把好股票排到前面。',
  },
  icMean: {
    name: '平均信息系数',
    english: 'Mean IC',
    intro:
      '每个有信号的交易日都能算出一个信息系数，把它们平均起来就是平均信息系数。' +
      '它回答「平均而言这个指标有多准」：A 股里能到 0.05 已经相当不错，接近 0 等于没有预测力。',
  },
  icir: {
    name: '信息系数信息比率',
    english: 'IC Information Ratio（ICIR）',
    intro:
      '平均信息系数除以它的波动幅度，相当于「这个准头的信噪比」。' +
      '数值越高说明每天表现越一致、实盘越靠得住；数值低就是时灵时不灵，哪怕平均值好看也别急着用。',
  },
  segment: {
    name: '分段同号',
    english: 'Segment sign agreement',
    intro:
      '把整个研究区间按时间切成若干段，分别算每段的信息系数，看有几段和总体方向一致。' +
      '6 段里 6 段同号说明这个规律贯穿始终；只有 3 段同号则多半是某段行情的运气。',
  },
  quantile: {
    name: '分层收益',
    english: 'Quantile returns',
    intro:
      '每个交易日按指标值把当天命中的股票分成五档，看第一档到第五档的平均收益。' +
      '收益随档位单调下降才是普遍规律；如果只有第一档特别好，说明盈利集中在极端样本上，实盘容易塌。',
  },
  topNLift: {
    name: '前 N 名提升',
    english: 'Top-N lift',
    intro:
      '只买按这个指标排在前 N 名的股票，平均收益比当日全部命中信号高出多少。' +
      '它是差值（读作百分点），不是倍数——别和「最强提升倍数」那种' +
      '「命中率 ÷ 基线命中率」的比值混着看；两者名义上都叫提升，量纲不一样。' +
      '它回答「配上这个排序能多赚多少」，但因为它是在寻优段算出来的，必须拿验证段和留出段复验才算数。',
  },
  rankOrder: {
    name: '排序方向',
    english: 'Rank order（asc / desc）',
    intro:
      '降序表示指标值越大越优先买，升序表示越小越优先。' +
      '信息系数为负不代表指标没用，而是说明它该反着用 —— 系统会直接给出应该选哪个方向。',
  },
  dailyHits: {
    name: '日均命中股票数',
    english: 'Average daily hits',
    intro:
      '平均每个有信号的交易日有多少只股票触发买入条件。' +
      '拿它跟组合的持仓槽位数比一下就知道条件还有没有意义：命中 3 只时条件说了算，' +
      '命中 300 只而只有 5 个槽位时，真正决定买谁的是排序规则。',
  },
  topNWinRate: {
    name: '前 N 名胜率',
    english: 'Top-N win rate',
    intro:
      '假设组合只能买前 N 名：每个信号日先筛出命中这个条件的股票，再按排序规则取前 N 名，' +
      '只看这批「真会成交」的样本里有多少是赚钱的。拿它跟全池胜率对比，就能看出这个条件' +
      '在有限槽位的组合里还成不成立 —— 差得越多，说明原来那条结论越难直接移植过去。',
  },
  slot: {
    name: '持仓槽位',
    english: 'Max positions',
    intro:
      '组合回测里同时最多持有几只标的。买入条件决定谁有资格进候选池，' +
      '排序规则决定谁抢到这有限的几个槽位，两者是互补又竞争的关系。',
  },
  vipdoc: {
    name: '通达信行情目录',
    english: 'TongDaXin vipdoc directory',
    intro:
      '通达信把下载的日线按 <目录>/sh/lday/sh600000.day、<目录>/sz/lday/sz000001.day 这样的结构存盘。' +
      '后端跑在 Docker 容器里，看不到你电脑上的目录，所以要把这个目录挂载进容器才能导入；' +
      '这里的路径要填「容器里看到的路径」，不是电脑上的原始路径。',
  },
  '噪声门槛检验次数': {
    name: '噪声门槛检验次数',
    english: 'Permutation test runs',
    intro:
      '研究一次会评估上千个阈值，就算全是噪声，「最好的那一个」看起来也会很漂亮。' +
      '检验的做法是把交易结果随机打乱再挖一遍，看纯运气能把提升推到多高，用那个数当门槛。' +
      '次数越多门槛越稳，但每次大约要多花挖掘耗时的十分之一；填 0 表示不检验，结果里就不显示显著性。',
  },
  rollingWindows: {
    name: '滚动复验窗口数',
    english: 'Rolling re-validation windows',
    intro:
      '把最终留出期再切成几段，用同一批候选条件在每一段上各回放一次，看它在几个时间段里都成立。' +
      '挖掘只在训练段做一次，各窗口共用同一批条件，所以窗口之间可以直接比较——' +
      '这不是「每个窗口重新挖一遍」的真 walk-forward。窗口太短（少于 30 个自然日）会自动减少并在结果里说明。',
  },
  duplicateCorrelation: {
    name: '同义条件合并门槛',
    english: 'Duplicate correlation threshold（phi coefficient）',
    intro:
      '两条候选条件在所有样本上各有一个「命中 / 未命中」的是非序列，这两条序列的相关性（φ 系数）'
      + '达到门槛，就认定它们是同一个发现，只保留排序最好的那条。'
      + '默认 0.6：同一个指标的相邻分位阈值相关性约 0.61~0.67，会被合并；'
      + '相隔一个分位的降到约 0.41，保留为独立候选（那是不同的激进度，不是重复）。'
      + '被合并掉的条件不会消失，列在保留那条下面，你能看到它们的相关性和 lift。'
      + '调到 1 等于基本不合并（仍会合并命中集合几乎完全相同的条件）。',
  },
  rollingConsistency: {
    name: '滚动一致性',
    english: 'Rolling consistency（windows better than baseline）',
    intro:
      '几个窗口里有几个跑赢了同一窗口的基线规则，以及这些窗口的中位胜率和最差胜率。' +
      '窗口内成交笔数不足时该窗标「样本不足」，并从统计里剔掉——没样本不等于没通过。' +
      '我们只给这些数字，不替你判定「算不算稳健」，阈值该由你的用途决定。',
  },
  sensitivity: {
    name: '参数敏感性',
    english: 'Parameter sensitivity（threshold neighbourhood）',
    intro:
      '把挖出来的阈值往松、往紧各挪两档，重新数一遍命中样本的胜率，看优势塌不塌。' +
      '扰动走的是分位而不是阈值的百分比：不同指标量纲差得远（一个阈值 10.2、另一个 0.03），' +
      '而且「A > B」这类两个指标相比的条件根本没有常数可挪——按分位挪对所有条件都是同一个意思。' +
      '邻域里都还在是台地，只有这一个数好用是悬崖，后者是过拟合最典型的形状。' +
      '注意：邻域是在挖掘样本（寻优期）上算的，说明「这个切点是不是噪声尖峰」，不代表样本外表现。',
  },
  sensitivityRetention: {
    name: '优势保持率',
    english: 'Edge retention（(lift−1)/(base lift−1)）',
    intro:
      '邻域某个切点相对基点还剩下多少优势：1.00 是一点没掉，0.50 是掉了一半，负数表示优势打反了' +
      '（那个切点选出来的样本比基线还差）。基点本身没有优势时这个数没有分母，显示为空。' +
      '命中样本不足、或阈值退化到条件恒真的档位不计入统计，也不会被算成「没通过」。',
  },
  swingThreshold: {
    name: '波段阈值',
    english: 'Reversal multiple（× ATR）',
    intro:
      '一段行情要从高点回撤多少个 ATR 才算换了一个方向。阈值取 3 表示回撤 3 倍 ATR 就认为上一段结束、新的反向段开始。' +
      '阈值越大切出的段越少、每段走得越远；太小会把日常震荡也算成波段。',
  },
  swingLabel: {
    name: '波段标签',
    english: 'Swing label',
    intro:
      '给每个交易日打的是/否标记，分两类。' +
      '「波段最低点 / 最高点」是事后归因：它打在「前一波的转折点」上——一段行情在最高价或最低价那根 K 线收尾，' +
      '下一段就从那里起算，所以「上涨段起点」正是前一波跌到底那天，「下跌段起点」正是前一波涨到顶那天。' +
      '回头看才知道，当时看不出来。' +
      '「近期将启动」当天就算得出来：未来若干天内会不会走出一段。只有后者能直接拿去交易。',
  },
  noiseFloor: {
    name: '噪声门槛',
    english: 'IC noise floor / permutation threshold',
    intro:
      '把日期顺序打乱后重算信息系数，纯运气能得到的最大值就是门槛。' +
      '平均信息系数要超过它，且经过多重检验校正，才认为这个指标真的有预测力。',
  },
  falseDiscovery: {
    name: '假发现率校正',
    english: 'Benjamini-Hochberg FDR（q 值）',
    intro:
      '同时检验几十个「指标 × 标签」组合，就算全是噪声也会有幾個看起来显著。' +
      '这里按假发现率把 p 值校正成 q 值：q < 0.05 表示这批结论里错误的最多占 5%。',
  },
  blockPermutation: {
    name: '分块置换',
    english: 'Block permutation',
    intro:
      '打乱数据时按连续的交易日整块搬动，而不是逐日打乱。' +
      '因为相邻几天的行情高度相关，逐日打乱会低估噪声、把运气误判成本事。',
  },
  longShort: {
    name: '多空价差',
    english: 'Long-short spread',
    intro:
      '买分层收益最好的那一档、同时卖空最差的那一档，两个平均收益之差就是多空价差。' +
      '它把市场整体的涨跌抵消掉，只看这个指标挑股的能力；曲线按每日累加而不是复利，' +
      '因为持仓期相互重叠，复合出一个净值会凭空放大。',
  },
  factorSignificant: {
    name: '通过多重检验校正',
    english: 'Significant after FDR control',
    intro:
      '一次看了十几个指标，就算全是噪声也总有一两个看着「显著」，' +
      '所以每个 p 值都要按指标总数校正后再判断。' +
      '注意它只说明「不像纯运气」，不说明「够强」——' +
      '实测信息系数只有噪声门槛的一两倍时，仍然可能通过校正，结论列会写清楚。',
  },
  forwardHorizon: {
    name: '前瞻天数',
    english: 'Forward horizon',
    intro:
      '标签就是它：从当日收盘价到 N 个交易日后的收盘价的收益。' +
      '一个指标可能在一个月尺度上是因子、在一周尺度上完全没用，光看指标名字分不出来，' +
      '所以这个天数必须显式选，不能藏在默认值里。',
  },
  netReturn: {
    name: '净收益',
    english: 'Net return (after costs)',
    intro:
      '归因里的"这笔单赚了还是亏了"用的是 pnl / 成本，pnl 已经扣掉买卖两边的佣金、' +
      '印花税和滑点。它和因子检验里那个"前瞻收益"不是一回事——' +
      '后者是裸价格收益，一个数字比另一个总是更大，别拿来做对比。',
  },
  signalDay: {
    name: '入场信号日',
    english: 'Entry signal day',
    intro:
      '信号触发、决定要买的那一天，不是真正成交的那一天（多数策略是次日开盘成交）。' +
      '归因比的是这一天的指标取值：只有它才是"当时看到的信息"，' +
      '成交日的指标里混进了信号日之后才发生的价格变化。',
  },
  standardizedDifference: {
    name: '标准化差',
    english: 'Standardized difference (Cohen-style)',
    intro:
      '差值除以两组的合并标准差，把不同量纲的指标放到同一把尺子上，' +
      '只用来给"哪个指标最能区分胜负"排序。真正读数请看差值本身：' +
      '"胜组 RSI 平均高 12"比"标准化差 1.4"好懂得多。',
  },
  openPosition: {
    name: '未平仓',
    english: 'Open position',
    intro:
      '到回测最后一天还持有、没有卖出的买入。它没有已实现收益，' +
      '所以既不算胜单也不算败单——把浮盈当赚到，等于凭空造出一批"赢家"。',
  },
  thresholdHint: {
    name: '阈值提示',
    english: 'Threshold hint',
    intro:
      '每个交易日把全部股票按这个指标排序，取第 80 百分位的数值，再对所有交易日取中位数。' +
      '它只是「从哪里开始试」的起点，会随行情强弱漂移，不能直接当成固定参数。',
  },
  tradeable: {
    name: '可交易',
    english: 'Tradable / observable in real time',
    intro:
      '标记这条结论当天能不能真的判断出来。「近期将启动」当天就算得出来，可以直接用；' +
      '「段起点」只有事后才知道，拿它做条件回测不会偷看未来，但它并不保证那段涨幅能兑现。',
  },
  benchmark: {
    name: '基准对照',
    english: 'Equal-weight buy-and-hold benchmark',
    intro:
      '同一批股票、同一笔本金，在回测第一天按收盘价各买一点、然后一直不动，' +
      '这就是基准。它回答的是「这套选股规则，是不是比闭着眼各买一点更强」。' +
      '基准不计手续费、不考虑必须用整手买，因为它是拿来比的尺子，不是真去执行的策略。',
  },
  excessReturn: {
    name: '超额收益',
    english: 'Excess return over benchmark',
    intro:
      '策略的年化收益减去基准的年化收益。为正说明这套规则确实挑出了更强的标的，' +
      '为负说明它还不如把池子里的股票各买一点然后躺着。',
  },
  launchDay: {
    name: '上线日',
    english: 'Launch date',
    intro:
      '你点击开始追踪时行情库最新可用的交易日。研究段仍按保存策略时的回测区间冻结，' +
      '只作历史参考；观察账户从上线日以策略原设初始资金和空仓开始。上线前的行情只用于指标预热。' +
      '上线之后规则就冻结了：想改规则请新开一个追踪，改了就不叫样本外了。',
  },
  researchSegment: {
    name: '研究段',
    english: 'Research segment / in-sample',
    intro:
      '保存策略时的历史回测区间，也就是你当初据以判断"这套策略不错"的参考。' +
      '它是衰减比的分母，上线后不再改动；该段收益和持仓不会带入观察账户。',
  },
  observationSegment: {
    name: '观察段',
    english: 'Observation segment / out-of-sample',
    intro:
      '从上线日起按初始资金、空仓运行，并在之后每个交易日收盘后重算。该账户不继承研究段仓位或盈亏，' +
      '上线前的行情只用于计算指标。天数太少时指标是噪声，别急着下结论。',
  },
  decay: {
    name: '衰减比',
    english: 'Decay ratio（out-of-sample / in-sample）',
    intro:
      '观察段的指标除以研究段的同一指标。1 倍表示样本外和研究时一样好，' +
      '0.5 倍表示只剩一半。研究段这个指标是负数时不显示——比如研究段年化 -35%、' +
      '观察段 -1.8% 相除是 +0.05 倍，看着像"只剩 5%"，实际是亏损收窄、变好了，' +
      '所以这种情况只并列两段数值让你自己看。阈值该由你的用途决定，我们不替你判定。',
  },
  historyNormalize: {
    name: '归一化方式',
    english: 'Normalization（capital / first value）',
    intro:
      '两次实验的本金可能不同，直接比净值没有意义，所以默认统一除以本金、画成收益率。' +
      '只有记录里查不到本金时才退回「除以首值」——那样曲线的起点会被强制拉到 0%，' +
      '起点本来不是本金这件事就被藏起来了，界面会写明用的是哪一种。',
  },
  selfPercentile: {
    name: '自身历史分位',
    english: 'Self-history percentile',
    intro:
      '把这只票自己的历史取值从小到大排一列，看当前值排在什么位置：P80 表示它比自己 80% 的历史取值都高。' +
      '它只跟这只票自己的过去比，不是跟全市场比——单只票没有横截面可比性，' +
      '所以不能拿两只票的分位直接比大小。',
  },
  conditionDifference: {
    name: '收益差（百分点）',
    english: 'Return difference（percentage points）',
    intro:
      '命中组的前瞻收益均值减去全样本的前瞻收益均值，用百分点表示。' +
      '为什么不用倍数：收益能取负，两个负数相除会读成"差三倍"，方向还可能被翻过来。',
  },
  candidateLibrary: {
    name: '候选库',
    english: 'Candidate library',
    intro:
      '研究挖出来的候选条件存成一份持久清单，带着它入库那一刻的证据快照和你的表态。' +
      '证据是复制而不是引用：历史只留最近 20 条研究，候选不能跟着一起消失。',
  },
  adoptVsPublish: {
    name: '采纳与发布',
    english: 'Adopt vs. publish',
    intro:
      '采纳是你的表态（我认可这条发现），发布是把它变成策略库里的一条策略。' +
      '分两步是因为「通过置换检验」和「我认可它」从来不是一回事：前者是统计结论，后者是人的决定。' +
      '发布之后也不会自动上线——上线日会冻结研究段基线，那一步只能你自己去做。',
  },
  minTrackRecordLength: {
    name: '最小跟踪记录长度',
    english: 'Minimum Track Record Length（MinTRL）',
    intro:
      '按你目前的观察段表现反解出来的一条线：还要多少个交易日，才能在 95% 的把握下说' +
      '"它真的在赚钱，不是运气"。波动越大、收益越薄，这条线就越长——年化夏普 0.6 大约要七八年，' +
      '夏普 1.5 也要一年多。它常常比观察段长得多，那是在告诉你"再等等"，不是判它死刑。',
  },
  trialRounds: {
    name: '累计试验轮数',
    english: 'Cumulative trial rounds（multiple-testing correction across studies）',
    intro:
      '你在几段不同的数据上做过研究。跑一轮和跑十轮，同一个 p 值的含金量完全不同——' +
      '就像买 1 张彩票中奖和买 10000 张中奖。这里按数据区间记账：区间重叠过半算同一轮，' +
      '因为同一段行情反复挖，挖出来的东西是一样的，撞好运的机会并没有增加。' +
      '判定会按轮数抬高门槛（校正后的 p 更大）。' +
      '注意"轮数"和"研究次数"不是一回事：次数比轮数多出来的部分，就是在反复榨同一段行情。',
  },
  dataGap: {
    name: '行情缺口',
    english: 'Data gap',
    intro:
      '某只股票本该有日线却没有的交易日，只在它自己上市（首条）到最新一条之间数——' +
      '上市前和退市后都不算缺口。均线、RSI 这类需要连续序列的指标会在缺口附近失真，' +
      '回测里也会被当成"没有信号"而不是"没数据"，所以必须看得见。',
  },
  priceJump: {
    name: '异常跳变',
    english: 'Abnormal price jump',
    intro:
      '单日涨跌幅超过所在板块的涨跌停幅度（主板 10%、创业板与科创板 20%）再加一个百分点容差，' +
      '且当天没有分红送配记录——库里存的是不复权原始价，除权日的原始缺口是正常现象。' +
      '剩下的跳变在市场规则下不可能出现，多半是导入错价、单位错误或不同来源混拼；' +
      '长期停牌复牌与退市期的特殊定价也会落在这里，但那些是真价格，要对照「除权漏记嫌疑」看。',
  },
  missingAction: {
    name: '除权漏记嫌疑',
    english: 'Unexplained limit-down drop（suspected missing corporate action）',
    intro:
      '跌幅超出所在板块跌停幅度、但分红送配事件表里查不到对应记录的交易日。' +
      '正常除权日在取样时就被排除了，所以剩下的是没有事件解释的超跌停跳空，' +
      '多半指向事件漏记——它让该标的整整一段历史的复权价失真，而不只是当天那一条。' +
      '注意其中相当一部分是长期停牌后的真实补跌，靠价格本身区分不出来，' +
      '要拿外部权威复权因子比对才定得了论；所以这一项给的是候选，不是结论，' +
      '也不支持一键重下修复——重下拿回的还是同一份行情，缺的是事件本身。',
  },
  staleBars: {
    name: '数据陈旧',
    english: 'Stale instrument',
    intro:
      '最后一条日线落后全市场最新交易日 5 个交易日以上。可能是这只票已经退市或长期停牌，' +
      '也可能是某次同步之后它就再没被更新过——后者会让它在研究里一直以旧价格参与计算。' +
      '这一项不给一键修复：修复要先删掉该标的的全部历史再重下，而退市票删了就补不回来，' +
      '那段历史正是研究躲幸存者偏差要用的。正确的做法是照常跑一次增量同步，' +
      '同步没跟上的会自己补齐，退市或停牌的只是拿不到新数据、历史原样不动。',
  },
  equalWeightBuyHold: {
    name: '等权买入持有',
    english: 'Equal-weight buy and hold',
    intro:
      '起点按收盘价给组里每只票各买等额金额，之后一直不动。' +
      '不计佣金、印花税、滑点——它是观察标尺不是可交易策略，加摩擦只会让两边口径不一致。' +
      '起点当天没有收盘价的票（新股、停牌）不计入。',
  },
  totalAssets: {
    name: '总资产',
    english: 'Total assets',
    intro: '现金加上全部持仓按最新收盘价估值的合计，是模拟盘当前的净值。',
  },
  availableCash: {
    name: '现金',
    english: 'Cash',
    intro: '还没买入股票的资金，不含持仓市值；满仓时通常接近 0。',
  },
  holdingSlots: {
    name: '持仓',
    english: 'Positions',
    intro: '当前持有的标的只数，后面的数字是创建时设置的持仓上限。',
  },
  annualReturn: {
    name: '年化收益',
    english: 'Annualized return',
    intro:
      '把成立以来的累计收益按 250 个交易日机械折算成一年的收益。' +
      '样本很短时会被放大，要结合后面的对齐样本天数一起看。',
  },
  maxDrawdown: {
    name: '最大回撤',
    english: 'Maximum drawdown',
    intro: '净值从任意一个历史高点到之后最低点的最大跌幅，回答「最差的时候回撤多深」。',
  },
  maxDrawdownDays: {
    name: '最长回撤持续',
    english: 'Longest drawdown',
    intro:
      '净值从高点跌下去到再次创出新高之间持续的自然日数，取最长的一段；' +
      '还在坑里时算到最新一天。',
  },
  currentDrawdown: {
    name: '当前回撤',
    english: 'Current drawdown',
    intro: '最新净值相对此前历史最高净值的跌幅；0 表示现在就在新高。',
  },
  avgDrawdown: {
    name: '平均回撤',
    english: 'Average drawdown',
    intro: '每个净值日相对此前高点的回撤幅度的平均值，反映平时离高点有多远。',
  },
  underwaterRatio: {
    name: '水下时间占比',
    english: 'Underwater ratio',
    intro: '净值低于此前历史高点的净值日占比；越高说明大部分时间都在回本路上。',
  },
  maxDailyGain: {
    name: '单日最大涨幅',
    english: 'Max daily gain',
    intro: '单个净值日涨幅的最大值；首个净值日按相对初始资金计算。',
  },
  maxDailyLoss: {
    name: '单日最大跌幅',
    english: 'Max daily loss',
    intro: '单个净值日跌幅的最大值；没有任何下跌日时显示 —。',
  },
  dailyWinRate: {
    name: '日胜率',
    english: 'Daily win rate',
    intro: '上涨净值日占全部净值日的比例；平盘日算在分母里，不算赢。',
  },
  avgDailyReturn: {
    name: '日均收益',
    english: 'Average daily return',
    intro: '所有净值日收益的算术平均，未做年化。',
  },
  maxUpStreak: {
    name: '最大连涨',
    english: 'Max winning streak',
    intro: '连续上涨的最长净值日天数。',
  },
  maxDownStreak: {
    name: '最大连亏',
    english: 'Max losing streak',
    intro: '连续下跌的最长净值日天数。',
  },
  recoveryFactor: {
    name: '恢复因子',
    english: 'Recovery factor',
    intro:
      '累计收益 ÷ 最大回撤，衡量每承受 1 个单位的最大回撤换来多少累计收益；' +
      '没有回撤时显示 —。',
  },
  ulcer: {
    name: '溃疡指数',
    english: 'Ulcer Index',
    intro:
      '把每天的「离高点还差多少」平方后平均再开方，同时惩罚回撤深度和持续时间；' +
      '越大说明持有体验越难受。',
  },
  skew: {
    name: '日收益偏度',
    english: 'Skewness',
    intro: '日收益分布的不对称程度；负值表示大跌比大涨更多（左尾更长）。',
  },
  kurtosis: {
    name: '日收益峰度',
    english: 'Excess kurtosis',
    intro: '日收益分布的尾部厚度（超额峰度，正态分布为 0）；越大说明极端日越多。',
  },
  volatility: {
    name: '年化波动',
    english: 'Annualized volatility',
    intro: '日收益的标准差按 250 个交易日年化；至少 20 个净值日才计算。',
  },
  downsideVolatility: {
    name: '下行波动',
    english: 'Downside deviation',
    intro: '只把下跌日的收益计入波动并按年化，不惩罚上涨；至少 20 个净值日才计算。',
  },
  sharpe: {
    name: '夏普比率',
    english: 'Sharpe ratio',
    intro:
      '平均日收益除以日收益标准差再年化（无风险利率按 0）。' +
      '越高说明每承担一份波动换来的收益越多；至少 20 个净值日才计算。',
  },
  sortino: {
    name: '索提诺比率',
    english: 'Sortino ratio',
    intro:
      '平均日收益除以下行波动再年化，只惩罚下跌；比夏普更宽容上涨带来的波动。' +
      '至少 20 个净值日才计算。',
  },
  calmar: {
    name: '卡玛比率',
    english: 'Calmar ratio',
    intro: '年化收益 ÷ 最大回撤，衡量回撤修复效率；有回撤且满 20 个净值日才计算。',
  },
  omega: {
    name: '欧米伽比率',
    english: 'Omega ratio',
    intro:
      '正收益之和 ÷ 负收益绝对值之和；大于 1 表示这段时间赚的比亏的多。' +
      '至少 20 个净值日才计算。',
  },
  gainToPain: {
    name: '收益痛苦比',
    english: 'Gain-to-Pain ratio',
    intro:
      '净收益 ÷ 负收益绝对值之和；和欧米伽相似，但分子用净收益而不是正收益总和。' +
      '至少 20 个净值日才计算。',
  },
  martin: {
    name: '马丁比率',
    english: 'Martin ratio',
    intro: '年化收益 ÷ 溃疡指数，把回撤深度和持续时间一起作为风险惩罚；至少 20 个净值日才计算。',
  },
  tailRatio: {
    name: '尾部比',
    english: 'Tail ratio',
    intro:
      '95 分位的日收益 ÷ 5% 分位日收益的绝对值，衡量右尾相对左尾有多厚；' +
      '左尾不亏时显示 —。至少 20 个净值日才计算。',
  },
  var95: {
    name: '在险价值（95%）',
    english: 'Value at Risk（VaR，95%）',
    intro:
      '把历史日收益从小到大排，取 5% 分位数的值：95% 的交易日单日亏损不会超过它。' +
      '至少 20 个净值日才计算。',
  },
  cvar95: {
    name: '条件在险价值（95%）',
    english: 'Conditional VaR（CVaR，95%）',
    intro:
      '最差 5% 净值日的平均收益，回答「真碰上极端日平均亏多少」，比 VaR 更保守。' +
      '至少 20 个净值日才计算。',
  },
  alignedDays: {
    name: '对齐样本',
    english: 'Aligned samples',
    intro: '策略净值日和沪深300都有当日收益的共同交易日数；少于 20 天时，下面的比率类指标显示 —。',
  },
  beta: {
    name: '贝塔系数',
    english: 'Beta',
    intro:
      '策略日收益对沪深300日收益的敏感度：1 表示同涨同跌，大于 1 表示涨跌都被放大。' +
      '至少 20 个对齐交易日才计算。',
  },
  correlation: {
    name: '相关系数',
    english: 'Correlation',
    intro: '策略与沪深300日收益的相关系数，取值 −1 到 1；越高说明走势越贴近大盘。至少 20 个对齐交易日才计算。',
  },
  trackingError: {
    name: '跟踪误差',
    english: 'Tracking error',
    intro: '每日超额收益（策略 − 沪深300）的标准差按年化，衡量跑赢跑输的波动有多大。至少 20 个对齐交易日才计算。',
  },
  informationRatio: {
    name: '信息比率',
    english: 'Information ratio',
    intro: '平均每日超额收益 ÷ 超额收益的标准差再年化；越高说明相对大盘赢得越稳定。至少 20 个对齐交易日才计算。',
  },
  alpha: {
    name: '詹森阿尔法',
    english: "Jensen's Alpha",
    intro: '用贝塔剔除沪深300带来的那部分收益后，剩下的年化超额收益。至少 20 个对齐交易日才计算。',
  },
  treynor: {
    name: '特雷诺比率',
    english: 'Treynor ratio',
    intro: '年化收益 ÷ 贝塔，衡量每承担一单位大盘系统性风险换来多少收益；贝塔为 0 时显示 —。至少 20 个对齐交易日才计算。',
  },
  upCapture: {
    name: '上行捕获',
    english: 'Upside capture',
    intro: '只取沪深300上涨的日子，策略累计收益 ÷ 沪深300累计涨幅；大于 100% 说明涨得比大盘多。至少 20 个对齐交易日才计算。',
  },
  downCapture: {
    name: '下行捕获',
    english: 'Downside capture',
    intro: '只取沪深300下跌的日子，策略累计收益 ÷ 沪深300累计跌幅；小于 100% 说明跌得比大盘少。至少 20 个对齐交易日才计算。',
  },
  excessDrawdown: {
    name: '相对回撤',
    english: 'Excess drawdown',
    intro: '把每日超额收益连成一条曲线后的最大回撤，衡量相对大盘跑输最狠的一段；只有一天对齐也能算。',
  },
  closedTrades: {
    name: '已平仓',
    english: 'Closed trades',
    intro: '已卖出的成交笔数；交易类指标只统计已卖出的部分，持仓中的浮动盈亏另算。',
  },
  winRate: {
    name: '胜率',
    english: 'Win rate',
    intro: '卖出盈利的笔数 ÷ 已平仓笔数。',
  },
  payoffRatio: {
    name: '盈亏比',
    english: 'Payoff ratio',
    intro: '平均每笔盈利金额 ÷ 平均每笔亏损金额；大于 1 说明赚的时候比亏的时候多。',
  },
  profitFactor: {
    name: '盈亏因子',
    english: 'Profit factor',
    intro: '所有盈利卖出合计 ÷ 所有亏损卖出合计的绝对值；大于 1 才是整体赚钱。',
  },
  avgHoldingDays: {
    name: '平均持仓',
    english: 'Average holding days',
    intro: '按先进先出把每笔卖出匹配到买入批次，再按股数加权计算的平均自然日持仓天数。',
  },
  avgTradeReturn: {
    name: '平均每笔收益',
    english: 'Average trade return',
    intro: '每笔卖出的收益率（盈亏 ÷ 该笔买入成本）的平均值，与仓位大小无关。',
  },
  bestTradeReturn: {
    name: '单笔最佳收益',
    english: 'Best trade return',
    intro: '单笔卖出收益率里的最高值。',
  },
  worstTradeReturn: {
    name: '单笔最差收益',
    english: 'Worst trade return',
    intro: '单笔卖出收益率里的最低值。',
  },
  maxWinStreak: {
    name: '最大连盈',
    english: 'Max win streak',
    intro: '连续盈利的卖出笔数最长纪录；平局会中断计数。',
  },
  maxLossStreak: {
    name: '最大连亏',
    english: 'Max loss streak',
    intro: '连续亏损的卖出笔数最长纪录；平局会中断计数。',
  },
  avgWin: {
    name: '平均盈利',
    english: 'Average win',
    intro: '所有盈利卖出笔的平均盈利金额。',
  },
  avgLoss: {
    name: '平均亏损',
    english: 'Average loss',
    intro: '所有亏损卖出笔的平均亏损金额，按正数显示。',
  },
  bestTrade: {
    name: '单笔最佳金额',
    english: 'Best trade',
    intro: '单笔卖出的最大盈利金额。',
  },
  worstTrade: {
    name: '单笔最差金额',
    english: 'Worst trade',
    intro: '单笔卖出的最大亏损金额，按负数显示。',
  },
  expectancy: {
    name: '每笔期望',
    english: 'Expectancy',
    intro: '所有卖出笔的平均盈亏金额；为正才说明这套规则长期能重复盈利。',
  },
  realizedPnl: {
    name: '已实现盈亏',
    english: 'Realized P&L',
    intro: '所有已卖出成交的盈亏合计，已经落袋。',
  },
  unrealizedPnl: {
    name: '浮动盈亏',
    english: 'Unrealized P&L',
    intro: '当前持仓按最新收盘价估值相对成本价的盈亏，还没卖出。',
  },
  avgEntryRank: {
    name: '平均买入名次',
    english: 'Average entry rank',
    intro: '买入成交在当日信号榜单里的平均名次；数字越小说明买得越靠前。',
  },
  turnover: {
    name: '换手倍数',
    english: 'Turnover',
    intro: '累计买卖成交金额 ÷ 初始资金，衡量这段时间一共换了多少倍本金。',
  },
  maxWeight: {
    name: '最大单只权重',
    english: 'Max weight',
    intro: '市值最大的单只持仓占总资产的比例，衡量个股集中风险。',
  },
  top3Weight: {
    name: '前三大权重',
    english: 'Top-3 weight',
    intro: '前三大持仓合计占总资产的比例。',
  },
  hhi: {
    name: '赫芬达尔指数',
    english: 'Herfindahl-Hirschman Index（HHI）',
    intro: '各持仓权重的平方和：越接近 1 越集中，越接近 0 越分散。',
  },
  cashRatio: {
    name: '现金占比',
    english: 'Cash ratio',
    intro: '现金占总资产的比例；满仓时接近 0。',
  },
}
