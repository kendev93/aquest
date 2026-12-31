import { ref, type Ref } from 'vue'

import {
  deleteConditionResearchHistory,
  fetchConditionResearchHistory,
  getConditionResearchHistory,
} from '../api/conditionResearch'
import type {
  ConditionResearchReport,
  RankOrder,
  RuleGroupPayload,
} from '../types'
import { CONDITION_RESEARCH_RESTORE_KEY } from '../utils/handoffKeys'
import { consumeSwingPlan } from '../utils/swingHandoff'
import type { ResearchHistorySummary } from '../utils/conditionResearch'

interface ConditionResearchFormState {
  buyRule: RuleGroupPayload
  sellRule: RuleGroupPayload
}

interface ConditionResearchHistoryOptions {
  form: ConditionResearchFormState
  history: Ref<ResearchHistorySummary[]>
  historyLoading: Ref<boolean>
  canRestore?: () => boolean
  signal?: AbortSignal
  report: Ref<ConditionResearchReport | null>
  selectedStockView: Ref<string>
  activeHistoryId: Ref<string>
  message: Ref<string>
  alwaysInMarket: Ref<boolean>
  holdToEnd: Ref<boolean>
  rankingValue: Ref<string>
  rankingOrder: Ref<RankOrder>
  clearCandidateSelection: () => void
  applyStoredRequest: (raw: unknown) => Promise<void>
  apiMessage: (error: unknown) => string
}

export function useConditionResearchHistory(options: ConditionResearchHistoryOptions) {
  const {
    form,
    history,
    historyLoading,
    report,
    selectedStockView,
    activeHistoryId,
    message,
    alwaysInMarket,
    holdToEnd,
    rankingValue,
    rankingOrder,
    clearCandidateSelection,
    applyStoredRequest,
    apiMessage,
  } = options

  const historyError = ref('')
  const historyActionBusy = ref(false)
  let listRequest = 0

  async function loadHistory(): Promise<void> {
    const request = ++listRequest
    historyLoading.value = true
    historyError.value = ''
    try {
      const items = await fetchConditionResearchHistory() as ResearchHistorySummary[]
      if (request === listRequest && !options.signal?.aborted) history.value = items
    } catch (error) {
      if (request === listRequest && !options.signal?.aborted) historyError.value = apiMessage(error)
    } finally {
      if (request === listRequest) historyLoading.value = false
    }
  }

  async function restoreFromCandidateLibrary(): Promise<void> {
    const stored = sessionStorage.getItem(CONDITION_RESEARCH_RESTORE_KEY)
    if (!stored) return
    try {
      await applyStoredRequest(JSON.parse(stored) as unknown)
      message.value = '已从候选库载入来源研究的配置，请确认后重新运行。'
    } catch {
      message.value = '候选库传来的研究配置无法解析，已忽略。'
    } finally {
      sessionStorage.removeItem(CONDITION_RESEARCH_RESTORE_KEY)
    }
  }

  async function loadHistoryDetail(historyId: string): Promise<void> {
    if (!historyId || historyActionBusy.value || options.canRestore?.() === false) return
    historyActionBusy.value = true
    try {
      const saved = await getConditionResearchHistory(historyId)
      if (options.signal?.aborted || options.canRestore?.() === false) return
      await applyStoredRequest(saved.request)
      if (options.signal?.aborted) return
      report.value = saved.result
      selectedStockView.value = 'baseline:full'
      clearCandidateSelection()
      activeHistoryId.value = historyId
      message.value = '已加载历史买卖条件研究，并还原当时的研究配置。'
    } catch (error) {
      if (!options.signal?.aborted) message.value = apiMessage(error)
    } finally {
      historyActionBusy.value = false
    }
  }

  /**
   * 删除一条历史。
   *
   * 页面上的结果刻意保留：删的是存档，不是这次已经算出来的结论。把结果一起
   * 清空会让人以为点错了，还得重新加载一遍才看得见。
   */
  async function removeHistory(historyId: string): Promise<void> {
    if (historyActionBusy.value || options.canRestore?.() === false
      || !window.confirm('删除这条历史研究记录？')) return
    historyActionBusy.value = true
    try {
      const deleted = await deleteConditionResearchHistory(historyId)
      if (!deleted) {
        message.value = '这条历史记录不存在，或已经删掉了。'
        await loadHistory()
        return
      }
      if (activeHistoryId.value === historyId) activeHistoryId.value = ''
      await loadHistory()
      message.value = '历史记录已删除；页面上的结果保持不变，可以直接另存或继续调整。'
    } catch (error) {
      if (!options.signal?.aborted) message.value = apiMessage(error)
    } finally {
      historyActionBusy.value = false
    }
  }

  /**
   * 从波段研究页带过来的结论：只把买卖规则和排序建议落到表单里，
   * 阈值本身不算数 —— 本页会在训练/验证/留出三段上重新搜索。
   */
  function applySwingPlan(): void {
    const plan = consumeSwingPlan()
    if (!plan) return
    if (plan.buy_rule) {
      form.buyRule = plan.buy_rule
      alwaysInMarket.value = false
    }
    if (plan.sell_rule) {
      form.sellRule = plan.sell_rule
      holdToEnd.value = false
    }
    if (plan.ranking) {
      rankingValue.value = plan.ranking.value
      rankingOrder.value = plan.ranking.order
    }
    message.value =
      '已带入波段研究的结论。阈值只是起点，研究会在自己的三段数据上重新搜索；' +
      '排序建议同样以本页按实际收益率的评估为准。'
  }

  /**
   * 进入页面时要跑的一次性交接，候选库「载入复测」先走：它还原的是一次完整研究的
   * 配置，要压在波段计划之上。
   *
   * App.vue 用 KeepAlive 缓存页面实例，站内链接又是软导航：从别处跳过来时页面不会
   * 重建，onMounted 不跑，只有 onActivated 会触发。交接放在任何一边都会漏一半，
   * 所以两处都要接得住。
   */
  async function consumeHandoffs(): Promise<void> {
    if (historyActionBusy.value || options.canRestore?.() === false) return
    historyActionBusy.value = true
    try {
      await restoreFromCandidateLibrary()
      if (!options.signal?.aborted) applySwingPlan()
    } finally {
      historyActionBusy.value = false
    }
  }

  return {
    historyError,
    historyActionBusy,
    loadHistory,
    restoreFromCandidateLibrary,
    loadHistoryDetail,
    removeHistory,
    applySwingPlan,
    consumeHandoffs,
  }
}
