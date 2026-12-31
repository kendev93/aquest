import { computed, ref, watch, type Ref } from 'vue'

import {
  deleteSwingResearchHistory,
  fetchSwingResearchHistory,
  getSwingResearchHistory,
  type SwingHistoryRecord,
} from '../api/swingResearch'
import type {
  BacktestHistorySummary,
  SwingLabel,
  SwingOverviewResult,
  SwingStudyResult,
} from '../types'
import { formatElapsedRounded } from '../utils/format'
import { formatChinaTimestamp } from '../utils/time'

/** 第一步表单的存档形状。存的是表单本身而不是请求体，回填时才能直接赋值。 */
interface OverviewFormSnapshot {
  universe?: 'all' | 'sh' | 'sz'
  startDate?: string
  endDate?: string
  multiplesText?: string
  minBars?: number
  atrWindow?: number
  limitStocks?: number
}

const SWING_LABELS: SwingLabel[] = [
  'up_onset_ahead',
  'down_onset_ahead',
  'up_leg_start',
  'down_leg_start',
]

interface SwingOverviewFormState {
  universe: 'all' | 'sh' | 'sz'
  startDate: string
  endDate: string
  multiplesText: string
  minBars: number
  atrWindow: number
  limitStocks: number
}

interface SwingStudyFormState {
  universe: 'all' | 'sh' | 'sz'
  startDate: string
  endDate: string
  reversalMultiple: number
  minBars: number
  atrWindow: number
  horizon: number
  labels: SwingLabel[]
  permutations: number
  blockSize: number
  alpha: number
  minCrossSection: number
  limitStocks: number
  includeCustom: boolean
}

interface SwingResearchHistoryOptions {
  study: SwingStudyFormState
  overview: SwingOverviewFormState
  overviewResult: Ref<SwingOverviewResult | null>
  studyResult: Ref<SwingStudyResult | null>
  message: Ref<string>
  errorMessage: (error: unknown) => string
  canChange?: () => boolean
  onOverviewRestored?: (snapshot: SwingOverviewFormState | null) => void
}

export function useSwingResearchHistory(options: SwingResearchHistoryOptions) {
  const { study, overview, overviewResult, studyResult, message, errorMessage } = options
  // 历史列表：后端已按完成时间由近到远排好，这里只管切片分页。
  const history = ref<BacktestHistorySummary[]>([])
  const historyLoading = ref(false)
  const historyBusy = ref(false)
  const historyError = ref('')
  let historyVersion = 0
  const activeHistoryId = ref('')
  const historyPage = ref(1)
  const historyPageSize = 10

  async function loadHistory(): Promise<void> {
    const version = ++historyVersion
    historyLoading.value = true
    historyError.value = ''
    try {
      const entries = await fetchSwingResearchHistory()
      if (version === historyVersion) history.value = entries
    } catch (error) {
      if (version === historyVersion) historyError.value = errorMessage(error)
    } finally {
      if (version === historyVersion) historyLoading.value = false
    }
  }

  function finiteOr(value: unknown, fallback: number): number {
    return typeof value === 'number' && Number.isFinite(value) ? value : fallback
  }

  function assignUniverse(
    target: { universe: 'all' | 'sh' | 'sz' },
    value: unknown,
  ): void {
    if (value === 'all' || value === 'sh' || value === 'sz') target.universe = value
  }

  /**
   * 把历史记录里存的两步参数回填进表单。
   *
   * 第一步优先用存档的表单快照（连候选阈值那种纯界面的输入都还原）；老记录
   * 没有快照时，用第二步的同名参数凑一个 —— 这两步的口径本来就是一致的。
   */
  function applyStoredForm(record: SwingHistoryRecord): void {
    const request = record.request ?? {}
    assignUniverse(study, request.universe)
    study.startDate = typeof request.start_date === 'string' ? request.start_date : ''
    study.endDate = typeof request.end_date === 'string' ? request.end_date : ''
    study.reversalMultiple = finiteOr(request.reversal_multiple, study.reversalMultiple)
    study.minBars = finiteOr(request.min_bars, study.minBars)
    study.atrWindow = finiteOr(request.atr_window, study.atrWindow)
    study.horizon = finiteOr(request.horizon, study.horizon)
    study.permutations = finiteOr(request.permutations, study.permutations)
    study.blockSize = finiteOr(request.block_size, study.blockSize)
    study.alpha = finiteOr(request.alpha, study.alpha)
    study.minCrossSection = finiteOr(request.min_cross_section, study.minCrossSection)
    study.limitStocks = request.limit_stocks === null ? 0 : finiteOr(request.limit_stocks, study.limitStocks)
    if (typeof request.include_custom === 'boolean') study.includeCustom = request.include_custom
    const labels = Array.isArray(request.labels)
      ? request.labels.filter((item): item is SwingLabel => SWING_LABELS.includes(item as SwingLabel))
      : []
    // 一个标签都不剩会让「运行」按钮禁用，宁可保持原来的选择。
    if (labels.length) study.labels = labels

    const snapshot = (request.overview_request ?? null) as OverviewFormSnapshot | null
    assignUniverse(overview, snapshot?.universe ?? study.universe)
    overview.startDate = typeof snapshot?.startDate === 'string'
      ? snapshot.startDate
      : study.startDate
    overview.endDate = typeof snapshot?.endDate === 'string' ? snapshot.endDate : study.endDate
    overview.multiplesText = typeof snapshot?.multiplesText === 'string'
      ? snapshot.multiplesText
      : String(study.reversalMultiple)
    overview.minBars = finiteOr(snapshot?.minBars, study.minBars)
    overview.atrWindow = finiteOr(snapshot?.atrWindow, study.atrWindow)
    overview.limitStocks = finiteOr(snapshot?.limitStocks, study.limitStocks)
  }

  async function loadHistoryDetail(historyId: string): Promise<void> {
    if (!historyId || historyBusy.value || options.canChange?.() === false) return
    historyBusy.value = true
    try {
      const record = await getSwingResearchHistory(historyId)
      applyStoredForm(record)
      overviewResult.value = record.request?.overview_result ?? null
      studyResult.value = record.result ?? null
      options.onOverviewRestored?.(overviewResult.value ? { ...overview } : null)
      activeHistoryId.value = historyId
      message.value = '已加载历史波段研究，并还原当时两步的参数与结论。'
    } catch (error) {
      message.value = errorMessage(error)
    } finally {
      historyBusy.value = false
    }
  }

  /**
   * 删除一条历史。页面上的结果刻意保留：删的是存档，不是已经算出来的结论。
   */
  async function removeHistory(historyId: string): Promise<void> {
    if (historyBusy.value || options.canChange?.() === false) return
    historyBusy.value = true
    try {
      const deleted = await deleteSwingResearchHistory(historyId)
      if (!deleted) {
        message.value = '这条历史记录不存在，或已经删掉了。'
        await loadHistory()
        return
      }
      if (activeHistoryId.value === historyId) activeHistoryId.value = ''
      await loadHistory()
      message.value = '历史记录已删除；页面上的结果保持不变。'
    } catch (error) {
      message.value = errorMessage(error)
    } finally {
      historyBusy.value = false
    }
  }

  const historyPageCount = computed(() => Math.max(1, Math.ceil(history.value.length / historyPageSize)))
  const historyPageRows = computed(() => history.value.slice(
    (historyPage.value - 1) * historyPageSize,
    historyPage.value * historyPageSize,
  ))
  // 删到只剩一页时把页码收回来，否则会停在一个空白页上。
  watch(historyPageCount, () => {
    if (historyPage.value > historyPageCount.value) historyPage.value = historyPageCount.value
  })

  /** created_at 存的是朴素 UTC 时间，不换算会比北京时间慢 8 小时。 */
  function formatHistoryDate(value: string): string {
    return formatChinaTimestamp(value)
  }

  function summaryNumber(item: BacktestHistorySummary, key: string): number | null {
    const value = item.summary?.[key]
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }

  function summaryStrings(item: BacktestHistorySummary, key: string): string[] {
    const value = item.summary?.[key]
    if (!Array.isArray(value)) return []
    return value.filter((item): item is string => typeof item === 'string' && item.length > 0)
  }

  function summaryIndicator(item: BacktestHistorySummary): Record<string, unknown> | null {
    const value = item.summary?.top_indicator
    return value && typeof value === 'object' ? value as Record<string, unknown> : null
  }

  function indicatorNumber(item: BacktestHistorySummary, key: string): number | null {
    const value = summaryIndicator(item)?.[key]
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }

  function indicatorText(item: BacktestHistorySummary, key: string): string {
    const value = summaryIndicator(item)?.[key]
    return typeof value === 'string' && value ? value : ''
  }

  function historyRangeText(item: BacktestHistorySummary): string {
    const range = item.summary?.date_range
    if (!range || typeof range !== 'object') return '区间未知'
    const start = typeof (range as Record<string, unknown>).start === 'string'
      ? String((range as Record<string, unknown>).start)
      : ''
    const end = typeof (range as Record<string, unknown>).end === 'string'
      ? String((range as Record<string, unknown>).end)
      : ''
    if (!start && !end) return '区间未知'
    return `${start || '起点'} → ${end || '最新'}`
  }

  function historyUniverseText(item: BacktestHistorySummary): string {
    const universe = item.summary?.universe
    if (universe === 'sh') return '仅上海'
    if (universe === 'sz') return '仅深圳'
    if (universe === 'all') return '沪深全部'
    return '范围未知'
  }

  function historyDurationText(item: BacktestHistorySummary): string {
    return formatElapsedRounded(item.duration_seconds)
  }

  return {
    history,
    historyLoading,
    historyBusy,
    historyError,
    activeHistoryId,
    historyPage,
    historyPageCount,
    historyPageRows,
    loadHistory,
    loadHistoryDetail,
    removeHistory,
    formatHistoryDate,
    summaryNumber,
    summaryStrings,
    indicatorNumber,
    indicatorText,
    historyRangeText,
    historyUniverseText,
    historyDurationText,
  }
}
