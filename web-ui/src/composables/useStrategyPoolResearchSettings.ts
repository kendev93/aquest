import { computed, onMounted, onUnmounted, ref, watch, type Ref } from 'vue'

import {
  fetchResearchSettings,
  fetchStrategyPoolResearchEstimate,
  saveResearchSettings,
  type StrategyPoolBoard,
  type StrategyPoolJobRequest,
} from '../api/strategyPool'
import type { StrategyPoolResearchEstimate } from '../types'
import { formatChinaTimestamp } from '../utils/time'

// 研究范围即时保存到后端。过滤 ST 还会阻止信号和模拟盘新开仓，
// 下次提交任务自动带上。默认三板块全开、不过滤 ST——与未保存偏好时的行为一致。
export const BOARD_OPTIONS: { id: StrategyPoolBoard; label: string }[] = [
  { id: 'main', label: '主板' },
  { id: 'chinext', label: '创业板' },
  { id: 'star', label: '科创板' },
]

interface StrategyPoolResearchSettingsOptions {
  isBusy: Ref<boolean>
  errorMessage: Ref<string>
  describeError: (error: unknown) => string
}

/** 策略池研究参数、板块范围偏好与增量工作量预估。 */
export function useStrategyPoolResearchSettings(options: StrategyPoolResearchSettingsOptions) {
  const { isBusy, errorMessage, describeError } = options

  const riskTrials = ref<1_000 | 2_000 | 3_000>(3_000)
  // 最长持仓交易日数（≈ 天数×7/5 的自然日）。20 交易日 ≈ 30 自然日。
  const maxHoldDays = ref<number>(20)
  const researchBoards = ref<StrategyPoolBoard[]>(['main', 'chinext', 'star'])
  const excludeSt = ref(false)
  // 默认只刷当前目标；勾选后同时刷新年化与夏普两套信号（耗时约翻倍）。
  const refreshBothObjectives = ref(false)
  // 点「增量更新策略池」之前的工作量预估：不点按钮也该知道这一轮要跑多少只。
  const researchEstimate = ref<StrategyPoolResearchEstimate | null>(null)
  const researchEstimatePending = ref(false)
  // 第一次任务历史回来之前不许预估：那时还不知道有没有任务在跑，而预扫描要读整张池表。
  const researchEstimateArmed = ref(false)
  // 连续改参数会并行发几次预估；参数已经变了，晚到的旧响应不能覆盖新结果。
  let researchEstimateSequence = 0

  async function loadResearchSettings(): Promise<void> {
    try {
      const settings = await fetchResearchSettings()
      const boards = settings.boards.filter((id) => BOARD_OPTIONS.some((option) => option.id === id))
      researchBoards.value = boards.length ? boards : BOARD_OPTIONS.map((option) => option.id)
      excludeSt.value = settings.exclude_st
    } catch {
      // 偏好读不到就用默认值，不打断页面初始化。
    }
  }

  async function persistResearchSettings(): Promise<void> {
    try {
      await saveResearchSettings({ boards: [...researchBoards.value], exclude_st: excludeSt.value })
    } catch (error) {
      errorMessage.value = describeError(error)
    }
  }

  function toggleBoard(id: StrategyPoolBoard): void {
    const next = researchBoards.value.includes(id)
      ? researchBoards.value.filter((item) => item !== id)
      : [...researchBoards.value, id]
    if (!next.length) {
      errorMessage.value = '至少要保留一个板块。'
      return
    }
    errorMessage.value = ''
    researchBoards.value = next
    void persistResearchSettings()
  }

  function toggleExcludeSt(): void {
    excludeSt.value = !excludeSt.value
    void persistResearchSettings()
  }

  /**
   * 全市场任务的参数。预估和点击共用这一个构造器：分两处写就会漂移，
   * 而页面上那个数字正是用户决定「现在就点」还是「等会儿再点」的依据。
   */
  function fullJobPayload(rebuild: boolean): StrategyPoolJobRequest {
    return {
      mode: 'full',
      rebuild,
      risk_trials: riskTrials.value,
      max_hold_days: maxHoldDays.value || null,
      boards: [...researchBoards.value],
      exclude_st: excludeSt.value,
    }
  }

  async function refreshResearchEstimate(): Promise<void> {
    // 有任务在跑时队列已经在动了，进度条上有实时数；这时预估反而会说谎。
    if (isBusy.value) return
    const sequence = ++researchEstimateSequence
    researchEstimatePending.value = true
    try {
      const next = await fetchStrategyPoolResearchEstimate(fullJobPayload(false))
      if (sequence === researchEstimateSequence) researchEstimate.value = next
    } catch {
      // 预估失败就留白，不拿上一次的数字冒充现在的状态。
      if (sequence === researchEstimateSequence) researchEstimate.value = null
    } finally {
      if (sequence === researchEstimateSequence) researchEstimatePending.value = false
    }
  }

  const researchEstimateText = computed(() => {
    if (researchEstimatePending.value) return '统计中…'
    const estimate = researchEstimate.value
    if (!estimate) return ''
    if (!estimate.universe_symbols) return '当前研究范围里没有可研究的标的'
    // 排期只报最早的那一天：各标的回来的日子不同，但用户只需要知道哪天之前点了也一样。
    const scheduled = estimate.deferred_symbols ?? 0
    const schedule = scheduled > 0
      ? ` · ${scheduled} 只样本不足已排期（最早 ${estimate.next_eligible_date ?? '待定'}）`
      : ''
    if (estimate.pending_symbols === 0) {
      return `没有待更新：${estimate.reusable_symbols} 只可直接复用${schedule}`
    }
    return `待重算 ${estimate.pending_symbols} 只 · 可复用 ${estimate.reusable_symbols} 只${schedule}`
  })
  const researchEstimateTitle = computed(() => {
    const estimate = researchEstimate.value
    if (!estimate) return '按当前研究范围与参数预估下一次「增量更新策略池」的工作量'
    const scheduled = estimate.deferred_symbols ?? 0
    const schedule = scheduled > 0
      ? `另有 ${scheduled} 只历史样本不足不进队列：上市历史未满两年的排到`
        + `「上市首日 + 730 天」（自身 268 根预热 + 244 根研究样本）、`
        + `其余每 30 天重查一次，最早 ${estimate.next_eligible_date ?? '待定'} 自动回来，不需要手动重跑。`
      : ''
    return '按当前研究范围与参数，下次「增量更新策略池」真正要逐只研究的标的数：'
      + '研究口径指纹没变、结果没欠账的直接复用，弱策略到期与上线后衰减的仍会重跑；'
      + '重研没有选出候选或新候选明显变差时保留旧策略。'
      + schedule
      + `标的范围 ${estimate.universe_symbols} 只，数据截至 ${estimate.data_end ?? '未知'}。`
  })

  let estimateDay = formatChinaTimestamp(new Date().toISOString()).slice(0, 10)
  let estimateDayTimer: number | null = null

  onMounted(() => {
    estimateDayTimer = window.setInterval(() => {
      const today = formatChinaTimestamp(new Date().toISOString()).slice(0, 10)
      if (today === estimateDay) return
      estimateDay = today
      if (researchEstimateArmed.value) void refreshResearchEstimate()
    }, 60_000)
  })
  onUnmounted(() => {
    if (estimateDayTimer !== null) window.clearInterval(estimateDayTimer)
  })
  watch(
    [riskTrials, maxHoldDays, researchBoards, excludeSt, isBusy],
    () => {
      if (researchEstimateArmed.value) void refreshResearchEstimate()
    },
  )

  return {
    BOARD_OPTIONS,
    riskTrials,
    maxHoldDays,
    researchBoards,
    excludeSt,
    refreshBothObjectives,
    researchEstimate,
    researchEstimatePending,
    researchEstimateArmed,
    loadResearchSettings,
    toggleBoard,
    toggleExcludeSt,
    fullJobPayload,
    refreshResearchEstimate,
    researchEstimateText,
    researchEstimateTitle,
  }
}
