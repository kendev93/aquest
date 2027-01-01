<script setup lang="ts">
import PageIntro from '../components/PageIntro.vue'
import { computed, onActivated, onMounted, onUnmounted, ref, shallowRef, watch } from 'vue'

import {
  compareHistory,
  fetchHistoryCompareCandidates,
  type HistoryCompareCandidate,
  type HistoryCompareReport,
} from '../api/historyCompare'
import { describeError } from '../api/client'
import TermHint from '../components/TermHint.vue'
import { buildChartGeometry, formatChartValue } from '../utils/chart'
import {
  axisNote,
  buildDateAxis,
  buildSeries,
  colorFor,
  dateRangeText,
  formatLastValue,
  formatMetricValue,
  formatNativeValue,
  isEquityCurve,
  lastValueTone,
  metricCell,
  metricTitle,
  normalizeNote,
  seriesLabel,
} from '../utils/historyCompare'
import { formatChinaTimestamp } from '../utils/time'
import AppTopbar from '../components/AppTopbar.vue'
import ResultDisclaimer from '../components/ResultDisclaimer.vue'

const CHART_WIDTH = 820
const CHART_HEIGHT = 240

const candidates = ref<HistoryCompareCandidate[]>([])
const selected = ref<string[]>([])
const report = shallowRef<HistoryCompareReport | null>(null)
const loading = ref(false)
const listing = ref(false)
const message = ref('')
const typeFilter = ref('all')
const query = ref('')
const page = ref(1)
let compareVersion = 0
let listVersion = 0
onUnmounted(() => { compareVersion += 1; listVersion += 1 })
const normalize = ref<'capital' | 'first'>('capital')
const xAxis = ref<'date' | 'index'>('date')

const maxItems = ref(5)
const types = computed(() => {
  const seen = new Map<string, string>()
  for (const item of candidates.value) {
    seen.set(item.backtest_type, item.type_label)
  }
  return [...seen.entries()].map(([backtest_type, type_label]) => ({ backtest_type, type_label }))
})
const filteredCandidates = computed(() => {
  const keyword = query.value.trim().toLowerCase()
  return candidates.value.filter((item) =>
    (typeFilter.value === 'all' || item.backtest_type === typeFilter.value)
    && (!keyword || `${item.label} ${item.subtitle} ${item.history_id}`.toLowerCase().includes(keyword)))
})
const pageCount = computed(() => Math.max(1, Math.ceil(filteredCandidates.value.length / 20)))
const visibleCandidates = computed(() => filteredCandidates.value.slice((page.value - 1) * 20, page.value * 20))
watch([query, typeFilter, candidates], () => { page.value = 1 })
watch([() => selected.value.join(','), normalize], () => {
  compareVersion += 1
  loading.value = false
  report.value = null
}, { flush: 'sync' })
const canCompare = computed(
  () => selected.value.length >= 2 && selected.value.length <= maxItems.value && !loading.value,
)
const selectedItems = computed(() => report.value?.items ?? [])

const isEquity = computed(() => isEquityCurve(report.value?.curve_group.kind))

const plottedItems = computed(() => {
  const group = report.value?.curve_group
  if (!group?.history_ids.length) return []
  return selectedItems.value.filter((item) => group.history_ids.includes(item.history_id))
})

const dateAxis = computed(() => buildDateAxis(plottedItems.value))

const geometry = computed(() =>
  buildChartGeometry(
    buildSeries(plottedItems.value, {
      xAxis: xAxis.value,
      isEquity: isEquity.value,
      axis: dateAxis.value,
    }),
    { width: CHART_WIDTH, height: CHART_HEIGHT, includeZero: isEquity.value },
  ),
)

const metricRows = computed(() => selectedItems.value[0]?.metrics ?? [])

function toggle(historyId: string): void {
  const index = selected.value.indexOf(historyId)
  if (index >= 0) {
    selected.value.splice(index, 1)
    return
  }
  if (selected.value.length >= maxItems.value) {
    message.value = `一次最多对比 ${maxItems.value} 条，多了就分不清了`
    return
  }
  selected.value.push(historyId)
}

function clearSelection(): void {
  selected.value = []
  report.value = null
}

async function loadCandidates(): Promise<void> {
  const version = ++listVersion
  listing.value = true
  try {
    const payload = await fetchHistoryCompareCandidates()
    if (version !== listVersion) return
    candidates.value = payload.items
    maxItems.value = payload.max_items
    const known = new Set(payload.items.map((item) => item.history_id))
    selected.value = selected.value.filter((id) => known.has(id))
  } catch (error) {
    message.value = apiMessage(error)
  } finally {
    if (version === listVersion) listing.value = false
  }
}

async function run(): Promise<void> {
  if (!canCompare.value) return
  const version = ++compareVersion
  loading.value = true
  message.value = ''
  try {
    const completed = await compareHistory({
      history_ids: [...selected.value],
      normalize: normalize.value,
      x_axis: xAxis.value,
    })
    if (version === compareVersion) report.value = completed
  } catch (error) {
    if (version === compareVersion) message.value = apiMessage(error)
  } finally {
    if (version === compareVersion) loading.value = false
  }
}

function apiMessage(error: unknown): string {
  return describeError(error, { fallback: '读取历史记录失败，请检查本地 PostgreSQL 数据后重试。' })
}

async function loadLinkedHistory(): Promise<void> {
  const params = new URLSearchParams(window.location.search)
  const ids = (params.get('ids') ?? '')
    .split(',')
    .map((value) => value.trim())
    .filter(Boolean)
  if (ids.length) {
    compareVersion += 1
    loading.value = false
    report.value = null
    selected.value = [...new Set(ids)].slice(0, maxItems.value)
  }
  await loadCandidates()
  if (selected.value.length >= 2) await run()
}

let activated = false
onMounted(loadLinkedHistory)
onActivated(() => {
  if (activated) void loadLinkedHistory()
  activated = true
})
</script>

<template>
  <div class="screen-page compare-page" data-testid="history-compare-page">
    <AppTopbar />

    <main class="content-shell">
      <PageIntro
        eyebrow="HISTORY / COMPARE"
        title="回测历史对比"
        copy="把做过的实验摆在一起看：曲线叠绘 + 指标并排。只读历史，不重跑任何回测。"
        note-label="先把话说前头"
        guide-key="history-compare"
      >
        <strong>不同口径不排在一列里比大小</strong>
        <small>跨类型时收益类数字只能定性参照；界面会写明每个数字来自哪一口径</small>
      </PageIntro>

      <div v-if="message" class="notice" role="alert" data-testid="compare-message">{{ message }}</div>

      <section class="panel compare-config" data-testid="compare-config">
        <div class="panel-heading">
          <div><span class="section-kicker">01 / SELECT</span><h2>选择记录</h2></div>
          <div class="compare-heading-actions">
            <button class="secondary-button" type="button" :disabled="listing" data-testid="compare-refresh" @click="loadCandidates">{{ listing ? '读取中…' : '刷新' }}</button>
            <button class="secondary-button" type="button" data-testid="compare-clear" @click="clearSelection">清空</button>
            <button class="primary-button" type="button" :disabled="!canCompare" data-testid="compare-run" @click="run">
              <span v-if="loading" class="spinner" aria-hidden="true"></span>{{ loading ? '对比中…' : `对比这 ${selected.length} 条` }}
            </button>
          </div>
        </div>

        <div class="compare-options">
          <div>
            <label for="compare-normalize">归一化方式<TermHint term="historyNormalize" /></label>
            <select id="compare-normalize" v-model="normalize" data-testid="compare-normalize">
              <option value="capital">除以本金（收益率）</option>
              <option value="first">除以首值（起点为 0%）</option>
            </select>
          </div>
          <div>
            <label for="compare-x-axis">横轴</label>
            <select id="compare-x-axis" v-model="xAxis" data-testid="compare-x-axis">
              <option value="date">按日期</option>
              <option value="index">按第 N 个交易日</option>
            </select>
          </div>
          <div>
            <label for="compare-type">只看某一类</label>
            <select id="compare-type" v-model="typeFilter" data-testid="compare-type">
              <option value="all">全部类型</option>
              <option v-for="option in types" :key="option.backtest_type" :value="option.backtest_type">{{ option.type_label }}</option>
            </select>
          </div>
        </div>

        <label>搜索历史 <input v-model="query" type="search" placeholder="名称、代码或记录 ID"></label>
        <p class="helper">已选 {{ selected.length }} / {{ maxItems }} 条。同类型的多次实验才是可比的；跨类型只能比规模与显著性。</p>

        <div v-if="!visibleCandidates.length" class="inline-empty" data-testid="compare-empty-candidates">{{ listing ? '正在读取历史记录…' : candidates.length ? '没有匹配的历史记录。' : '暂无历史记录。' }}</div>
        <div v-else class="table-wrap">
          <table>
            <caption class="sr-only">可选的历史记录</caption>
            <thead><tr><th>勾选</th><th>记录</th><th>类型</th><th>数据区间</th><th>曲线</th><th>完成时间</th></tr></thead>
            <tbody>
              <tr v-for="item in visibleCandidates" :key="item.history_id">
                <td><input type="checkbox" :data-testid="`compare-pick-${item.history_id}`" :checked="selected.includes(item.history_id)" @change="toggle(item.history_id)"></td>
                <td><strong class="code">{{ item.label }}</strong><small class="history-id">{{ item.subtitle }}</small></td>
                <td>{{ item.type_label }}</td>
                <td class="muted-code">{{ item.date_range.start && item.date_range.end ? `${item.date_range.start} → ${item.date_range.end}` : '区间未记录' }}</td>
                <td class="muted-code">{{ item.curve_kind_label || '无曲线' }}</td>
                <td class="muted-code">{{ formatChinaTimestamp(item.finished_at) }}</td>
              </tr>
            </tbody>
          </table>
          <nav v-if="pageCount > 1" class="pagination" aria-label="可选历史分页"><button type="button" :disabled="page <= 1" @click="page -= 1">上一页</button><span>{{ page }} / {{ pageCount }}</span><button type="button" :disabled="page >= pageCount" @click="page += 1">下一页</button></nav>
        </div>
      </section>

      <section v-if="report" class="results-panel panel" data-testid="compare-results" aria-live="polite">
        <div class="panel-heading results-heading">
          <div><span class="section-kicker">02 / COMPARE</span><h2>对比结果</h2></div>
        </div>

        <ul v-if="report.warnings.length" class="compare-warnings" data-testid="compare-warnings">
          <li v-for="warning in report.warnings" :key="warning">{{ warning }}</li>
        </ul>

        <figure class="compare-chart" data-testid="compare-chart" :class="{ 'compare-chart-empty': !geometry }">
          <figcaption>
            <span>{{ report.curve_group.kind_label || '没有可绘制的曲线' }} · {{ report.curve_group.unit || '—' }}</span>
            <small>{{ report.curve_group.note }}</small>
          </figcaption>
          <svg v-if="geometry" :viewBox="`0 0 ${CHART_WIDTH} ${CHART_HEIGHT}`" role="img" :aria-label="`${report.curve_group.kind_label}叠绘`">
            <line v-for="tick in geometry.ticks" :key="`grid-${tick.y}`" :x1="46" :x2="CHART_WIDTH - 12" :y1="tick.y" :y2="tick.y" class="compare-grid" />
            <line v-if="geometry.zeroY !== null" :x1="46" :x2="CHART_WIDTH - 12" :y1="geometry.zeroY" :y2="geometry.zeroY" class="compare-zero" />
            <text v-for="tick in geometry.ticks" :key="`label-${tick.y}`" :x="6" :y="tick.y + 4" class="compare-axis-text">{{ formatChartValue(tick.value, isEquity ? 1 : 3) }}</text>
            <polyline
              v-for="item in plottedItems"
              :key="item.history_id"
              :points="geometry.lines[plottedItems.indexOf(item)]"
              :stroke="colorFor(plottedItems, item.history_id)"
              class="compare-line"
              fill="none"
            />
          </svg>
          <p v-else class="inline-empty">没有可绘制的曲线{{ report.curve_group.note ? `：${report.curve_group.note}` : '' }}</p>
          <div class="compare-legend">
            <span v-for="item in plottedItems" :key="`legend-${item.history_id}`" class="compare-legend-item">
              <i :style="{ background: colorFor(plottedItems, item.history_id) }" aria-hidden="true"></i>
              {{ seriesLabel(item) }}<small v-if="item.curve?.note">{{ item.curve.note }}</small>
              <strong :class="lastValueTone(item, isEquity)">{{ formatLastValue(item, isEquity) }}</strong>
            </span>
            <small class="compare-axis-note">{{ axisNote(xAxis) }}<template v-if="isEquity"> · {{ normalizeNote(report.normalize, report.curve_group.kind) }}</template></small>
          </div>
        </figure>

        <div class="table-wrap">
          <table>
            <caption class="sr-only">指标并排</caption>
            <thead>
              <tr>
                <th>指标</th>
                <th v-for="item in selectedItems" :key="`head-${item.history_id}`">{{ item.type_label }}<small class="history-id">{{ item.subtitle }} · {{ item.short_id }}</small></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in metricRows" :key="row.key">
                <th scope="row">{{ row.label }}</th>
                <td v-for="item in selectedItems" :key="`${row.key}-${item.history_id}`">
                  <span :title="metricTitle(item, row.key)" :class="{ 'compare-missing': metricCell(item, row.key)?.value === null }">{{ formatMetricValue(metricCell(item, row.key)) }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="helper">每一格鼠标悬停可以看到这个数字来自哪一口径；显示「—」的格子表示这一口径该类型不产出，不是 0。</p>

        <div class="compare-native-grid">
          <article v-for="item in selectedItems" :key="`native-${item.history_id}`" class="compare-native-card">
            <h3>{{ item.type_label }}专属指标</h3>
            <p class="muted-code">{{ item.label }}</p>
            <dl>
              <div v-for="metric in item.native_metrics" :key="`${item.history_id}-${metric.key}`">
                <dt :title="metric.note ?? metric.source">{{ metric.label }}</dt>
                <dd>{{ formatNativeValue(metric) }}</dd>
              </div>
            </dl>
            <p class="compare-native-note">{{ dateRangeText(item) }}</p>
            <p v-if="item.curve_unavailable_reason" class="compare-native-note">曲线：{{ item.curve_unavailable_reason }}</p>
          </article>
        </div>
      </section>
      <ResultDisclaimer />
    </main>
  </div>
</template>
