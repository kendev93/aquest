<script setup lang="ts">
import { computed } from 'vue'
import type { BacktestHistorySummary } from '../types'
import { formatChinaTimestamp } from '../utils/time'
import { formatDuration, formatNumber, formatPercent } from '../utils/format'

interface Props {
  items: BacktestHistorySummary[]
  loading?: boolean
  actionsDisabled?: boolean
  testid: string
  title: string
  emptyText: string
}

const props = withDefaults(defineProps<Props>(), {
  loading: false,
})

const emit = defineEmits<{
  refresh: []
  load: [historyId: string]
  remove: [historyId: string]
}>()

function formatTimestamp(value: string): string {
  return formatChinaTimestamp(value)
}

function summaryLabel(item: BacktestHistorySummary): string {
  const summary = item.summary
  if (typeof summary.market === 'string' && typeof summary.code === 'string') {
    return typeof summary.name === 'string' && summary.name
      ? `${summary.name}（${summary.market} ${summary.code}）`
      : `${summary.market} ${summary.code}`
  }
  if (Array.isArray(summary.instrument_names)) {
    const names = summary.instrument_names
      .map((item) => {
        if (!item || typeof item !== 'object') return null
        const value = item as Record<string, unknown>
        if (typeof value.name !== 'string' || !value.name) return null
        if (typeof value.market === 'string' && typeof value.code === 'string') {
          return `${value.name}（${value.market} ${value.code}）`
        }
        return value.name
      })
      .filter((name): name is string => name !== null)
    if (names.length) {
      const prefix = typeof summary.universe === 'string' ? summary.universe.toUpperCase() : item.backtest_type
      return `${prefix} · ${names.slice(0, 3).join('、')}${names.length > 3 ? ' 等' : ''}`
    }
  }
  if (typeof summary.universe === 'string') return summary.universe.toUpperCase()
  return item.backtest_type
}

function dateRange(item: BacktestHistorySummary): string {
  const start = item.summary.start_date
  const end = item.summary.end_date
  if (typeof start === 'string' && typeof end === 'string') return `${start} → ${end}`
  return '区间未记录'
}

function performanceOf(item: BacktestHistorySummary): Record<string, unknown> | null {
  const performance = item.summary.performance
  if (!performance || typeof performance !== 'object') return null
  return performance as Record<string, unknown>
}

function metricValue(item: BacktestHistorySummary, key: string): number | null {
  const performance = performanceOf(item)
  if (!performance) return null
  const value = performance[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

const showPerformanceColumn = computed(() => props.items.some((item) => performanceOf(item) !== null))
</script>

<template>
  <section class="panel backtest-history-panel" :data-testid="props.testid">
    <div class="panel-heading">
      <div><span class="section-kicker">HISTORY</span><h2>{{ props.title }}</h2></div>
      <button class="secondary-button" type="button" :disabled="props.loading" @click="emit('refresh')">{{ props.loading ? '读取中…' : '刷新' }}</button>
    </div>
    <div v-if="props.loading && !props.items.length" class="inline-empty">正在读取历史记录…</div>
    <div v-else-if="!props.items.length" class="inline-empty">{{ props.emptyText }}</div>
    <div v-else class="table-wrap">
      <table>
        <caption class="sr-only">{{ props.title }}</caption>
        <thead><tr><th>实验/回测</th><th>数据区间</th><th v-if="showPerformanceColumn">绩效</th><th>开始时间</th><th>结束时间</th><th>耗时</th><th>操作</th></tr></thead>
        <tbody>
          <tr v-for="item in props.items" :key="item.history_id">
            <td><strong class="code">{{ summaryLabel(item) }}</strong><small class="history-id">{{ item.history_id }}</small></td>
            <td class="muted-code">{{ dateRange(item) }}</td>
            <td v-if="showPerformanceColumn">
              <div v-if="performanceOf(item)" class="history-metrics">
                <span>收益<strong :class="{ positive: (metricValue(item, 'total_return') ?? 0) >= 0, negative: (metricValue(item, 'total_return') ?? 0) < 0 }">{{ formatPercent(metricValue(item, 'total_return')) }}</strong></span>
                <span>年化<strong :class="{ positive: (metricValue(item, 'annual_return') ?? 0) >= 0, negative: (metricValue(item, 'annual_return') ?? 0) < 0 }">{{ formatPercent(metricValue(item, 'annual_return')) }}</strong></span>
                <span>回撤<strong class="negative">{{ formatPercent(metricValue(item, 'max_drawdown')) }}</strong></span>
                <span>夏普<strong>{{ formatNumber(metricValue(item, 'sharpe')) }}</strong></span>
                <span>胜率<strong>{{ formatPercent(metricValue(item, 'win_rate')) }}</strong></span>
              </div>
              <span v-else class="muted-code">—</span>
            </td>
            <td class="muted-code">{{ formatTimestamp(item.started_at) }}</td>
            <td class="muted-code">{{ formatTimestamp(item.finished_at) }}</td>
            <td>{{ formatDuration(item.duration_seconds) }}</td>
            <td class="history-actions"><button class="table-link" type="button" :data-testid="`${props.testid}-load-${item.history_id}`" :disabled="props.actionsDisabled" @click="emit('load', item.history_id)">加载</button><a class="table-link" :href="`/history-compare?ids=${item.history_id}`" :data-testid="`${props.testid}-compare-${item.history_id}`">对比</a><button class="table-link danger-link" type="button" :data-testid="`${props.testid}-remove-${item.history_id}`" :disabled="props.actionsDisabled" @click="emit('remove', item.history_id)">删除</button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>
