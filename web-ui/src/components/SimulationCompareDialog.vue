<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ApiError, createRequestClient } from '../api/client'
import { buildChartGeometry, curveHoverIndex } from '../utils/chart'
import { formatPercent } from '../utils/format'
import {
  SIMULATION_COLORS,
  SIMULATION_COMPARE_GROUPS,
  buildCompareCurves,
  type SimulationCompareAccount,
} from '../utils/simulationCompare'

const props = defineProps<{ ids: string[] }>()
const emit = defineEmits<{ close: [] }>()

const endpoint = '/api/v1/strategy-pool/simulations'
const request = createRequestClient({ errorClass: ApiError, messages: { fallback: '模拟盘对比请求失败' } })
const CHART_WIDTH = 820
const CHART_HEIGHT = 260
const PADDING = { left: 52, right: 16, top: 16, bottom: 28 }

const accounts = ref<SimulationCompareAccount[]>([])
const loading = ref(false)
const error = ref('')
let requestToken = 0

async function load(): Promise<void> {
  const token = ++requestToken
  loading.value = true
  error.value = ''
  try {
    const query = new URLSearchParams()
    for (const id of props.ids) query.append('ids', id)
    const response = await request<{ data: SimulationCompareAccount[] }>(`${endpoint}/compare?${query.toString()}`)
    if (token !== requestToken) return
    accounts.value = response.data
  } catch (exc) {
    if (token !== requestToken) return
    accounts.value = []
    error.value = exc instanceof Error ? exc.message : '模拟盘对比请求失败'
  } finally {
    if (token === requestToken) loading.value = false
  }
}

watch(() => props.ids.join(','), () => { void load() }, { immediate: true })

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') emit('close')
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  requestToken += 1
  window.removeEventListener('keydown', onKeydown)
})

const curves = computed(() => buildCompareCurves(accounts.value))

const geometry = computed(() => {
  const data = curves.value
  if (data.dates.length < 2) return null
  return buildChartGeometry(
    data.series.map(series =>
      series.values
        .map((value, index) => ({ x: index, y: value ?? Number.NaN }))
        .filter(point => Number.isFinite(point.y)),
    ),
    {
      width: CHART_WIDTH, height: CHART_HEIGHT,
      paddingLeft: PADDING.left, paddingRight: PADDING.right,
      paddingTop: PADDING.top, paddingBottom: PADDING.bottom,
      includeZero: true,
    },
  )
})

const plot = computed(() => {
  const data = curves.value
  const geo = geometry.value
  if (!geo) return null
  const innerWidth = CHART_WIDTH - PADDING.left - PADDING.right
  const innerHeight = CHART_HEIGHT - PADDING.top - PADDING.bottom
  const xOf = (index: number) => PADDING.left + index / Math.max(1, data.dates.length - 1) * innerWidth
  const yOf = (value: number) => PADDING.top + innerHeight - (value - geo.min) / Math.max(1e-9, geo.max - geo.min) * innerHeight
  const lines = data.series.map((series, index) => ({
    id: series.id, name: series.name, color: series.color, points: geo.lines[index] ?? '',
  }))
  // 只有一天净值的盘画不出折线，单独画圆点，避免看起来像没数据。
  const dots = data.series.flatMap((series) => {
    const finite = series.values
      .map((value, index) => value === null ? null : { x: xOf(index), y: yOf(value) })
      .filter((point): point is { x: number; y: number } => point !== null)
    return finite.length === 1 ? [{ ...finite[0]!, color: series.color }] : []
  })
  return { ...geo, lines, dots }
})

const xTicks = computed(() => {
  const dates = curves.value.dates
  if (dates.length < 2) return []
  const innerWidth = CHART_WIDTH - PADDING.left - PADDING.right
  return Array.from({ length: 5 }, (_, index) => {
    const position = Math.round((dates.length - 1) * index / 4)
    return {
      x: PADDING.left + position / (dates.length - 1) * innerWidth,
      label: dates[position] ?? '',
      anchor: position === 0 ? 'start' : position === dates.length - 1 ? 'end' : 'middle',
    }
  }).filter((tick, index, all) => index === 0 || tick.label !== all[index - 1]!.label)
})

const hoverIndex = ref<number | null>(null)
const hover = computed(() => {
  const index = hoverIndex.value
  const data = curves.value
  const geo = geometry.value
  if (index === null || !geo || index < 0 || index >= data.dates.length) return null
  const innerWidth = CHART_WIDTH - PADDING.left - PADDING.right
  return {
    date: data.dates[index]!,
    x: PADDING.left + index / Math.max(1, data.dates.length - 1) * innerWidth,
    rows: data.series.map(series => ({ name: series.name, color: series.color, value: series.values[index] ?? null })),
  }
})

function trackHover(event: PointerEvent): void {
  hoverIndex.value = curveHoverIndex(
    event, PADDING.left, CHART_WIDTH - PADDING.right,
    PADDING.top, CHART_HEIGHT - PADDING.bottom, curves.value.dates.length,
  )
}

watch(curves, () => { hoverIndex.value = null })

function colorOf(index: number): string {
  return SIMULATION_COLORS[index % SIMULATION_COLORS.length]
}
</script>

<template>
  <div class="simulation-compare-backdrop" @click.self="emit('close')">
    <section
      class="simulation-compare-dialog" role="dialog" aria-modal="true"
      aria-labelledby="simulation-compare-title" data-testid="simulation-compare-dialog"
    >
      <header class="simulation-compare-heading">
        <div>
          <p class="eyebrow">SIMULATIONS / COMPARE</p>
          <h2 id="simulation-compare-title">模拟盘对比</h2>
          <small>{{ loading ? '正在读取对比数据…' : `${accounts.length} 个模拟盘` }}</small>
        </div>
        <button class="button-secondary" type="button" data-testid="simulation-compare-close" @click="emit('close')">关闭</button>
      </header>
      <p v-if="error" class="notice error-notice" role="alert" data-testid="simulation-compare-error">{{ error }}</p>
      <p v-else-if="loading" class="simulation-compare-empty" data-testid="simulation-compare-loading">正在读取对比数据…</p>
      <template v-else-if="accounts.length">
        <div class="simulation-compare-legend">
          <span v-for="(series, index) in curves.series" :key="series.id" :style="{ color: colorOf(index) }">{{ series.name }}</span>
        </div>
        <div class="simulation-compare-plot">
          <svg
            v-if="plot" class="simulation-compare-chart" :viewBox="`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`"
            role="img" aria-label="选中模拟盘累计收益对比" data-testid="simulation-compare-chart"
            @pointermove="trackHover" @pointerleave="hoverIndex = null"
          >
            <line
              v-for="tick in plot.ticks" :key="`grid-${tick.y}`" :x1="PADDING.left"
              :x2="CHART_WIDTH - PADDING.right" :y1="tick.y" :y2="tick.y" class="compare-grid"
            />
            <line
              v-if="plot.zeroY !== null" :x1="PADDING.left" :x2="CHART_WIDTH - PADDING.right"
              :y1="plot.zeroY" :y2="plot.zeroY" class="compare-zero"
            />
            <text v-for="tick in plot.ticks" :key="`label-${tick.y}`" :x="PADDING.left - 8" :y="tick.y + 4" text-anchor="end">{{ formatPercent(tick.value) }}</text>
            <text v-for="tick in xTicks" :key="`x-${tick.x}`" :x="tick.x" :y="CHART_HEIGHT - 6" :text-anchor="tick.anchor">{{ tick.label }}</text>
            <g v-for="line in plot.lines" :key="line.id">
              <polyline :points="line.points" :stroke="line.color" fill="none" stroke-width="2.5" />
            </g>
            <circle v-for="(dot, index) in plot.dots" :key="`dot-${index}`" :cx="dot.x" :cy="dot.y" r="3.5" :fill="dot.color" />
            <line
              v-if="hover" :x1="hover.x" :x2="hover.x" :y1="PADDING.top"
              :y2="CHART_HEIGHT - PADDING.bottom" class="curve-hover-guide"
            />
          </svg>
          <p v-else class="simulation-compare-empty" data-testid="simulation-compare-empty-chart">选中模拟盘暂无可绘制的净值曲线（至少需要两个交易日）。</p>
          <div
            v-if="hover" class="simulation-compare-tooltip" :class="{ 'simulation-compare-tooltip-left': hover.x > CHART_WIDTH / 2 }"
            role="tooltip" data-testid="simulation-compare-tooltip"
          >
            <strong>{{ hover.date }} · 累计收益</strong>
            <div v-for="(row, index) in hover.rows" :key="index">
              <span :style="{ color: row.color }">{{ row.name }}</span><b>{{ formatPercent(row.value) }}</b>
            </div>
          </div>
        </div>
        <div class="simulation-compare-table-wrap">
          <table data-testid="simulation-compare-table">
            <thead>
              <tr>
                <th>指标</th>
                <th v-for="(account, index) in accounts" :key="account.id">
                  <i class="simulation-compare-swatch" :style="{ background: colorOf(index) }" aria-hidden="true"></i>{{ account.name }}
                </th>
              </tr>
            </thead>
            <tbody v-for="group in SIMULATION_COMPARE_GROUPS" :key="group.title">
              <tr class="simulation-compare-group">
                <th :colspan="accounts.length + 1">{{ group.title }}</th>
              </tr>
              <tr v-for="row in group.rows" :key="row.key">
                <th scope="row">{{ row.label }}</th>
                <td v-for="account in accounts" :key="`${row.key}-${account.id}`">{{ row.format(account) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="simulation-compare-note">曲线按各盘初始资金归一为成立以来累计收益率；「—」表示该项在当前样本下不产出（统计类指标需至少 20 个净值日），不是 0。</p>
      </template>
      <p v-else class="simulation-compare-empty">暂无可对比的模拟盘。</p>
    </section>
  </div>
</template>

<style scoped>
.simulation-compare-backdrop { position: fixed; inset: 0; z-index: 1000; display: grid; place-items: center; padding: 20px; background: #0008; }
.simulation-compare-dialog { width: min(1100px, 100%); max-height: 90vh; overflow-y: auto; padding: clamp(16px, 2vw, 24px); border: 1px solid var(--border); border-radius: 12px; background: var(--surface); color: var(--text); }
.simulation-compare-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
.simulation-compare-heading h2 { margin: 4px 0; color: var(--text); font-size: 20px; }
.simulation-compare-heading small, .simulation-compare-note { color: var(--muted); font-size: 12px; }
.simulation-compare-heading .eyebrow { margin: 0; color: var(--muted); font-size: 11px; letter-spacing: .08em; }
.simulation-compare-legend { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; margin: 12px 0 6px; font-size: 12px; }
.simulation-compare-plot { position: relative; }
.simulation-compare-chart { display: block; width: 100%; color: var(--muted); margin-bottom: 10px; }
.simulation-compare-chart text { fill: currentColor; font-size: 11px; }
.compare-grid { stroke: var(--border); opacity: .6; }
.compare-zero { stroke: currentColor; opacity: .55; }
.curve-hover-guide { stroke: currentColor; stroke-dasharray: 4 3; opacity: .55; pointer-events: none; }
.simulation-compare-tooltip { position: absolute; z-index: 2; top: 8px; right: 8px; width: min(260px, 48%); padding: 8px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); color: var(--text); font-size: 12px; pointer-events: none; }
.simulation-compare-tooltip.simulation-compare-tooltip-left { right: auto; left: 8px; }
.simulation-compare-tooltip div { display: flex; justify-content: space-between; gap: 8px; }
.simulation-compare-tooltip span { overflow-wrap: anywhere; }
.simulation-compare-tooltip b { white-space: nowrap; }
.simulation-compare-table-wrap { overflow-x: auto; margin-top: 8px; }
.simulation-compare-table-wrap table { width: 100%; border-collapse: collapse; font-size: 12px; }
.simulation-compare-table-wrap th, .simulation-compare-table-wrap td { padding: 8px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; text-align: left; font-variant-numeric: tabular-nums; }
.simulation-compare-table-wrap thead th { color: var(--muted); }
.simulation-compare-table-wrap tbody th { color: var(--muted); font-weight: 400; }
.simulation-compare-group th { padding-top: 14px; color: var(--text); font-size: 12px; font-weight: 600; background: var(--surface-raised); }
.simulation-compare-swatch { display: inline-block; width: 8px; height: 8px; margin-right: 5px; border-radius: 50%; }
.simulation-compare-empty { margin: 16px 0; padding: 20px 14px; border: 1px dashed var(--border-strong); border-radius: 6px; color: var(--muted); font-size: 13px; }
.simulation-compare-note { margin: 10px 0 0; }
</style>
