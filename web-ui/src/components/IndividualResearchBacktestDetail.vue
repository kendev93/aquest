<script setup lang="ts">
import { curveHoverIndex } from '../utils/chart'
import { computed, ref, watch } from 'vue'
import type { IndividualResearchFullBacktest } from '../types'
import type { ResearchPhase, ResearchWindows } from '../types/strategyPool'
import { formatNumber, formatPercent, formatSignedPercent } from '../utils/format'

type ExtraBenchmark = { label?: string; dates?: unknown[]; totals?: unknown[] }
const props = defineProps<{ backtest: IndividualResearchFullBacktest | null; launchDate?: string; baselineDate?: string; researchWindows?: ResearchWindows & { observed_windows?: ResearchWindows }; returnCurve?: boolean; hoverReturns?: boolean; hideMetrics?: boolean; hideTrades?: boolean; benchmarkLabel?: string; extraBenchmarks?: ExtraBenchmark[] | null }>()
const tradePage = ref(1)
const tradePageSize = 50
const tradePages = computed(() => Math.max(1, Math.ceil((props.backtest?.trades.length ?? 0) / tradePageSize)))
const visibleTrades = computed(() => props.backtest?.trades.slice(
  (tradePage.value - 1) * tradePageSize, tradePage.value * tradePageSize,
) ?? [])
watch(() => props.backtest, () => { tradePage.value = 1 })

const EXTRA_BENCHMARK_COLORS = ['#38bdf8', '#c084fc', '#34d399', '#f472b6']

// 方向与曲线图例同词同色：图例写「买入/卖出」，表格里露 BUY/SELL 会让用户以为
// 是两套东西。signal_date 单独成列，因为信号在收盘后判定、下一交易日才成交，
// 成交日常比信号日晚一天，只看日期列会误判策略的响应速度。
const TRADE_DIRECTIONS: Record<string, string> = { BUY: '买入', SELL: '卖出' }

function tradeDirection(value: unknown): string {
  return typeof value === 'string' ? TRADE_DIRECTIONS[value] ?? value : '—'
}

function tradeDirectionClass(value: unknown): string {
  return value === 'BUY' ? 'trade-buy' : value === 'SELL' ? 'trade-sell' : ''
}

function tradeValue(trade: Record<string, unknown>, key: string): string {
  const value = trade[key]
  if (typeof value === 'number') return formatNumber(value, key === 'size' ? 0 : 2)
  return typeof value === 'string' && value ? value : '—'
}

function markerText(date: string, directions: string[], trades: Record<string, unknown>[]): string {
  if (!trades.length) return `${date} · ${directions.map(tradeDirection).join(' / ')}`
  return trades.map((trade) => [
    `日期：${tradeValue(trade, 'date')}`,
    ...(typeof trade.symbol === 'string' && trade.symbol ? [`标的：${trade.symbol}`] : []),
    `方向：${tradeDirection(trade.direction)}`,
    `价格：${tradeValue(trade, 'price')}`,
    `数量：${tradeValue(trade, 'size')}`,
    `盈亏：${tradeValue(trade, 'pnl')}`,
    `原因：${tradeValue(trade, 'reason')}`,
    `信号日：${tradeValue(trade, 'signal_date')}`,
  ].join('\n')).join('\n\n')
}

// 固定轴标签留白，图例和上线日期放在绘图区外。
const plot = { left: 86, right: 774, top: 16, bottom: 204 }

const researchPhases: { key: ResearchPhase; label: string; color: string }[] = [
  { key: 'train', label: '训练段', color: '#60a5fa' },
  { key: 'validation', label: '验证段', color: '#f59e0b' },
  { key: 'holdout', label: '留出段', color: '#c084fc' },
]

const chart = computed(() => {
  const points = (props.backtest?.equity_curve ?? []).flatMap((item) => {
    const record = item as Record<string, unknown>
    const value = props.returnCurve ? record.return_pct : record.total ?? record.equity
    const date = String(record.date ?? '')
    const trades = Array.isArray(record.trade_events) ? record.trade_events as Record<string, unknown>[] : []
    return typeof value === 'number' && Number.isFinite(value) ? [{ value, date, trades, directions: Array.isArray(record.trade_directions) ? record.trade_directions as string[] : [] }] : []
  })
  const sample = !props.returnCurve && points.length > 120
    ? points.filter((_, i) => i % Math.ceil(points.length / 120) === 0 || i === points.length - 1) : points
  // 基准曲线（沪深300ETF、持仓等权等）：dates 支持 20261127 整数与 ISO 字符串。
  // 先裁剪到策略显示窗口，再以窗口首日归一化，保证各区间下与策略同起点可比。
  const parseCurveDate = (value: unknown): number => {
    if (typeof value === 'number') {
      const text = String(value)
      return text.length === 8 ? Date.parse(`${text.slice(0, 4)}-${text.slice(4, 6)}-${text.slice(6, 8)}`) : value
    }
    return typeof value === 'string' ? Date.parse(value) : Number.NaN
  }
  const creation = props.launchDate ? new Date(props.launchDate).toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' }) : ''
  const times = sample.map(p => Date.parse(p.date))
  const launch = Date.parse(creation)
  const validTimes = times.filter(Number.isFinite)
  const minimumTime = Math.min(...validTimes, ...(Number.isFinite(launch) ? [launch] : []))
  const maximumTime = Math.max(...validTimes, ...(Number.isFinite(launch) ? [launch] : []))
  const normalizeSeries = (raw: { dates?: unknown[]; totals?: unknown[] } | null | undefined) => {
    const dates = Array.isArray(raw?.dates) ? raw.dates : []
    const totals = Array.isArray(raw?.totals) ? raw.totals : []
    const parsed = dates
      .map((item, i) => ({ time: parseCurveDate(item), value: Number(totals[i]) }))
      .filter(p => Number.isFinite(p.time) && p.time >= minimumTime && p.time <= maximumTime
        && Number.isFinite(p.value) && p.value > 0)
    if (parsed.length < 2 || parsed[0]!.value <= 0) return []
    const base = parsed[0]!.value
    const series = parsed.map(p => ({ time: p.time, value: props.returnCurve ? p.value / base - 1 : p.value }))
    return !props.hoverReturns && series.length > 240
      ? series.filter((_, i) => i % Math.ceil(series.length / 240) === 0 || i === series.length - 1)
      : series
  }
  const benchmarkSeries = normalizeSeries(props.backtest?.benchmark ?? null)
  const extraSeries = (props.extraBenchmarks ?? [])
    .map((item, index) => ({
      key: `extra-${index}`,
      label: item?.label ?? `对比基准 ${index + 2}`,
      color: EXTRA_BENCHMARK_COLORS[index % EXTRA_BENCHMARK_COLORS.length]!,
      series: normalizeSeries(item ?? null),
    }))
    .filter(item => item.series.length > 1)
  // 横轴按「有行情的交易日」逐点等距排布：只铺各条曲线里真实出现过的日期，
  // 周末与节假日不占宽度、也不出现在刻度上；按自然日铺会把跨长假的收益段拉直。
  const axisTimes = Array.from(
    new Set([
      ...validTimes,
      ...benchmarkSeries.map(p => p.time),
      ...extraSeries.flatMap(item => item.series.map(p => p.time)),
    ]),
  ).sort((left, right) => left - right)
  const axisIndex = new Map(axisTimes.map((time, index) => [time, index]))
  const positionOnAxis = (time: number): number => {
    const exact = axisIndex.get(time)
    if (exact !== undefined) return exact
    if (!axisTimes.length) return 0
    if (time <= axisTimes[0]!) return 0
    if (time >= axisTimes[axisTimes.length - 1]!) return axisTimes.length - 1
    let low = 0
    let high = axisTimes.length - 1
    while (low + 1 < high) {
      const middle = (low + high) >> 1
      if (axisTimes[middle]! <= time) low = middle
      else high = middle
    }
    // 上线日这类不在行情点上的日期：按自然日比例落在相邻两个交易日之间。
    const gap = axisTimes[high]! - axisTimes[low]!
    return low + (gap > 0 ? (time - axisTimes[low]!) / gap : 0)
  }
  const x = (time: number) =>
    plot.left
    + (axisTimes.length > 1 ? positionOnAxis(time) / (axisTimes.length - 1) : 0)
    * (plot.right - plot.left)
  const windows = props.researchWindows
  const bands = researchPhases.flatMap(phase => {
    const bounds = windows?.observed_windows?.[phase.key] ?? windows?.[phase.key]
    const start = bounds?.start_date ?? bounds?.start
    const end = bounds?.end_date ?? bounds?.end
    if (!start || !end) return []
    const first = Date.parse(start)
    const last = Date.parse(end)
    const visibleFirst = Math.max(first, Math.min(...validTimes))
    const visibleLast = Math.min(last, Math.max(...validTimes))
    if (!Number.isFinite(visibleFirst) || !Number.isFinite(visibleLast) || visibleFirst > visibleLast) return []
    const left = Math.min(x(visibleFirst), plot.right - 1)
    return [{ ...phase, start, end, left, width: Math.max(1, x(visibleLast) - left) }]
  })
  const values = sample.map(point => point.value)
  const extraValues = extraSeries.flatMap(item => item.series.map(p => p.value))
  const minimum = Math.min(...values, ...benchmarkSeries.map(p => p.value), ...extraValues)
  const maximum = Math.max(...values, ...benchmarkSeries.map(p => p.value), ...extraValues)
  const padding = minimum === maximum ? (props.returnCurve ? 0.01 : 1) : (maximum - minimum) * 0.05
  const bottomValue = minimum - padding
  const span = maximum + padding - bottomValue
  const y = (value: number) => plot.bottom - (value - bottomValue) / span * (plot.bottom - plot.top)
  const toPoints = (series: { time: number; value: number }[]) =>
    series.map(p => `${x(p.time).toFixed(1)},${y(p.value).toFixed(1)}`).join(' ')
  const yTicks = Array.from({ length: 5 }, (_, i) => {
    const value = bottomValue + span * i / 4
    return { y: y(value), label: props.returnCurve ? formatPercent(value) : formatNumber(value) }
  })
  const xTicks = axisTimes.length
    ? Array.from({ length: axisTimes.length === 1 ? 1 : 5 }, (_, i) => {
      const index = axisTimes.length === 1 ? 0 : Math.round((axisTimes.length - 1) * i / 4)
      const time = axisTimes[index]!
      return { x: x(time), label: new Date(time).toISOString().slice(0, 10) }
    }).filter((tick, index, all) => index === 0 || tick.label !== all[index - 1]!.label)
    : []
  return {
    axisTimes, x,
    hoverLines: props.hoverReturns ? [
      { label: '策略', values: new Map(sample.map(p => [Date.parse(p.date), p.value])) },
      ...(benchmarkSeries.length > 1 ? [{
        label: props.benchmarkLabel ?? '基准·买入持有',
        values: new Map(benchmarkSeries.map(p => [p.time, p.value])),
      }] : []),
      ...extraSeries.map(item => ({ label: item.label, values: new Map(item.series.map(p => [p.time, p.value])) })),
    ] : [],
    creation, launchX: Number.isFinite(launch) ? x(launch) : null,
    benchmark: benchmarkSeries.length > 1 ? { points: toPoints(benchmarkSeries) } : null,
    extras: extraSeries.map(item => ({ key: item.key, label: item.label, color: item.color, points: toPoints(item.series) })),
    xTicks, yTicks, bands,
    markers: sample.filter(p => p.directions.length && props.returnCurve).map(p => ({date:p.date, directions:p.directions.join('/'), text: markerText(p.date, p.directions, p.trades),x:x(Date.parse(p.date)),y:y(p.value)})),
    points:sample.map((point, i) => {
      const horizontal = Number.isFinite(times[i]) ? x(times[i]!) : plot.left + i / Math.max(1, sample.length - 1) * (plot.right - plot.left)
      return `${horizontal.toFixed(1)},${y(point.value).toFixed(1)}`
    }).join(' ') }
})
const hoverIndex = ref<number | null>(null)
const curveHover = computed(() => {
  const data = chart.value
  const time = hoverIndex.value === null ? undefined : data?.axisTimes[hoverIndex.value]
  if (!data || time === undefined) return null
  return {
    date: new Date(time).toISOString().slice(0, 10),
    x: data.x(time),
    rows: data.hoverLines.map(line => ({ label: line.label, value: line.values.get(time) })),
  }
})

function trackCurve(event: PointerEvent): void {
  if (!props.hoverReturns) return
  hoverIndex.value = curveHoverIndex(event, plot.left, plot.right, plot.top, plot.bottom, chart.value?.axisTimes.length ?? 0)
}

function chartPoints() { return chart.value.points }

const curvePlot = ref<HTMLElement | null>(null)
const tradeTooltip = ref<{ text: string; x: number; y: number } | null>(null)

// 用实际像素定位，曲线缩放后提示仍跟着买卖点。
function showTradeTooltip(event: Event, text: string): void {
  const target = event.currentTarget
  const plotBounds = curvePlot.value?.getBoundingClientRect()
  if (!(target instanceof SVGElement) || !plotBounds) return
  const marker = target.getBoundingClientRect()
  tradeTooltip.value = {
    text,
    x: marker.left + marker.width / 2 - plotBounds.left,
    y: marker.bottom - plotBounds.top + 6,
  }
}

watch(chart, () => {
  tradeTooltip.value = null
  hoverIndex.value = null
})

function closedTrades(): number {
  return props.backtest?.closed_trades
    ?? (props.backtest?.trades ?? []).filter(
      (trade) => trade.direction === 'SELL' && trade.rejected !== true,
    ).length
}
</script>

<template>
  <div v-if="props.backtest" class="individual-full-detail" :class="{ 'return-curve-detail': props.returnCurve }">
    <p>{{ props.backtest.start_date }} → {{ props.backtest.end_date }} · {{ props.backtest.bars }} 个交易日 · {{ closedTrades() }} 笔交易</p>
    <p v-if="props.backtest.error" class="field-error">{{ props.backtest.error }}</p>
    <template v-else>
      <div v-if="!props.hideMetrics" class="individual-full-metrics">
        <span>策略收益 {{ formatPercent(props.backtest.performance.total_return) }}</span>
        <span>持有基准 {{ props.backtest.benchmark ? formatSignedPercent(props.backtest.benchmark_return) : '不可用' }}</span>
        <span>超额收益 {{ formatSignedPercent(props.backtest.excess_return) }}</span>
        <span>年化 {{ formatPercent(props.backtest.performance.annual_return) }}</span>
        <span>夏普 {{ formatNumber(props.backtest.performance.sharpe, 3) }}</span>
        <span>回撤 {{ formatPercent(props.backtest.performance.max_drawdown) }}</span>
        <span>胜率 {{ formatPercent(props.backtest.performance.win_rate) }}</span>
        <span>盈亏比 {{ formatNumber(props.backtest.performance.payoff_ratio, 2) }}</span>
      </div>
      <small v-if="!props.hideMetrics" class="individual-benchmark-note">基准按区间首日收盘买入并持有至末日收盘，不计交易费用；超额收益是策略收益减基准涨幅。</small>
      <div v-if="chartPoints()" class="curve-header">
        <div class="curve-legend" aria-label="曲线图例">
          <span><i class="strategy-key" />策略</span>
          <span v-if="chart.benchmark"><i class="benchmark-key" />{{ props.benchmarkLabel ?? '基准·买入持有' }}</span>
          <span v-for="extra in chart.extras" :key="extra.key"><i class="extra-key" :style="{ borderTopColor: extra.color }" />{{ extra.label }}</span>
          <template v-if="props.returnCurve">
            <span><i class="buy-key" />买入</span>
            <span><i class="sell-key" />卖出</span>
          </template>
        </div>
        <small v-if="chart.launchX !== null">上线 {{ chart.creation }}</small>
      </div>
      <div v-if="chart.bands.length" class="curve-legend research-phase-legend" aria-label="研究区间">
        <span v-for="band in chart.bands" :key="band.key">
          <i :style="{ background: band.color }" />{{ band.label }} {{ band.start }} 至 {{ band.end }}
        </span>
      </div>
      <div v-if="chartPoints()" ref="curvePlot" class="curve-plot">
        <svg viewBox="0 0 800 240" @pointermove="trackCurve" @pointerleave="hoverIndex = null" role="img" :aria-label="props.returnCurve ? '策略收益曲线，叠加买入持有基准，标记买卖点与上线日期' : '完整区间权益曲线'">
          <rect v-if="chart.launchX !== null" :x="chart.launchX" :y="plot.top" :width="plot.right - chart.launchX" :height="plot.bottom - plot.top" fill="var(--accent)" opacity="0.08" />
          <rect v-for="band in chart.bands" :key="band.key" :x="band.left" :y="plot.top"
            :width="band.width" :height="plot.bottom - plot.top" :fill="band.color" opacity="0.16"
            :data-research-phase="band.key">
            <title>{{ band.label }} {{ band.start }} 至 {{ band.end }}</title>
          </rect>
          <g v-for="tick in chart.yTicks" :key="tick.y">
            <line :x1="plot.left" :x2="plot.right" :y1="tick.y" :y2="tick.y" class="curve-grid" />
            <text :x="plot.left - 8" :y="tick.y" dominant-baseline="middle" text-anchor="end" class="curve-tick">{{ tick.label }}</text>
          </g>
          <path :d="`M ${plot.left} ${plot.top} V ${plot.bottom} H ${plot.right}`" class="curve-axis" />
          <g v-for="tick in chart.xTicks" :key="tick.x">
            <line :x1="tick.x" :x2="tick.x" :y1="plot.bottom" :y2="plot.bottom + 5" class="curve-axis" />
            <text :x="tick.x" :y="plot.bottom + 21" :text-anchor="tick.x === plot.right ? 'end' : tick.x === plot.left ? 'start' : 'middle'" class="curve-tick">{{ tick.label }}</text>
          </g>
          <line v-if="chart.launchX !== null" :x1="chart.launchX" :x2="chart.launchX" :y1="plot.top" :y2="plot.bottom" stroke="var(--accent)" stroke-dasharray="5 4" />
          <polyline v-if="chart.benchmark" :points="chart.benchmark.points" fill="none" stroke="#f59e0b" stroke-width="1.6" stroke-dasharray="4 3" />
          <polyline v-for="extra in chart.extras" :key="extra.key" :points="extra.points" fill="none" :stroke="extra.color" stroke-width="1.6" stroke-dasharray="4 3" />
          <polyline :points="chartPoints()" fill="none" stroke="var(--accent)" stroke-width="3" />
          <line v-if="curveHover && !tradeTooltip" :x1="curveHover.x" :x2="curveHover.x" :y1="plot.top" :y2="plot.bottom" class="curve-hover-guide" />
          <g v-for="marker in chart.markers" :key="marker.date"
            tabindex="0" :aria-label="marker.text"
            @pointerenter="showTradeTooltip($event, marker.text)"
            @pointerleave="tradeTooltip = null"
            @focus="showTradeTooltip($event, marker.text)"
            @blur="tradeTooltip = null"
            @keydown.esc="tradeTooltip = null">
            <circle :cx="marker.x" :cy="marker.y" r="9" fill="transparent" />
            <circle :cx="marker.x" :cy="marker.y" r="4" :fill="marker.directions.includes('SELL') ? '#f87171' : '#34d399'" stroke="var(--surface)" stroke-width="1.5" />
          </g>
        </svg>
        <div v-if="curveHover && !tradeTooltip" class="curve-hover-card" :class="{ 'curve-hover-left': curveHover.x > 400 }" role="tooltip">
            <strong>{{ curveHover.date }} · 累计收益</strong>
            <div v-for="(row, index) in curveHover.rows" :key="index">
              <span>{{ row.label }}</span><b>{{ row.value === undefined ? '—' : formatPercent(row.value) }}</b>
            </div>
          </div>
        <div v-if="tradeTooltip" class="curve-trade-tooltip" role="tooltip"
          :style="{ left: `clamp(0px, ${tradeTooltip.x}px, 100% - min(260px, 100%))`, top: `${tradeTooltip.y}px` }">{{ tradeTooltip.text }}</div>
      </div>
      <slot name="after-chart" />
      <template v-if="!props.hideTrades">
        <template v-if="props.backtest.trades.length">
          <slot name="trades-toolbar" />
          <div class="table-wrap individual-trades">
            <table>
              <thead><tr><th>日期</th><th>方向</th><th>价格</th><th>数量</th><th>盈亏</th><th>原因</th><th>信号日</th></tr></thead>
              <tbody>
                <tr v-for="(trade, index) in visibleTrades" :key="`${String(trade.date ?? '')}-${index}`">
                  <td>{{ tradeValue(trade, 'date') }}</td>
                  <td :class="tradeDirectionClass(trade.direction)">{{ tradeDirection(trade.direction) }}</td>
                  <td>{{ tradeValue(trade, 'price') }}</td><td>{{ tradeValue(trade, 'size') }}</td>
                  <td>{{ tradeValue(trade, 'pnl') }}</td><td>{{ tradeValue(trade, 'reason') }}</td>
                  <td>{{ tradeValue(trade, 'signal_date') }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <nav v-if="tradePages > 1" class="pagination" aria-label="成交明细分页">
            <button type="button" :disabled="tradePage <= 1" @click="tradePage -= 1">上一页</button>
            <span>{{ tradePage }} / {{ tradePages }}</span>
            <button type="button" :disabled="tradePage >= tradePages" @click="tradePage += 1">下一页</button>
          </nav>
        </template>
        <p v-else class="inline-empty">该候选在全区间没有成交。</p>
      </template>
    </template>
  </div>
</template>

<style scoped>
/* 单列轨道必须可收缩：交易表 min-width 800，auto 轨道会把整块（含插槽里的详情分析）
   撑出页面，出现整页横向滚动。表格自己的 .table-wrap 里滚动。 */
.individual-full-detail { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; padding: 10px; }
.individual-full-detail > p { margin: 0; color: var(--muted); }
.research-phase-legend { margin-bottom: 6px; }
.curve-plot { position: relative; }
.curve-trade-tooltip { position: absolute; z-index: 2; width: min(260px, 100%); box-sizing: border-box; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); box-shadow: 0 4px 14px #0005; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; pointer-events: none; }
.curve-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 20px; width: min(100%, 800px); margin: 8px 0; color: var(--muted); }
.curve-legend { display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 13px; }
.curve-legend span { display: inline-flex; align-items: center; gap: 6px; }
.curve-legend i { display: inline-block; width: 9px; height: 9px; border-radius: 50%; }
.curve-legend .strategy-key { background: var(--accent); }
.curve-legend .benchmark-key { width: 16px; height: 0; border-top: 2px dashed #f59e0b; border-radius: 0; }
.curve-legend .extra-key { width: 16px; height: 0; border-top: 2px dashed; border-radius: 0; }
.curve-legend .buy-key { background: var(--theme-success-text, #34d399); }
.curve-legend .sell-key { background: #f87171; }
.curve-grid { stroke: var(--border); }
.curve-axis { fill: none; stroke: var(--muted); }
.curve-tick { fill: var(--muted); font-size: 12px; }
.individual-full-detail svg { width: min(100%, 800px); height: auto; min-height: 180px; border: 1px solid var(--border); background: var(--surface); }
.return-curve-detail .curve-header,
.return-curve-detail svg { box-sizing: border-box; width: 100%; }
.individual-full-metrics { display: flex; flex-wrap: wrap; gap: 8px 16px; color: var(--muted); }
.individual-benchmark-note { color: var(--subtle); }
.individual-trades { max-height: 340px; }
.individual-trades table { min-width: 800px; }
.individual-trades .trade-buy { color: var(--theme-success-text, #34d399); }
.individual-trades .trade-sell { color: #f87171; }
.curve-hover-guide { stroke: currentColor; stroke-dasharray: 4 3; opacity: .55; pointer-events: none; }
.curve-hover-card { position: absolute; z-index: 2; top: 8px; right: 8px; width: min(240px, 48%); padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); font-size: 12px; pointer-events: none; }
.curve-hover-card.curve-hover-left { right: auto; left: 8px; }
.curve-hover-card div { display: flex; justify-content: space-between; gap: 8px; }
.curve-hover-card span { overflow-wrap: anywhere; }
.curve-hover-card b { white-space: nowrap; }
</style>
