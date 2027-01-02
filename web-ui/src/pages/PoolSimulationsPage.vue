<script setup lang="ts">
import { curveHoverIndex } from '../utils/chart'
import { computed, onActivated, onDeactivated, ref, watch } from 'vue'
import AppTopbar from '../components/AppTopbar.vue'
import ResultDisclaimer from '../components/ResultDisclaimer.vue'
import IndividualResearchBacktestDetail from '../components/IndividualResearchBacktestDetail.vue'
import SimulationCompareDialog from '../components/SimulationCompareDialog.vue'
import PageGuide from '../components/PageGuide.vue'
import TermHint from '../components/TermHint.vue'
import { createRequestClient, ApiError } from '../api/client'
import { formatNumber, formatPercent, formatSignedPercent } from '../utils/format'
import { extent } from '../utils/numeric'
import { SIMULATION_COLORS, SIMULATION_COMPARE_LIMIT, SIMULATION_RANK_LABELS as rankLabels } from '../utils/simulationCompare'
import type { IndividualResearchFullBacktest } from '../types'

const endpoint = '/api/v1/strategy-pool/simulations'
const request = createRequestClient({ errorClass: ApiError, messages: { fallback: '模拟盘请求失败' } })
type Objective = 'annual_return' | 'sharpe'
type Trade = { date: string; signal_date: string; symbol: string; name?: string | null; direction: string; price: number; size: number; reason: string; rank?: number; pnl?: number }
type Position = { market: string; code: string; name: string | null; size: number; entry_price: number; mark: number; entry_date: string; latest_change_pct?: number | null; latest_change_date?: string | null }
type MarketCapStyle = {
  as_of: string | null; count: number; covered: number; total_positions: number
  median_mv: number; mean_mv: number
  buckets: { key: string; label: string; count: number; ratio: number }[]
  positions: { symbol: string; name?: string | null; float_mv: number }[]
}
type PeriodRow = {
  key: string; label: string; start?: string | null; days?: number
  strategy: number | null; benchmark: number | null; smallcap: number | null; nasdaq: number | null; holdings: number | null
  excess_benchmark: number | null; excess_smallcap: number | null; excess_nasdaq: number | null; excess_holdings: number | null
}
type SimulationMetrics = {
  trading: {
    closed: number; win_rate: number | null; payoff_ratio: number | null
    profit_factor: number | null; avg_win: number | null; avg_loss: number | null
    best_trade: number | null; worst_trade: number | null; expectancy: number | null
    avg_trade_return: number | null; best_trade_return: number | null; worst_trade_return: number | null
    max_win_streak: number; max_loss_streak: number; avg_holding_days: number | null
    realized_pnl: number; unrealized_pnl: number; avg_rank: number | null
  }
  risk: {
    max_drawdown: number; max_drawdown_days: number; avg_drawdown: number | null
    current_drawdown: number; underwater_ratio: number | null; sample_days: number
    annual_return: number | null; volatility: number | null; downside_volatility: number | null
    sharpe: number | null; sortino: number | null; calmar: number | null; var95: number | null
    cvar95: number | null; recovery_factor: number | null; ulcer: number | null
    martin: number | null; omega: number | null; gain_to_pain: number | null
    skew: number | null; kurtosis: number | null; tail_ratio: number | null
    max_daily_gain: number | null; max_daily_loss: number | null
    daily_win_rate: number | null; avg_daily_return: number | null
    max_up_streak: number; max_down_streak: number
  }
  relative: {
    days: number; beta: number | null; correlation: number | null
    tracking_error: number | null; information_ratio: number | null
    up_capture: number | null; down_capture: number | null; excess_max_drawdown: number | null
    alpha: number | null; treynor: number | null
  }
  concentration: {
    max_weight: number | null; top3_weight: number | null
    hhi: number | null; cash_ratio: number | null
  }
  ranges: PeriodRow[]
  stages: PeriodRow[]
}
type Simulation = {
  id: string; name: string; objective: Objective; ranking: string; min_days: number; direction: string
  start_date: string; initial_cash: number; paused: boolean; warning?: string
  cash: number; value: number; total_return: number; max_drawdown: number
  turnover: number; holding_count: number; max_positions?: number
  equity: { date: string; value: number }[]
  positions?: Position[]; trades?: Trade[]; trades_total?: number; all_trades?: Trade[]; rebalance_band_pct?: number
  empty_months?: number[]; reduced_months?: number[]; reduced_position_pct?: number
  market_cap_style?: MarketCapStyle | null
  benchmark?: { label?: string; dates: string[]; totals: number[] } | null
  smallcap_benchmark?: { label?: string; dates: string[]; totals: number[] } | null
  nasdaq_benchmark?: { label?: string; dates: string[]; totals: number[] } | null
  holdings_benchmark?: { label?: string; dates: string[]; totals: number[] } | null
  next_actions?: {
    signal_date: string; warning?: string | null
    actions: { direction: string; symbol: string; name?: string | null; reason: string; kind?: string }[]
  } | null
  day_return?: number | null; benchmark_return?: number | null; smallcap_return?: number | null; nasdaq_return?: number | null; holdings_return?: number | null
  benchmark_day_return?: number | null; smallcap_day_return?: number | null; nasdaq_day_return?: number | null; holdings_day_return?: number | null
  excess_benchmark?: number | null; excess_smallcap?: number | null; excess_nasdaq?: number | null; excess_holdings?: number | null
  metrics?: SimulationMetrics
}

const signalRanks = ['default', 'win_rate', 'payoff_ratio', 'annual_return', 'sharpe', 'composite'] as const
type Rank = keyof typeof rankLabels
function signalRank(value: string | null): Rank {
  return signalRanks.find(rank => rank === value) ?? 'default'
}
const labels = { annual_return: '年化收益', sharpe: '夏普' }
const query = new URLSearchParams(window.location.search)
const objective = ref<Objective>(query.get('objective') === 'sharpe' ? 'sharpe' : 'annual_return')
const initialRank = query.get('ranking')
const ranking = ref<Rank>(signalRank(initialRank))
const name = ref('')
const cash = ref(1_000_000)
const maxPositions = ref(5)
const rebalanceBand = ref(5)
const emptyMonths = ref<number[]>([])
const reducedMonths = ref<number[]>([])
const reducedPct = ref(50)
const monthChoices = Array.from({ length: 12 }, (_, index) => index + 1)
const loadingDays = ref(false)
const days = ref<string[]>([])
const requestedDate = ref(query.get('start_date') ?? '')
const startDate = ref(requestedDate.value)
const creating = ref(query.get('create') === '1')
const busy = ref(false)
const error = ref('')
const items = ref<Simulation[]>([])
const detail = ref<Simulation | null>(null)
const selectedIds = ref<string[]>([])
const compareOpen = ref(false)
const compareHint = ref('')
// 净值对比表：默认按累计收益从高到低；点列头在从高到低与从低到高之间切换。
type SimulationSortColumn = 'total_return' | 'day_return' | 'max_drawdown'
const sortColumn = ref<SimulationSortColumn>('total_return')
const sortDirection = ref<'asc' | 'desc'>('desc')
const offset = ref(0)
const pageSize = 50
const dailyPage = ref(0)
const dailyPageSize = computed(() => Math.max(1, (detail.value?.metrics?.ranges.length ?? 6) - 1))
const dailyReturns = computed(() => {
  const item = detail.value
  if (!item) return []
  let previous = item.initial_cash
  return [...item.equity].sort((a, b) => a.date.localeCompare(b.date)).map(point => {
    const change = previous > 0 ? point.value / previous - 1 : null
    previous = point.value
    return { date: point.date, change }
  }).reverse()
})
const dailyPages = computed(() => Math.max(1, Math.ceil(dailyReturns.value.length / dailyPageSize.value)))
const visibleDailyPage = computed(() => Math.min(dailyPage.value, dailyPages.value - 1))
const dailyRows = computed(() => {
  const start = visibleDailyPage.value * dailyPageSize.value
  return dailyReturns.value.slice(start, start + dailyPageSize.value)
})
const colors = SIMULATION_COLORS
let interval: number | undefined
let previousSearch = window.location.search
let daysRequest = 0
let listRequest = 0
let detailRequest = 0

function showError(exc: unknown): void {
  error.value = exc instanceof Error ? exc.message : '模拟盘请求失败'
}

async function loadDays(): Promise<void> {
  const token = ++daysRequest
  loadingDays.value = true
  try {
    const response = await request<{ data: string[] }>(`${endpoint}/signal-days?objective=${objective.value}&ranking=${ranking.value}`)
    if (token !== daysRequest) return
    days.value = response.data
    if (!days.value.includes(startDate.value)) {
      startDate.value = requestedDate.value ? '' : days.value[0] ?? ''
    }
  } catch (exc) { if (token === daysRequest) showError(exc) }
  finally { if (token === daysRequest) loadingDays.value = false }
}

async function refresh(): Promise<void> {
  // 定时刷新与删除/重命名后的刷新可能并发；没有序号时先发的旧响应后到，
  // 会把刚删掉的盘写回列表（直到下个 tick 才消失）。
  const token = ++listRequest
  try {
    const response = await request<{ data: Simulation[] }>(endpoint)
    if (token !== listRequest) return
    items.value = response.data
    // 已删掉的模拟盘不再参与对比；选中的盘不足 2 个时关掉对比弹窗。
    const known = new Set(response.data.map(item => item.id))
    selectedIds.value = selectedIds.value.filter(id => known.has(id))
    if (compareOpen.value && selectedIds.value.length < 2) compareOpen.value = false
  } catch (exc) { if (token === listRequest) showError(exc) }
}

/** 勾选 / 取消勾选参与对比的模拟盘；一次最多对比 6 个，与曲线配色一致。 */
function toggleSelection(id: string, event: Event): void {
  const index = selectedIds.value.indexOf(id)
  if (index >= 0) {
    selectedIds.value.splice(index, 1)
    compareHint.value = ''
    return
  }
  if (selectedIds.value.length >= SIMULATION_COMPARE_LIMIT) {
    if (event.currentTarget instanceof HTMLInputElement) event.currentTarget.checked = false
    compareHint.value = `一次最多对比 ${SIMULATION_COMPARE_LIMIT} 个模拟盘`
    return
  }
  compareHint.value = ''
  selectedIds.value.push(id)
}

async function select(id: string, pageOffset = 0): Promise<void> {
  const token = ++detailRequest
  try {
    const response = await request<{ data: Simulation }>(`${endpoint}/${id}?offset=${pageOffset}&limit=${pageSize}`)
    if (token !== detailRequest) return
    if (detail.value?.id !== id) dailyPage.value = 0
    detail.value = response.data
    offset.value = pageOffset
  } catch (exc) { if (token === detailRequest) showError(exc) }
}

/** 定时刷新当前详情：不递增 detailRequest，避免抢走用户刚点的那次选择。 */
async function refreshDetail(): Promise<void> {
  const id = detail.value?.id
  if (!id) return
  const token = detailRequest
  try {
    const response = await request<{ data: Simulation }>(`${endpoint}/${id}?offset=${offset.value}&limit=${pageSize}`)
    if (token !== detailRequest || detail.value?.id !== id) return
    detail.value = response.data
  } catch (exc) { if (token === detailRequest) showError(exc) }
}

async function create(): Promise<void> {
  const hasReducedMonths = reducedMonths.value.length > 0
  const reducedPositionPct = hasReducedMonths ? reducedPct.value : 50
  if (
    hasReducedMonths
    && (typeof reducedPositionPct !== 'number' || !Number.isInteger(reducedPositionPct)
      || reducedPositionPct < 1 || reducedPositionPct > 100)
  ) {
    error.value = '降仓后仓位比例需为 1–100 的整数'
    return
  }
  busy.value = true
  error.value = ''
  try {
    const response = await request<{ data: { id: string } }>(endpoint, {
      method: 'POST', body: JSON.stringify({
        name: name.value, objective: objective.value, ranking: ranking.value,
        start_date: startDate.value, initial_cash: cash.value, max_positions: maxPositions.value,
        rebalance_band_pct: rebalanceBand.value,
        empty_months: [...emptyMonths.value].sort((a, b) => a - b),
        reduced_months: [...reducedMonths.value].sort((a, b) => a - b),
        reduced_position_pct: reducedPositionPct,
      }),
    })
    creating.value = false
    name.value = ''
    await refresh()
    await select(response.data.id)
  } catch (exc) { showError(exc) }
  finally { busy.value = false }
}

async function rebuild(item: Simulation): Promise<void> {
  const confirmed = window.confirm(
    `用当前历史信号重建模拟盘「${item.name}」？\n\n`
    + `现有持仓、成交和净值记录会被清空，并从起始日 ${item.start_date} 重新回放；`
    + '重建后的结果与当前代码口径一致。',
  )
  if (!confirmed) return
  busy.value = true
  error.value = ''
  try {
    const response = await request<{ data: { id: string } }>(`${endpoint}/${item.id}/rebuild`, {
      method: 'POST',
    })
    if (detail.value?.id === item.id) detail.value = null
    await refresh()
    await select(response.data.id)
  } catch (exc) { showError(exc) }
  finally { busy.value = false }
}

async function rename(item: Simulation): Promise<void> {
  const next = window.prompt('输入新的模拟盘名称', item.name)?.trim()
  if (!next || next === item.name) return
  busy.value = true
  error.value = ''
  try {
    await request(`${endpoint}/${item.id}`, { method: 'PATCH', body: JSON.stringify({ name: next }) })
    if (detail.value?.id === item.id) detail.value = { ...detail.value, name: next }
    await refresh()
  } catch (exc) { showError(exc) }
  finally { busy.value = false }
}

async function remove(item: Simulation): Promise<void> {
  if (!window.confirm(`删除模拟盘「${item.name}」？该盘的持仓、成交和净值记录将一并删除，且无法恢复。`)) return
  busy.value = true
  error.value = ''
  try {
    await request(`${endpoint}/${item.id}`, { method: 'DELETE' })
    if (detail.value?.id === item.id) detail.value = null
    await refresh()
  } catch (exc) { showError(exc) }
  finally { busy.value = false }
}

watch([objective, ranking], () => { void loadDays() })
watch(emptyMonths, months => {
  if (reducedMonths.value.some(month => months.includes(month))) {
    reducedMonths.value = reducedMonths.value.filter(month => !months.includes(month))
  }
})
watch(reducedMonths, months => {
  if (emptyMonths.value.some(month => months.includes(month))) {
    emptyMonths.value = emptyMonths.value.filter(month => !months.includes(month))
  }
})
onActivated(() => {
  const search = window.location.search
  if (search !== previousSearch) {
    previousSearch = search
    const params = new URLSearchParams(search)
    if (params.has('ranking') || params.get('create') === '1') {
      creating.value = params.get('create') === '1'
      objective.value = params.get('objective') === 'sharpe' ? 'sharpe' : 'annual_return'
      const rank = params.get('ranking')
      ranking.value = signalRank(rank)
      requestedDate.value = params.get('start_date') ?? ''
      startDate.value = requestedDate.value
    }
  }
  void refresh()
  void loadDays()
  interval = window.setInterval(() => {
    void refresh()
    void refreshDetail()
  }, 30_000)
})
onDeactivated(() => {
  window.clearInterval(interval)
  compareOpen.value = false
})

/**
 * 读取模拟盘在某一列上的排序值。
 *
 * @param item 模拟盘列表项。
 * @param column 参与排序的列。
 * @returns 可比较的数值；取不到（如尚无最新交易日净值）时返回 null。
 */
function sortMetric(item: Simulation, column: SimulationSortColumn): number | null {
  const value = column === 'total_return'
    ? item.total_return
    : column === 'day_return' ? item.day_return ?? null : item.max_drawdown
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

// 取不到当列数据的盘无论升降都排在末尾，避免空值顶到第一行；同值时保留后端顺序。
const sortedItems = computed(() => {
  const column = sortColumn.value
  const sign = sortDirection.value === 'asc' ? 1 : -1
  return [...items.value].sort((left, right) => {
    const a = sortMetric(left, column)
    const b = sortMetric(right, column)
    if (a === null || b === null) {
      if (a === null && b === null) return 0
      return a === null ? 1 : -1
    }
    return sign * (a - b)
  })
})

/**
 * 切换对比表排序：点同一列翻转方向，点其他列从高到低开始。
 *
 * @param column 被点击的列。
 */
function setSort(column: SimulationSortColumn): void {
  if (sortColumn.value === column) {
    sortDirection.value = sortDirection.value === 'desc' ? 'asc' : 'desc'
    return
  }
  sortColumn.value = column
  sortDirection.value = 'desc'
}

/** 列头箭头只在当前排序列上显示，标明当前方向。 */
function sortGlyph(column: SimulationSortColumn): string {
  if (sortColumn.value !== column) return ''
  return sortDirection.value === 'asc' ? ' ↑' : ' ↓'
}

/** 列头悬停提示：说明下一次点击会得到的排序结果。 */
function sortHint(column: SimulationSortColumn, label: string): string {
  if (sortColumn.value !== column) return `点击按${label}从高到低排序；再点改为从低到高`
  return sortDirection.value === 'desc'
    ? `当前按${label}从高到低排序；点击改为从低到高`
    : `当前按${label}从低到高排序；点击改为从高到低`
}

// 成立日按 0 收益起画：模拟盘在首批信号日建仓、次日开盘才成交，净值从下一个
// 交易日起才有值；不补这个点，只有一天净值时连不成线，也看不出从 0 起步。
function equitySeries(item: Simulation): { date: string; value: number }[] {
  const series = item.equity.slice()
  if (series.length && item.start_date && series[0]!.date > item.start_date) {
    series.unshift({ date: item.start_date, value: item.initial_cash })
  }
  return series
}

// 持仓金额按最新收盘价算市值；占比以总资产为分母，与「最大单只权重」同一口径，
// 总资产为 0 时返回 null 显示 —，不拿股数或成本去凑一个占比。
function strategyDetailHref(market: string, code: string): string {
  const params = new URLSearchParams({
    objective: detail.value?.objective ?? 'annual_return',
    // 带上当前模拟盘页面地址，详情页的返回链接可以回到这里。
    back: window.location.pathname + window.location.search,
  })
  return `/strategy-pool/${market}/${code}?${params.toString()}`
}

type PnlSortKey = 'net' | 'holdingDays' | 'tradeCount'
const pnlSortKey = ref<PnlSortKey>('net')
const pnlDescending = ref(true)
const pnlPage = ref(0)
const pnlPageSize = 10

function sortPnl(key: PnlSortKey): void {
  pnlDescending.value = pnlSortKey.value === key ? !pnlDescending.value : true
  pnlSortKey.value = key
  pnlPage.value = 0
}

function pnlSortDirection(key: PnlSortKey): 'descending' | 'ascending' | undefined {
  return pnlSortKey.value === key ? (pnlDescending.value ? 'descending' : 'ascending') : undefined
}

function pnlSortArrow(key: PnlSortKey): string {
  return pnlSortKey.value === key ? (pnlDescending.value ? ' ↓' : ' ↑') : ''
}

const pnlBySymbol = computed(() => {
  const grouped = new Map<string, {
    symbol: string; name?: string | null; buys: number; sells: number; profit: number; loss: number
    shares: number; opened: number; holdingDays: number
  }>()
  const end = Date.parse(detail.value?.equity.at(-1)?.date ?? '')
  const trades = [...(detail.value?.all_trades ?? [])].sort((a, b) => a.date.localeCompare(b.date))
  for (const trade of trades) {
    if (trade.direction !== 'BUY' && trade.direction !== 'SELL') continue
    const row = grouped.get(trade.symbol) ?? {
      symbol: trade.symbol, buys: 0, sells: 0, profit: 0, loss: 0, shares: 0, opened: 0, holdingDays: 0,
    }
    const day = Date.parse(trade.date)
    if (trade.name) row.name = trade.name
    if (trade.direction === 'BUY') {
      row.buys += 1
      if (row.shares === 0) row.opened = day
      row.shares += trade.size
    } else {
      row.sells += 1
      if (typeof trade.pnl === 'number' && Number.isFinite(trade.pnl)) {
        row.profit += Math.max(0, trade.pnl)
        row.loss += Math.min(0, trade.pnl)
      }
      if (row.shares > 0) {
        row.shares = Math.max(0, row.shares - trade.size)
        if (row.shares === 0) row.holdingDays += holdingSpan(row.opened, day)
      }
    }
    grouped.set(trade.symbol, row)
  }
  return [...grouped.values()]
    .map(row => ({
      ...row,
      net: row.profit + row.loss,
      tradeCount: row.buys + row.sells,
      holdingDays: row.buys ? row.holdingDays + (row.shares > 0 ? holdingSpan(row.opened, end) : 0) : null,
    }))
})

const sortedPnl = computed(() => [...pnlBySymbol.value].sort((a, b) => {
  const left = a[pnlSortKey.value]
  const right = b[pnlSortKey.value]
  if (left === null && right !== null) return 1
  if (right === null && left !== null) return -1
  return ((left ?? 0) - (right ?? 0)) * (pnlDescending.value ? -1 : 1) || a.symbol.localeCompare(b.symbol)
}))
const pnlPages = computed(() => Math.max(1, Math.ceil(sortedPnl.value.length / pnlPageSize)))
const visiblePnlPage = computed(() => Math.min(pnlPage.value, pnlPages.value - 1))
const pnlRows = computed(() => {
  const start = visiblePnlPage.value * pnlPageSize
  return sortedPnl.value.slice(start, start + pnlPageSize)
})
watch(() => detail.value?.id, () => { pnlPage.value = 0 })

function holdingSpan(start: number, end: number): number {
  return Number.isFinite(start) && Number.isFinite(end)
    ? Math.max(0, Math.round((end - start) / 86_400_000))
    : 0
}

function positionValue(position: Position): number {
  return position.size * position.mark
}

function positionWeight(position: Position): number | null {
  const total = detail.value?.value ?? 0
  return total > 0 ? positionValue(position) / total : null
}

/**
 * 计算单只持仓的持仓天数。
 *
 * 与「平均持仓」一致，按自然日计算：从建仓日到最新净值日。没有净值或日期
 * 无效时返回 null，页面显示「—」，不拿今天去凑一个数。
 *
 * @param position 当前持仓。
 * @returns 自然日天数；无法计算时返回 null。
 */
function positionHoldingDays(position: Position): number | null {
  const end = detail.value?.equity.at(-1)?.date
  if (!end) return null
  const startTime = Date.parse(position.entry_date)
  const endTime = Date.parse(end)
  if (!Number.isFinite(startTime) || !Number.isFinite(endTime) || endTime < startTime) return null
  return Math.round((endTime - startTime) / 86_400_000)
}

/** 当前持仓的持仓天数文案；取不到时显示 —。 */
function positionHoldingDaysText(position: Position): string {
  const days = positionHoldingDays(position)
  return days === null ? '—' : `${days} 天`
}

const chart = computed(() => {
  const seriesByItem = items.value.map(item => equitySeries(item))
  const values = seriesByItem.flatMap((series, index) => series.map(point => ({
    date: Date.parse(point.date), value: point.value / items.value[index]!.initial_cash - 1,
  })))
  if (!values.length) return null
  // 净值点数会随账户数与交易日累积；spread 求极值在 10 万级输入上会触发
  // RangeError，改用单次遍历，并把 0 作为收益轴的基准种子。
  const { min: start, max: end } = extent(values.map(p => p.date))
  const { min: low, max: high } = extent(values.map(p => p.value), 0)
  const span = Math.max(0.001, high - low)
  // 多日横轴只铺各条曲线里真实出现过的交易日，周末与节假日不占宽度；
  // 只有一天净值时把横轴前后各铺两天：日期照常按整段写，点位仍在中间。
  const single = start === end
  const axisTimes = [...new Set(seriesByItem.flatMap(series => series.map(p => Date.parse(p.date))))]
    .sort((left, right) => left - right)
  const axisIndex = new Map(axisTimes.map((time, index) => [time, index]))
  const pad = single ? 2 * 86_400_000 : 0
  const axisStart = start - pad, axisEnd = end + pad
  const x = single
    ? (time: number) => 62 + (time - axisStart) / Math.max(1, axisEnd - axisStart) * 712
    : (time: number) => 62 + (axisIndex.get(time) ?? 0) / Math.max(1, axisTimes.length - 1) * 712
  const xTicks = single
    ? Array.from({ length: 5 }, (_, index) => {
      const time = axisStart + (axisEnd - axisStart) * index / 4
      return {
        x: x(time),
        label: new Date(time).toISOString().slice(0, 10),
        anchor: index === 0 ? 'start' : index === 4 ? 'end' : 'middle',
      }
    })
    : Array.from({ length: 5 }, (_, index) => {
      const position = Math.round((axisTimes.length - 1) * index / 4)
      const time = axisTimes[position]!
      return {
        x: x(time),
        label: new Date(time).toISOString().slice(0, 10),
        anchor: position === 0 ? 'start' : position === axisTimes.length - 1 ? 'end' : 'middle',
      }
    }).filter((tick, index, all) => index === 0 || tick.label !== all[index - 1]!.label)
  return {
    low, high, xTicks, axisTimes, x,
    lines: items.value.map((item, index) => {
      // 只有一天净值时 polyline 画不出线：把点放中间并单独画圆点。
      const coords = seriesByItem[index]!.map(p => ({
        x: x(Date.parse(p.date)),
        y: 198 - (p.value / item.initial_cash - 1 - low) / span * 176,
      }))
      return {
        id: item.id, name: item.name, color: colors[index % colors.length],
        label: item.name,
        values: new Map(seriesByItem[index]!.map(p => [Date.parse(p.date), p.value / item.initial_cash - 1])),
        points: coords.map(c => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' '),
        dots: coords.length === 1 ? coords : [],
      }
    }).filter(line => line.points),
  }
})

type CurveRange = '1m' | '3m' | '6m' | '1y' | 'ytd' | 'all'
const curveRanges: { key: CurveRange; label: string }[] = [
  { key: '1m', label: '近 1 月' },
  { key: '3m', label: '近 3 月' },
  { key: '6m', label: '近半年' },
  { key: '1y', label: '近 1 年' },
  { key: 'ytd', label: '今年以来' },
  { key: 'all', label: '成立以来' },
]
const hoverIndex = ref<number | null>(null)
const curveHover = computed(() => {
  const data = chart.value
  const time = hoverIndex.value === null ? undefined : data?.axisTimes[hoverIndex.value]
  if (!data || time === undefined) return null
  return {
    date: new Date(time).toISOString().slice(0, 10),
    x: data.x(time),
    rows: data.lines.map(line => ({ label: line.label, value: line.values.get(time) })),
  }
})

function trackCurve(event: PointerEvent): void {
  hoverIndex.value = curveHoverIndex(event, 62, 774, 22, 198, chart.value?.axisTimes.length ?? 0)
}

watch(chart, () => { hoverIndex.value = null })

const curveRange = ref<CurveRange>('all')

function curveStart(end: string): string {
  if (curveRange.value === 'all') return ''
  const [year, month, day] = end.split('-').map(Number)
  if (curveRange.value === 'ytd') return `${year}-01-01`
  const months = { '1m': 1, '3m': 3, '6m': 6, '1y': 12 }[curveRange.value]
  const start = new Date(Date.UTC(year, month - 1 - months, 1))
  const monthEnd = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 1, 0))
  start.setUTCDate(Math.min(day, monthEnd.getUTCDate()))
  return start.toISOString().slice(0, 10)
}

const detailCurve = computed<IndividualResearchFullBacktest | null>(() => {
  const item = detail.value
  if (!item || !item.equity.length) return null
  const series = equitySeries(item)
  const end = series[series.length - 1].date
  const start = curveStart(end)
  const points = series.filter(point => point.date >= start)
  if (!points.length) return null
  // 子区间以窗口首日净值为基准，成立以来以初始资金为基准，起点都从 0 开始。
  const baseline = start ? points[0].value : item.initial_cash
  const trades = (item.all_trades ?? []).filter(trade => trade.date >= start)
  const events = new Map<string, Trade[]>()
  for (const trade of trades) events.set(trade.date, [...(events.get(trade.date) ?? []), trade])
  return {
    start_date: points[0].date,
    end_date: end,
    bars: points.length,
    closed_trades: trades.length,
    performance: {},
    benchmark: item.benchmark
      ? {
          label: item.benchmark.label ?? '对比基准',
          instrument_count: 1,
          total_return: null,
          annual_return: null,
          max_drawdown: null,
          dates: item.benchmark.dates,
          totals: item.benchmark.totals,
        }
      : null,
    equity_curve: points.map(point => ({
      date: point.date,
      return_pct: point.value / baseline - 1,
      trade_directions: (events.get(point.date) ?? []).map(trade => trade.direction),
      trade_events: events.get(point.date) ?? [],
    })),
    trades: [],
  }
})

// 详情曲线除沪深300外叠加的对比基准：中证2000 → 纳指 → 持仓等权。
const detailExtraBenchmarks = computed(() => {
  const item = detail.value
  if (!item) return []
  return [item.smallcap_benchmark, item.nasdaq_benchmark, item.holdings_benchmark]
    .filter((benchmark): benchmark is { label?: string; dates: string[]; totals: number[] } => Boolean(benchmark))
})
</script>

<template>
  <div class="screen-page simulation-page">
    <AppTopbar />
    <main class="content-shell simulation-shell">
      <a class="simulation-back" href="/strategy-pool">← 返回全市场策略池</a>
      <PageGuide page-key="strategy-pool" />
      <header class="simulation-header">
        <div>
          <p class="eyebrow">STRATEGY POOL / SIMULATIONS</p>
          <h1>榜单模拟盘</h1>
          <p class="simulation-copy">按买入信号榜建仓，默认持有上限为 5 只。次日开盘先卖出，再补空出的仓位；单只权重偏离目标（1/持仓上限）超过设定阈值时，同日开盘再平衡。按开盘价成交，不计佣金、印花税和滑点。</p>
        </div>
        <button v-if="!creating" class="button-primary" type="button" @click="creating = true">创建模拟盘</button>
      </header>
      <p v-if="error" class="notice error-notice" role="alert">{{ error }}</p>
      <section v-if="creating" class="panel-card">
        <div class="simulation-section-heading">
          <h2>创建模拟盘</h2>
          <button class="text-button" type="button" @click="creating = false">收起创建表单</button>
        </div>
        <form class="simulation-form" @submit.prevent="create">
          <label>名称<input v-model.trim="name" type="text" placeholder="例如：全区间综合榜" required maxlength="80" /></label>
          <label>策略目标<select v-model="objective"><option value="annual_return">年化收益</option><option value="sharpe">夏普</option></select></label>
          <label>榜单<select v-model="ranking"><option v-for="key in signalRanks" :key="key" :value="key">{{ rankLabels[key] }}</option></select></label>
          <label>首批信号日<select v-model="startDate" required :disabled="loadingDays || !days.length"><option value="" disabled>{{ loadingDays ? '正在读取…' : days.length ? '请选择信号日' : '暂无可用日期' }}</option><option v-for="day in days" :key="day" :value="day">{{ day }}</option></select></label>
          <label>持仓上限（只）<input v-model.number="maxPositions" data-testid="simulation-max-positions" type="number" min="1" max="100" step="1" required /></label>
          <label>再平衡阈值（百分点）<input v-model.number="rebalanceBand" data-testid="simulation-rebalance-band" type="number" min="0" max="100" step="1" placeholder="0 表示关闭" required /></label>
          <label>初始资金<input v-model.number="cash" type="number" min="1000" max="100000000" required /></label>
          <div class="simulation-month-field">
            <span>空仓月份（整月清仓停买）</span>
            <div class="simulation-month-grid" data-testid="simulation-empty-months">
              <label v-for="month in monthChoices" :key="`empty-${month}`"><input v-model="emptyMonths" type="checkbox" :value="month" :disabled="reducedMonths.includes(month)" />{{ month }}月</label>
            </div>
          </div>
          <div class="simulation-month-field">
            <span>降仓月份（按比例缩减仓位）</span>
            <div class="simulation-month-grid" data-testid="simulation-reduced-months">
              <label v-for="month in monthChoices" :key="`reduced-${month}`"><input v-model="reducedMonths" type="checkbox" :value="month" :disabled="emptyMonths.includes(month)" />{{ month }}月</label>
            </div>
          </div>
          <label>降仓后仓位比例（%）<input v-model.number="reducedPct" data-testid="simulation-reduced-pct" type="number" min="1" max="100" step="1" :required="reducedMonths.length > 0" :disabled="!reducedMonths.length" /></label>
          <div class="simulation-form-footer">
            <p v-if="!loadingDays && !days.length" class="simulation-copy">
              暂无可用日期。旧版信号缺少排序归档，请到 <a class="simulation-back" href="/strategy-pool">全市场策略池</a> 完成一轮新版信号扫描。
            </p>
            <p v-else-if="!loadingDays && requestedDate && !days.includes(requestedDate)" class="simulation-copy">原选日期没有此排序的归档；指标排序需该日完成新版信号扫描，旧信号日只能按默认顺序回放。</p>
            <button class="button-secondary" type="button" :disabled="loadingDays" @click="loadDays">刷新日期</button>
            <button class="button-primary" type="submit" :disabled="busy || loadingDays || !startDate">{{ busy ? '正在创建…' : '创建并回放' }}</button>
          </div>
        </form>
      </section>

      <section class="panel-card">
        <div class="simulation-section-heading">
          <h2>净值对比</h2>
          <div class="simulation-compare-bar">
            <small v-if="compareHint" role="status" data-testid="simulation-compare-hint">{{ compareHint }}</small>
            <small v-else>{{ items.length }} 个模拟盘</small>
            <button
              class="button-secondary" type="button" data-testid="simulation-compare-open"
              :disabled="selectedIds.length < 2" :title="`勾选 2–${SIMULATION_COMPARE_LIMIT} 个模拟盘后对比`"
              @click="compareOpen = true"
            >对比{{ selectedIds.length ? `这 ${selectedIds.length} 个` : '' }}</button>
          </div>
        </div>
        <template v-if="chart">
          <div class="simulation-legend"><span v-for="line in chart.lines" :key="line.id" :style="{ color: line.color }">{{ line.name }}</span></div>
          <div class="simulation-hover-plot">
            <svg @pointermove="trackCurve" @pointerleave="hoverIndex = null" class="simulation-chart" viewBox="0 0 800 225" role="img" aria-label="模拟盘累计收益对比">
              <path d="M62 22V198H774" fill="none" stroke="currentColor" />
              <text x="54" y="24" text-anchor="end">{{ formatPercent(chart.high) }}</text>
              <text x="54" y="199" text-anchor="end">{{ formatPercent(chart.low) }}</text>
              <text v-for="tick in chart.xTicks" :key="tick.x" :x="tick.x" y="218" :text-anchor="tick.anchor">{{ tick.label }}</text>
              <g v-for="line in chart.lines" :key="line.id">
                <polyline :points="line.points" :stroke="line.color" fill="none" stroke-width="2.5" />
                <circle v-for="(dot, index) in line.dots" :key="index" :cx="dot.x" :cy="dot.y" r="3.5" :fill="line.color" />
              </g>
              <line v-if="curveHover" :x1="curveHover.x" :x2="curveHover.x" y1="22" y2="198" class="curve-hover-guide" />
            </svg>
            <div v-if="curveHover" class="curve-hover-card" :class="{ 'curve-hover-left': curveHover.x > 400 }" role="tooltip">
              <strong>{{ curveHover.date }} · 累计收益</strong>
              <div v-for="(row, index) in curveHover.rows" :key="index">
                <span>{{ row.label }}</span><b>{{ row.value === undefined ? '—' : formatPercent(row.value) }}</b>
              </div>
            </div>
          </div>
        </template>
        <p v-else class="simulation-empty">{{ items.length ? '等待下一交易日行情与信号齐备后生成净值。' : '还没有模拟盘，创建后可在这里对比收益。' }}</p>
        <div v-if="items.length" class="table-wrap">
          <table data-testid="simulation-comparison-table">
            <thead><tr><th>勾选</th><th>模拟盘</th><th>榜单</th><th>持仓</th><th><button class="simulation-sort" type="button" data-testid="simulation-sort-total-return" :title="sortHint('total_return', '累计收益')" @click="setSort('total_return')">累计收益{{ sortGlyph('total_return') }}</button></th><th><button class="simulation-sort" type="button" data-testid="simulation-sort-day-return" :title="sortHint('day_return', '最新交易日收益')" @click="setSort('day_return')">最新交易日收益{{ sortGlyph('day_return') }}</button></th><th>沪深300同期</th><th>中证2000同期</th><th>纳斯达克同期</th><th>持仓等权同期</th><th><button class="simulation-sort" type="button" data-testid="simulation-sort-max-drawdown" :title="sortHint('max_drawdown', '最大回撤')" @click="setSort('max_drawdown')">最大回撤{{ sortGlyph('max_drawdown') }}</button></th><th>换手倍数</th><th>状态</th></tr></thead>
            <tbody>
              <tr v-for="item in sortedItems" :key="item.id">
                <td><input type="checkbox" :checked="selectedIds.includes(item.id)" :aria-label="`选择 ${item.name} 参与对比`" :data-testid="`simulation-pick-${item.id}`" @change="toggleSelection(item.id, $event)"></td>
                <td><button class="text-button simulation-name" type="button" :aria-pressed="detail?.id === item.id" @click="select(item.id)">{{ item.name }}</button><button class="text-button simulation-rename" type="button" :disabled="busy" @click="rename(item)">改名</button></td>
                <td>{{ labels[item.objective] }} · {{ rankLabels[item.ranking as Rank] }}</td>
                <td>{{ item.holding_count }}/{{ item.max_positions ?? 5 }}</td>
                <td>{{ formatSignedPercent(item.total_return) }}<small class="simulation-excess">较300 {{ formatSignedPercent(item.excess_benchmark ?? null) }} · 较2000 {{ formatSignedPercent(item.excess_smallcap ?? null) }} · 较纳指 {{ formatSignedPercent(item.excess_nasdaq ?? null) }} · 较持仓 {{ formatSignedPercent(item.excess_holdings ?? null) }}</small></td>
                <td>{{ formatSignedPercent(item.day_return ?? null) }}<small class="simulation-excess">{{ item.equity.at(-1)?.date ?? '—' }}</small></td>
                <td>
                  {{ formatSignedPercent(item.benchmark_return ?? null) }}
                  <small class="simulation-excess" title="基准最新净值相对上一交易日的涨跌幅">
                    较上日 <span :class="{ 'simulation-positive': (item.benchmark_day_return ?? 0) > 0, 'simulation-negative': (item.benchmark_day_return ?? 0) < 0 }">{{ formatSignedPercent(item.benchmark_day_return ?? null) }}</span>
                  </small>
                </td>
                <td>
                  {{ formatSignedPercent(item.smallcap_return ?? null) }}
                  <small class="simulation-excess" title="基准最新净值相对上一交易日的涨跌幅">
                    较上日 <span :class="{ 'simulation-positive': (item.smallcap_day_return ?? 0) > 0, 'simulation-negative': (item.smallcap_day_return ?? 0) < 0 }">{{ formatSignedPercent(item.smallcap_day_return ?? null) }}</span>
                  </small>
                </td>
                <td>
                  {{ formatSignedPercent(item.nasdaq_return ?? null) }}
                  <small class="simulation-excess" title="基准最新净值相对上一交易日的涨跌幅">
                    较上日 <span :class="{ 'simulation-positive': (item.nasdaq_day_return ?? 0) > 0, 'simulation-negative': (item.nasdaq_day_return ?? 0) < 0 }">{{ formatSignedPercent(item.nasdaq_day_return ?? null) }}</span>
                  </small>
                </td>
                <td>
                  {{ formatSignedPercent(item.holdings_return ?? null) }}
                  <small class="simulation-excess" title="基准最新净值相对上一交易日的涨跌幅">
                    较上日 <span :class="{ 'simulation-positive': (item.holdings_day_return ?? 0) > 0, 'simulation-negative': (item.holdings_day_return ?? 0) < 0 }">{{ formatSignedPercent(item.holdings_day_return ?? null) }}</span>
                  </small>
                </td>
                <td>{{ formatPercent(item.max_drawdown) }}</td><td>{{ formatNumber(item.turnover) }} 倍</td>
                <td><button class="button-secondary simulation-rebuild" type="button" :disabled="busy" data-testid="simulation-rebuild" @click="rebuild(item)">重建</button><button class="button-secondary simulation-delete" type="button" :disabled="busy" @click="remove(item)">删除</button><small v-if="item.warning">{{ item.warning }}</small></td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="detail" class="panel-card">
        <h2>{{ detail.name }} · 持仓与成交</h2>
        <p v-if="(detail.empty_months?.length ?? 0) > 0 || (detail.reduced_months?.length ?? 0) > 0" class="simulation-copy">
          月份规则：<template v-if="detail.empty_months?.length">空仓 {{ detail.empty_months.join('、') }} 月</template>
          <template v-if="detail.empty_months?.length && detail.reduced_months?.length"> · </template>
          <template v-if="detail.reduced_months?.length">降仓 {{ detail.reduced_months.join('、') }} 月（仓位 {{ detail.reduced_position_pct ?? 50 }}%）</template>
        </p>
        <dl class="simulation-metrics">
          <div><dt>总资产</dt><dd>{{ formatNumber(detail.value) }}</dd><TermHint class="metric-hint" term="totalAssets" /></div>
          <div><dt>现金</dt><dd>{{ formatNumber(detail.cash) }}</dd><TermHint class="metric-hint" term="availableCash" /></div>
          <div><dt>持仓</dt><dd>{{ detail.holding_count }} / {{ detail.max_positions ?? 5 }}</dd><TermHint class="metric-hint" term="holdingSlots" /></div>
        </dl>
        <div class="simulation-curve-heading">
          <h3>收益曲线</h3>
          <div v-if="detail.equity.length" class="segmented-tabs" role="group" aria-label="收益曲线区间">
            <button v-for="option in curveRanges" :key="option.key" :aria-pressed="curveRange === option.key" @click="curveRange = option.key">{{ option.label }}</button>
          </div>
        </div>
        <IndividualResearchBacktestDetail v-if="detailCurve" :backtest="detailCurve" :benchmark-label="detail.benchmark?.label" :extra-benchmarks="detailExtraBenchmarks" hide-metrics hide-trades return-curve hover-returns />
        <p v-else class="simulation-empty">等待下一交易日行情与信号齐备后生成净值。</p>
        <template v-if="detail.metrics">
          <div class="simulation-period-grid">
            <section>
              <h3>区间表现</h3>
              <div class="table-wrap">
                <table>
                  <thead><tr><th>区间</th><th>策略</th><th>沪深300</th><th>中证2000</th><th>纳斯达克</th><th>持仓等权</th><th>较300</th><th>较2000</th><th>较纳指</th><th>较持仓</th></tr></thead>
                  <tbody>
                    <tr v-for="row in detail.metrics.ranges" :key="row.key">
                      <td>{{ row.label }}</td>
                      <td>{{ formatSignedPercent(row.strategy) }}</td>
                      <td>{{ formatSignedPercent(row.benchmark) }}</td>
                      <td>{{ formatSignedPercent(row.smallcap ?? null) }}</td>
                      <td>{{ formatSignedPercent(row.nasdaq ?? null) }}</td>
                      <td>{{ formatSignedPercent(row.holdings) }}</td>
                      <td>{{ formatSignedPercent(row.excess_benchmark) }}</td>
                      <td>{{ formatSignedPercent(row.excess_smallcap ?? null) }}</td>
                      <td>{{ formatSignedPercent(row.excess_nasdaq ?? null) }}</td>
                      <td>{{ formatSignedPercent(row.excess_holdings) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </section>
            <section class="simulation-daily">
              <h3>组合每日涨跌</h3>
              <div class="table-wrap">
                <table>
                  <thead><tr><th>交易日</th><th>涨跌幅</th></tr></thead>
                  <tbody>
                    <tr v-for="row in dailyRows" :key="row.date">
                      <td>{{ row.date }}</td>
                      <td :class="{ 'simulation-positive': (row.change ?? 0) > 0, 'simulation-negative': (row.change ?? 0) < 0 }">{{ formatSignedPercent(row.change) }}</td>
                    </tr>
                    <tr v-if="!dailyRows.length"><td colspan="2">暂无每日净值</td></tr>
                  </tbody>
                </table>
              </div>
              <nav v-if="dailyPages > 1" class="simulation-daily-pagination" aria-label="每日涨跌分页">
                <button class="button-secondary" type="button" :disabled="visibleDailyPage === 0" @click="dailyPage = visibleDailyPage - 1">上一页</button>
                <span>{{ visibleDailyPage + 1 }} / {{ dailyPages }}</span>
                <button class="button-secondary" type="button" :disabled="visibleDailyPage + 1 >= dailyPages" @click="dailyPage = visibleDailyPage + 1">下一页</button>
              </nav>
            </section>
          </div>
          <h3>阶段收益</h3>
          <div class="table-wrap">
            <table>
              <thead><tr><th>区间</th><th>策略</th><th>沪深300</th><th>中证2000</th><th>纳斯达克</th><th>持仓等权</th></tr></thead>
              <tbody>
                <tr v-for="row in detail.metrics.stages" :key="row.key">
                  <td>{{ row.label }}（{{ row.days }} 个净值日）</td>
                  <td>{{ formatSignedPercent(row.strategy) }}</td>
                  <td>{{ formatSignedPercent(row.benchmark) }}</td>
                  <td>{{ formatSignedPercent(row.smallcap ?? null) }}</td>
                  <td>{{ formatSignedPercent(row.nasdaq ?? null) }}</td>
                  <td>{{ formatSignedPercent(row.holdings) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <h3>收益与回撤</h3>
          <dl class="simulation-metrics">
            <div><dt>年化收益</dt><dd>{{ formatPercent(detail.metrics.risk.annual_return) }}</dd><TermHint class="metric-hint" term="annualReturn" /></div>
            <div><dt>最大回撤</dt><dd>{{ formatPercent(detail.metrics.risk.max_drawdown) }}</dd><TermHint class="metric-hint" term="maxDrawdown" /></div>
            <div><dt>最长回撤持续</dt><dd>{{ detail.metrics.risk.max_drawdown_days }} 天</dd><TermHint class="metric-hint" term="maxDrawdownDays" /></div>
            <div><dt>当前回撤</dt><dd>{{ formatPercent(detail.metrics.risk.current_drawdown) }}</dd><TermHint class="metric-hint" term="currentDrawdown" /></div>
            <div><dt>平均回撤</dt><dd>{{ formatPercent(detail.metrics.risk.avg_drawdown) }}</dd><TermHint class="metric-hint" term="avgDrawdown" /></div>
            <div><dt>水下时间占比</dt><dd>{{ formatPercent(detail.metrics.risk.underwater_ratio) }}</dd><TermHint class="metric-hint" term="underwaterRatio" /></div>
            <div><dt>单日最大涨幅</dt><dd>{{ formatSignedPercent(detail.metrics.risk.max_daily_gain) }}</dd><TermHint class="metric-hint" term="maxDailyGain" /></div>
            <div><dt>单日最大跌幅</dt><dd>{{ formatSignedPercent(detail.metrics.risk.max_daily_loss) }}</dd><TermHint class="metric-hint" term="maxDailyLoss" /></div>
            <div><dt>日胜率</dt><dd>{{ formatPercent(detail.metrics.risk.daily_win_rate) }}</dd><TermHint class="metric-hint" term="dailyWinRate" /></div>
            <div><dt>日均收益</dt><dd>{{ formatSignedPercent(detail.metrics.risk.avg_daily_return) }}</dd><TermHint class="metric-hint" term="avgDailyReturn" /></div>
            <div><dt>最大连涨</dt><dd>{{ detail.metrics.risk.max_up_streak }} 日</dd><TermHint class="metric-hint" term="maxUpStreak" /></div>
            <div><dt>最大连亏</dt><dd>{{ detail.metrics.risk.max_down_streak }} 日</dd><TermHint class="metric-hint" term="maxDownStreak" /></div>
            <div><dt>恢复因子</dt><dd>{{ formatNumber(detail.metrics.risk.recovery_factor) }}</dd><TermHint class="metric-hint" term="recoveryFactor" /></div>
            <div><dt>溃疡指数</dt><dd>{{ formatPercent(detail.metrics.risk.ulcer) }}</dd><TermHint class="metric-hint" term="ulcer" /></div>
            <div><dt>日收益偏度</dt><dd>{{ formatNumber(detail.metrics.risk.skew) }}</dd><TermHint class="metric-hint" term="skew" /></div>
            <div><dt>日收益峰度</dt><dd>{{ formatNumber(detail.metrics.risk.kurtosis) }}</dd><TermHint class="metric-hint" term="kurtosis" /></div>
          </dl>
          <h3>风险调整</h3>
          <dl class="simulation-metrics">
            <div><dt>年化波动</dt><dd>{{ formatPercent(detail.metrics.risk.volatility) }}</dd><TermHint class="metric-hint" term="volatility" /></div>
            <div><dt>下行波动</dt><dd>{{ formatPercent(detail.metrics.risk.downside_volatility) }}</dd><TermHint class="metric-hint" term="downsideVolatility" /></div>
            <div><dt>夏普比率</dt><dd>{{ formatNumber(detail.metrics.risk.sharpe) }}</dd><TermHint class="metric-hint" term="sharpe" /></div>
            <div><dt>索提诺比率</dt><dd>{{ formatNumber(detail.metrics.risk.sortino) }}</dd><TermHint class="metric-hint" term="sortino" /></div>
            <div><dt>卡玛比率</dt><dd>{{ formatNumber(detail.metrics.risk.calmar) }}</dd><TermHint class="metric-hint" term="calmar" /></div>
            <div><dt>欧米伽比率</dt><dd>{{ formatNumber(detail.metrics.risk.omega) }}</dd><TermHint class="metric-hint" term="omega" /></div>
            <div><dt>收益痛苦比</dt><dd>{{ formatNumber(detail.metrics.risk.gain_to_pain) }}</dd><TermHint class="metric-hint" term="gainToPain" /></div>
            <div><dt>马丁比率</dt><dd>{{ formatNumber(detail.metrics.risk.martin) }}</dd><TermHint class="metric-hint" term="martin" /></div>
            <div><dt>尾部比</dt><dd>{{ formatNumber(detail.metrics.risk.tail_ratio) }}</dd><TermHint class="metric-hint" term="tailRatio" /></div>
            <div><dt>在险价值（95%）</dt><dd>{{ formatSignedPercent(detail.metrics.risk.var95) }}</dd><TermHint class="metric-hint" term="var95" /></div>
            <div><dt>条件在险价值（95%）</dt><dd>{{ formatSignedPercent(detail.metrics.risk.cvar95) }}</dd><TermHint class="metric-hint" term="cvar95" /></div>
          </dl>
          <h3>相对沪深300</h3>
          <dl class="simulation-metrics">
            <div><dt>对齐样本</dt><dd>{{ detail.metrics.relative.days }} 日</dd><TermHint class="metric-hint" term="alignedDays" /></div>
            <div><dt>贝塔系数</dt><dd>{{ formatNumber(detail.metrics.relative.beta) }}</dd><TermHint class="metric-hint" term="beta" /></div>
            <div><dt>相关系数</dt><dd>{{ formatNumber(detail.metrics.relative.correlation) }}</dd><TermHint class="metric-hint" term="correlation" /></div>
            <div><dt>跟踪误差</dt><dd>{{ formatPercent(detail.metrics.relative.tracking_error) }}</dd><TermHint class="metric-hint" term="trackingError" /></div>
            <div><dt>信息比率</dt><dd>{{ formatNumber(detail.metrics.relative.information_ratio) }}</dd><TermHint class="metric-hint" term="informationRatio" /></div>
            <div><dt>詹森阿尔法</dt><dd>{{ formatPercent(detail.metrics.relative.alpha) }}</dd><TermHint class="metric-hint" term="alpha" /></div>
            <div><dt>特雷诺比率</dt><dd>{{ formatNumber(detail.metrics.relative.treynor) }}</dd><TermHint class="metric-hint" term="treynor" /></div>
            <div><dt>上行捕获</dt><dd>{{ formatPercent(detail.metrics.relative.up_capture) }}</dd><TermHint class="metric-hint" term="upCapture" /></div>
            <div><dt>下行捕获</dt><dd>{{ formatPercent(detail.metrics.relative.down_capture) }}</dd><TermHint class="metric-hint" term="downCapture" /></div>
            <div><dt>相对回撤</dt><dd>{{ formatPercent(detail.metrics.relative.excess_max_drawdown) }}</dd><TermHint class="metric-hint" term="excessDrawdown" /></div>
          </dl>
          <h3>交易与集中度</h3>
          <dl class="simulation-metrics">
            <div><dt>已平仓</dt><dd>{{ detail.metrics.trading.closed }} 笔</dd><TermHint class="metric-hint" term="closedTrades" /></div>
            <div><dt>胜率</dt><dd>{{ formatPercent(detail.metrics.trading.win_rate) }}</dd><TermHint class="metric-hint" term="winRate" /></div>
            <div><dt>盈亏比</dt><dd>{{ formatNumber(detail.metrics.trading.payoff_ratio) }}</dd><TermHint class="metric-hint" term="payoffRatio" /></div>
            <div><dt>盈亏因子</dt><dd>{{ formatNumber(detail.metrics.trading.profit_factor) }}</dd><TermHint class="metric-hint" term="profitFactor" /></div>
            <div><dt>平均持仓</dt><dd>{{ formatNumber(detail.metrics.trading.avg_holding_days, 1) }} 天</dd><TermHint class="metric-hint" term="avgHoldingDays" /></div>
            <div><dt>平均每笔收益</dt><dd>{{ formatPercent(detail.metrics.trading.avg_trade_return) }}</dd><TermHint class="metric-hint" term="avgTradeReturn" /></div>
            <div><dt>单笔最佳收益</dt><dd>{{ formatPercent(detail.metrics.trading.best_trade_return) }}</dd><TermHint class="metric-hint" term="bestTradeReturn" /></div>
            <div><dt>单笔最差收益</dt><dd>{{ formatPercent(detail.metrics.trading.worst_trade_return) }}</dd><TermHint class="metric-hint" term="worstTradeReturn" /></div>
            <div><dt>最大连盈</dt><dd>{{ detail.metrics.trading.max_win_streak }} 笔</dd><TermHint class="metric-hint" term="maxWinStreak" /></div>
            <div><dt>最大连亏</dt><dd>{{ detail.metrics.trading.max_loss_streak }} 笔</dd><TermHint class="metric-hint" term="maxLossStreak" /></div>
            <div><dt>平均盈利</dt><dd>{{ formatNumber(detail.metrics.trading.avg_win) }}</dd><TermHint class="metric-hint" term="avgWin" /></div>
            <div><dt>平均亏损</dt><dd>{{ formatNumber(detail.metrics.trading.avg_loss) }}</dd><TermHint class="metric-hint" term="avgLoss" /></div>
            <div><dt>单笔最佳金额</dt><dd>{{ formatNumber(detail.metrics.trading.best_trade) }}</dd><TermHint class="metric-hint" term="bestTrade" /></div>
            <div><dt>单笔最差金额</dt><dd>{{ formatNumber(detail.metrics.trading.worst_trade) }}</dd><TermHint class="metric-hint" term="worstTrade" /></div>
            <div><dt>每笔期望</dt><dd>{{ formatNumber(detail.metrics.trading.expectancy) }}</dd><TermHint class="metric-hint" term="expectancy" /></div>
            <div><dt>已实现盈亏</dt><dd>{{ formatNumber(detail.metrics.trading.realized_pnl) }}</dd><TermHint class="metric-hint" term="realizedPnl" /></div>
            <div><dt>浮动盈亏</dt><dd>{{ formatNumber(detail.metrics.trading.unrealized_pnl) }}</dd><TermHint class="metric-hint" term="unrealizedPnl" /></div>
            <div><dt>平均买入名次</dt><dd>{{ formatNumber(detail.metrics.trading.avg_rank, 1) }}</dd><TermHint class="metric-hint" term="avgEntryRank" /></div>
            <div><dt>换手倍数</dt><dd>{{ formatNumber(detail.turnover) }} 倍</dd><TermHint class="metric-hint" term="turnover" /></div>
            <div><dt>最大单只权重</dt><dd>{{ formatPercent(detail.metrics.concentration.max_weight) }}</dd><TermHint class="metric-hint" term="maxWeight" /></div>
            <div><dt>前三大权重</dt><dd>{{ formatPercent(detail.metrics.concentration.top3_weight) }}</dd><TermHint class="metric-hint" term="top3Weight" /></div>
            <div><dt>赫芬达尔指数</dt><dd>{{ formatNumber(detail.metrics.concentration.hhi, 3) }}</dd><TermHint class="metric-hint" term="hhi" /></div>
            <div><dt>现金占比</dt><dd>{{ formatPercent(detail.metrics.concentration.cash_ratio) }}</dd><TermHint class="metric-hint" term="cashRatio" /></div>
          </dl>
          <p class="simulation-copy">年化收益按当前样本机械折算（当前 {{ detail.metrics.risk.sample_days }} 个净值日），样本很短时数值会很大；波动、夏普、索提诺、卡玛、欧米伽、收益痛苦比、马丁、偏度、峰度、尾部比、在险价值、贝塔、相关系数、跟踪误差、信息比率、詹森阿尔法、特雷诺、捕获率要求至少 20 个净值日样本，不足时显示 —（沪深300 对齐 {{ detail.metrics.relative.days }} 日）。</p>
        </template>
        <h3>当前持仓</h3>
        <div class="table-wrap">
          <table>
            <thead><tr><th>标的</th><th>建仓日</th><th title="从建仓日到最新净值日的自然日">持仓天数</th><th>股数</th><th>成本价</th><th>收盘价</th><th>持仓金额</th><th>持仓占比</th><th title="最新已完成日线收盘价相对上一根日线收盘价的变化">最新涨跌</th><th>持仓价格收益</th></tr></thead>
            <tbody><tr v-for="pos in detail.positions" :key="pos.market + pos.code">
              <td><a class="simulation-symbol" :href="strategyDetailHref(pos.market, pos.code)" data-testid="simulation-position-link">{{ pos.market }}{{ pos.code }} {{ pos.name }}</a></td><td>{{ pos.entry_date }}</td><td :data-testid="`simulation-position-days-${pos.code}`">{{ positionHoldingDaysText(pos) }}</td><td>{{ formatNumber(pos.size) }}</td>
              <td>{{ formatNumber(pos.entry_price) }}</td><td>{{ formatNumber(pos.mark) }}</td>
              <td>{{ formatNumber(positionValue(pos)) }}</td><td>{{ formatPercent(positionWeight(pos)) }}</td>
              <td :title="pos.latest_change_date ?? undefined" :class="{ 'simulation-positive': (pos.latest_change_pct ?? 0) > 0, 'simulation-negative': (pos.latest_change_pct ?? 0) < 0 }">{{ formatSignedPercent(pos.latest_change_pct ?? null) }}<small v-if="pos.latest_change_date" class="simulation-excess">{{ pos.latest_change_date }}</small></td>
              <td>{{ formatSignedPercent(pos.entry_price > 0 ? pos.mark / pos.entry_price - 1 : null) }}</td>
            </tr></tbody>
          </table>
        </div>
        <div class="simulation-analysis-grid">
          <section class="simulation-analysis-card" aria-labelledby="simulation-pnl-title">
            <h3 id="simulation-pnl-title">盈亏分析</h3>
            <p class="simulation-copy">按标的汇总成立以来已实现盈亏（元）。持仓按累计自然日统计，未平仓部分计至最新净值日。</p>
            <div v-if="pnlBySymbol.length" class="table-wrap">
              <table data-testid="simulation-pnl-by-symbol">
                <thead>
                  <tr>
                    <th scope="col">标的</th>
                    <th scope="col" :aria-sort="pnlSortDirection('holdingDays')">
                      <button class="simulation-sort" type="button" @click="sortPnl('holdingDays')">持仓天数{{ pnlSortArrow('holdingDays') }}</button>
                    </th>
                    <th scope="col" :aria-sort="pnlSortDirection('tradeCount')">
                      <button class="simulation-sort" type="button" title="按买入与卖出笔数之和排序" @click="sortPnl('tradeCount')">累计买 / 卖{{ pnlSortArrow('tradeCount') }}</button>
                    </th>
                    <th scope="col">盈利合计</th><th scope="col">亏损合计</th>
                    <th scope="col" :aria-sort="pnlSortDirection('net')">
                      <button class="simulation-sort" type="button" @click="sortPnl('net')">净盈亏{{ pnlSortArrow('net') }}</button>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in pnlRows" :key="row.symbol">
                    <td><a class="simulation-symbol" :href="strategyDetailHref(row.symbol.slice(0, 2), row.symbol.slice(2))">{{ row.symbol }} {{ row.name }}</a></td>
                    <td>{{ row.holdingDays ?? '—' }}</td><td>{{ row.buys }} / {{ row.sells }}</td><td>{{ formatNumber(row.profit) }}</td><td>{{ formatNumber(row.loss) }}</td>
                    <td :class="{ 'simulation-positive': row.net > 0, 'simulation-negative': row.net < 0 }">{{ formatNumber(row.net) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="simulation-empty">暂无历史成交。</p>
            <nav v-if="pnlPages > 1" class="simulation-daily-pagination" aria-label="盈亏分析分页">
              <button class="button-secondary" type="button" :disabled="visiblePnlPage === 0" @click="pnlPage = visiblePnlPage - 1">上一页</button>
              <span>{{ visiblePnlPage + 1 }} / {{ pnlPages }} · {{ sortedPnl.length }} 只</span>
              <button class="button-secondary" type="button" :disabled="visiblePnlPage + 1 >= pnlPages" @click="pnlPage = visiblePnlPage + 1">下一页</button>
            </nav>
          </section>
          <section class="simulation-analysis-card" aria-labelledby="simulation-cap-title">
            <h3 id="simulation-cap-title">持仓市值分布</h3>
            <template v-if="detail.market_cap_style">
              <p class="simulation-copy">流通市值 · {{ detail.market_cap_style.as_of ?? '—' }} · 中位 {{ formatNumber(detail.market_cap_style.median_mv, 1) }} 亿</p>
              <div class="table-wrap">
                <table data-testid="simulation-market-cap-style">
                  <thead><tr><th scope="col">标的</th><th scope="col">流通市值（亿）</th></tr></thead>
                  <tbody>
                    <tr v-for="pos in detail.market_cap_style.positions" :key="pos.symbol">
                      <td>{{ pos.symbol }} {{ pos.name }}</td><td>{{ formatNumber(pos.float_mv, 1) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </template>
            <p v-else class="simulation-empty">暂无持仓市值数据。</p>
          </section>
        </div>
        <h3>下个交易日操作</h3>
        <template v-if="detail.next_actions">
          <p class="simulation-copy">基于 {{ detail.next_actions.signal_date }} 收盘信号，下一交易日开盘执行；按开盘价成交、不计费用。</p>
          <p v-if="detail.next_actions.warning" class="notice">{{ detail.next_actions.warning }}</p>
          <div v-if="detail.next_actions.actions.length" class="table-wrap">
            <table>
              <thead><tr><th>操作</th><th>标的</th><th>说明</th></tr></thead>
              <tbody>
                <tr v-for="(action, index) in detail.next_actions.actions" :key="`${action.direction}-${action.symbol}-${index}`">
                  <td :class="action.direction === 'SELL' ? 'simulation-negative' : 'simulation-positive'">{{ action.direction === 'SELL' ? '卖出' : '买入' }}</td>
                  <td>
                    <a class="simulation-symbol" :href="strategyDetailHref(action.symbol.slice(0, 2), action.symbol.slice(2))" data-testid="simulation-action-link">{{ action.symbol }} {{ action.name }}</a>
                  </td>
                  <td>{{ action.reason }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="simulation-empty">没有待执行的操作。</p>
        </template>
        <p v-else class="simulation-empty">还没有待执行的收盘信号；刷新最新交易日信号后再看。</p>
        <h3 class="simulation-trades-title">成交记录</h3>
        <div class="table-wrap">
          <table>
            <thead><tr><th>成交日</th><th>信号日</th><th>标的</th><th>方向</th><th>价格</th><th>数量</th><th>盈亏</th><th>原因 / 买入榜名次</th></tr></thead>
            <tbody><tr v-for="trade in detail.trades" :key="trade.date + trade.symbol + trade.direction">
              <td>{{ trade.date }}</td><td>{{ trade.signal_date }}</td><td>{{ trade.symbol }} {{ trade.name }}</td>
              <td>{{ trade.direction === 'BUY' ? '买入' : '卖出' }}</td>
              <td>{{ formatNumber(trade.price) }}</td><td>{{ formatNumber(trade.size) }}</td>
              <td>{{ formatNumber(trade.pnl) }}</td><td>{{ trade.reason }}{{ trade.rank ? ` · 第 ${trade.rank} 名` : '' }}</td>
            </tr></tbody>
          </table>
        </div>
        <nav class="simulation-legend" aria-label="成交翻页">
          <button class="button-secondary" type="button" :disabled="offset === 0" @click="select(detail.id, offset - pageSize)">上一页</button>
          <span>共 {{ detail.trades_total }} 笔</span>
          <button class="button-secondary" type="button" :disabled="offset + pageSize >= (detail.trades_total ?? 0)" @click="select(detail.id, offset + pageSize)">下一页</button>
        </nav>
      </section>
      <ResultDisclaimer />
    </main>
    <SimulationCompareDialog v-if="compareOpen" :ids="selectedIds" @close="compareOpen = false" />
  </div>
</template>

<style scoped>
.simulation-shell { display: grid; grid-template-columns: minmax(0, 1fr); align-content: start; gap: 18px; padding-top: 28px; }
.simulation-back { justify-self: start; color: var(--muted); font-size: 13px; text-decoration: none; }
.simulation-back:hover { color: var(--accent); }
.simulation-header, .simulation-section-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
.simulation-header h1 { margin: 6px 0 8px; color: var(--text); font-size: clamp(26px, 3vw, 34px); letter-spacing: -.035em; }
.simulation-copy, .simulation-section-heading small { margin: 0; color: var(--muted); font-size: 13px; line-height: 1.6; }
.panel-card { min-width: 0; padding: clamp(14px, 2vw, 22px); border: 1px solid var(--border); border-radius: 10px; background: var(--surface); }
.simulation-section-heading { margin-bottom: 14px; }
.simulation-compare-bar { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.panel-card h2 { margin: 0; font-size: 17px; color: var(--text); }
.panel-card h3 { font-size: 13px; color: var(--muted); }
.simulation-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 180px), 1fr)); gap: 14px; }
.simulation-form label { display: grid; gap: 6px; min-width: 0; color: var(--muted); font-size: 12px; }
.simulation-form input, .simulation-form select { min-width: 0; }
.simulation-month-field { grid-column: 1 / -1; display: grid; gap: 6px; color: var(--muted); font-size: 12px; }
.simulation-month-grid { display: flex; flex-wrap: wrap; gap: 8px 12px; }
.simulation-month-grid label { display: inline-flex; align-items: center; gap: 4px; color: var(--text); font-size: 12px; }
.simulation-form-footer { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: 12px; padding-top: 14px; border-top: 1px solid var(--border); }
.simulation-form-footer .simulation-copy { margin-right: auto; }
.simulation-empty { margin: 0; padding: 20px 14px; border: 1px dashed var(--border-strong); border-radius: 6px; color: var(--muted); font-size: 13px; }
.simulation-legend { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin: 10px 0; font-size: 12px; }
.simulation-chart { display: block; width: 100%; max-height: 420px; margin: 0 0 12px; color: var(--muted); }
.simulation-chart text { fill: currentColor; font-size: 11px; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; text-align: left; font-variant-numeric: tabular-nums; }
th { color: var(--muted); }
.simulation-sort { border: 0; padding: 0; background: none; color: inherit; font: inherit; cursor: pointer; }
.simulation-sort:hover { color: var(--text); }
td small { display: block; margin-top: 5px; color: var(--warning); white-space: normal; }
.simulation-name { color: var(--accent); font-size: inherit; }
.simulation-name[aria-pressed="true"] { background: var(--accent-soft); }
.simulation-rename { margin-left: 4px; color: var(--muted); font-size: 11px; }
.simulation-excess { display: block; margin-top: 4px; color: var(--muted); font-size: 11px; white-space: normal; }
.simulation-positive { color: var(--theme-success-text, #34d399); }
.simulation-negative { color: #f87171; }
.simulation-delete { margin-left: 6px; border-color: var(--danger); background: transparent; color: var(--danger); }
.simulation-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 125px), 1fr)); gap: 10px; margin: 14px 0 18px; }
.simulation-metrics > div { position: relative; padding: 12px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-raised); }
.simulation-metrics dt { padding-right: 16px; color: var(--muted); font-size: 12px; }
.simulation-metrics dd { margin: 6px 0 0; font-weight: 700; font-variant-numeric: tabular-nums; }
.metric-hint { position: absolute; top: 8px; right: 8px; margin-left: 0; }
.simulation-metrics :deep(.term-hint-pop) { right: -2px; left: auto; transform: none; }
.simulation-curve-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; margin: 18px 0 10px; }
.simulation-curve-heading h3 { margin: 0; }
.simulation-trades-title { margin-top: 18px; }
.simulation-empty + .table-wrap { margin-top: 14px; }
.simulation-period-grid { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 20px; }
.simulation-daily { display: flex; flex-direction: column; min-width: 0; }
.simulation-daily table { min-width: 0; }
.simulation-daily-pagination { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: auto; padding-top: 4px; font-size: 12px; color: var(--muted); }
.simulation-daily-pagination button { min-height: 26px; padding: 3px 8px; }
.simulation-analysis-grid { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 12px; margin: 16px 0; }
.simulation-analysis-card { min-width: 0; padding: 12px; border: 1px solid var(--border); border-radius: 8px; }
.simulation-analysis-card .table-wrap { max-height: 320px; overflow: auto; }
@media (max-width: 860px) {
  .simulation-analysis-grid { grid-template-columns: minmax(0, 1fr); }
  .simulation-period-grid { grid-template-columns: minmax(0, 1fr); gap: 8px; }
}
@media (max-width: 640px) {
  .simulation-shell { width: calc(100% - 24px); padding-top: 18px; }
}
.simulation-hover-plot { position: relative; }
.curve-hover-guide { stroke: currentColor; stroke-dasharray: 4 3; opacity: .55; pointer-events: none; }
.curve-hover-card { position: absolute; z-index: 2; top: 8px; right: 8px; width: min(240px, 48%); padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); font-size: 12px; pointer-events: none; }
.curve-hover-card.curve-hover-left { right: auto; left: 8px; }
.curve-hover-card div { display: flex; justify-content: space-between; gap: 8px; }
.curve-hover-card span { overflow-wrap: anywhere; }
.curve-hover-card b { white-space: nowrap; }
</style>
