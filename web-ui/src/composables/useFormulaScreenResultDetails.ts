import { reactive, ref, type Ref } from 'vue'

import { fetchScreenHistory, getScreenHistory } from '../api/formulaScreen'
import { fetchLocalChart } from '../api/marketData'
import type {
  JobState,
  LocalMarketChart,
  ResultsMeta,
  ScreenHistorySummary,
  ScreenResult,
} from '../types'
import { resultsToCsv } from '../utils/formulaScreen'
import { formatChinaTimestamp } from '../utils/time'

interface FormulaScreenResultOptions {
  job: Ref<JobState | null>
  showMessage: (text: string, isError?: boolean) => void
  apiMessage: (error: unknown, context: string) => string
}

export function useFormulaScreenResultDetails(options: FormulaScreenResultOptions) {
  const { job, showMessage, apiMessage } = options
  const results = ref<ScreenResult[]>([])
  const resultMeta = ref<ResultsMeta | null>(null)
  const historyItems = ref<ScreenHistorySummary[]>([])
  const historyLoading = ref(false)
  const expandedResultKey = ref<string | null>(null)
  const resultCharts = reactive<Record<string, LocalMarketChart>>({})
  const resultChartLoading = ref<string | null>(null)
  const resultChartErrors = reactive<Record<string, string>>({})
  const primaryIndicatorSelections = reactive<Record<string, string[]>>({})
  const RESULT_CHART_MA_KEYS = ['ma5', 'ma10', 'ma20', 'ma60']

  function resultKey(result: ScreenResult): string {
    return `${result.market}-${result.code}`
  }

  function indicatorOptions(result: ScreenResult): string[] {
    return Object.keys(result.indicator_values)
  }

  function selectedIndicatorIds(result: ScreenResult): string[] {
    const key = resultKey(result)
    const options = indicatorOptions(result)
    const selected = primaryIndicatorSelections[key] ?? options.slice(0, 3)
    return selected.filter((id) => options.includes(id)).slice(0, 3)
  }

  function setPrimaryIndicator(result: ScreenResult, index: number, value: string): void {
    const key = resultKey(result)
    const next = [...selectedIndicatorIds(result)]
    next[index] = value
    primaryIndicatorSelections[key] = next.filter((id, current, all) => id && all.indexOf(id) === current)
  }

  function formatHistoryDate(value: string): string {
    return formatChinaTimestamp(value)
  }

  let historyRequest = 0
  let resultVersion = 0

  function applyResultPayload(nextResults: ScreenResult[], nextMeta: ResultsMeta): void {
    resultVersion += 1
    results.value = nextResults
    resultMeta.value = nextMeta
    expandedResultKey.value = null
    resultChartLoading.value = null
    for (const cache of [resultCharts, resultChartErrors, primaryIndicatorSelections]) {
      for (const key of Object.keys(cache)) delete cache[key]
    }
  }

  async function refreshScreenHistory(): Promise<void> {
    historyLoading.value = true
    try {
      historyItems.value = await fetchScreenHistory()
    } catch {
      historyItems.value = []
    } finally {
      historyLoading.value = false
    }
  }

  function historyJobState(item: ScreenHistorySummary): JobState {
    return {
      job_id: item.history_id,
      status: 'completed',
      progress: 1,
      total_candidates: item.total_candidates,
      total_scanned: item.total_scanned,
      total_signals: item.total_signals,
      errors: item.errors,
      skipped: item.skipped,
      error: null,
      worker_count: null,
    }
  }

  async function loadScreenHistory(historyId: string): Promise<void> {
    const request = ++historyRequest
    const version = resultVersion
    const priorJobId = job.value?.job_id
    try {
      const record = await getScreenHistory(historyId)
      if (request !== historyRequest || version !== resultVersion || job.value?.job_id !== priorJobId) return
      applyResultPayload(record.results, record.meta)
      job.value = historyJobState(historyItems.value.find((item) => item.history_id === historyId) ?? {
        history_id: record.history_id,
        created_at: record.created_at,
        total_candidates: record.meta.total_candidates,
        total_scanned: record.meta.total_scanned,
        total_signals: record.meta.total_signals,
        errors: record.meta.errors,
        skipped: record.meta.skipped,
        result_count: record.results.length,
      })
      showMessage(`已加载历史筛选：${formatHistoryDate(record.created_at)}`)
    } catch (error) {
      if (request === historyRequest && version === resultVersion) {
        showMessage(apiMessage(error, '历史筛选加载失败'), true)
      }
    }
  }

  async function toggleResultDetails(result: ScreenResult): Promise<void> {
    const key = resultKey(result)
    if (expandedResultKey.value === key) {
      expandedResultKey.value = null
      return
    }
    expandedResultKey.value = key
    if (resultCharts[key]) return
    const version = resultVersion
    resultChartLoading.value = key
    delete resultChartErrors[key]
    try {
      const date = String(result.signal_date).replace(/^(\d{4})(\d{2})(\d{2})$/, '$1-$2-$3')
      const chart = await fetchLocalChart({
        market: result.market as 'SH' | 'SZ',
        code: result.code,
        period: 'daily',
        end_date: date,
        limit: 220,
      })
      if (version === resultVersion) resultCharts[key] = chart
    } catch (error) {
      if (version === resultVersion) resultChartErrors[key] = apiMessage(error, '标的行情加载失败')
    } finally {
      if (version === resultVersion && resultChartLoading.value === key) resultChartLoading.value = null
    }
  }

  function download(filename: string, content: string, type: string): void {
    const url = URL.createObjectURL(new Blob([content], { type }))
    const link = document.createElement('a')
    link.href = url
    link.download = filename
    link.click()
    URL.revokeObjectURL(url)
  }

  function exportJson(): void {
    download('formula-screen-results.json', JSON.stringify({ summary: resultMeta.value, results: results.value }, null, 2), 'application/json')
  }

  function exportCsv(): void {
    download('formula-screen-results.csv', resultsToCsv(results.value), 'text/csv;charset=utf-8')
  }

  return {
    results,
    resultMeta,
    historyItems,
    historyLoading,
    expandedResultKey,
    resultCharts,
    resultChartLoading,
    resultChartErrors,
    RESULT_CHART_MA_KEYS,
    resultKey,
    indicatorOptions,
    selectedIndicatorIds,
    setPrimaryIndicator,
    formatHistoryDate,
    applyResultPayload,
    refreshScreenHistory,
    loadScreenHistory,
    toggleResultDetails,
    exportJson,
    exportCsv,
  }
}
