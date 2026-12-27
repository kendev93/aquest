import { nextTick, type Ref } from 'vue'

import type { CustomFormulaMetadata, InstrumentBoard, InstrumentType, RankOrder } from '../types'
import { STOCK_BOARD_OPTIONS } from '../utils/conditionResearch'
import { parseStoredRuleGroup } from '../utils/formulaScreen'
import type { ConditionResearchFormValues } from './useConditionResearchForm'

interface ConditionResearchRestoreOptions {
  form: ConditionResearchFormValues
  mode: Ref<'preset' | 'custom'>
  customMetadata: Ref<CustomFormulaMetadata | null>
  parsedFormulaText: Ref<string>
  errors: Ref<Record<string, string>>
  customParseError: Ref<string>
  restoring: Ref<boolean>
  rankingValue: Ref<string>
  rankingOrder: Ref<RankOrder>
  rankingTopN: Ref<number>
  holdToEnd: Ref<boolean>
  alwaysInMarket: Ref<boolean>
  parseCustomFormula: () => Promise<void>
  setBuyRule: (rule: ConditionResearchFormValues['buyRule']) => void
  setSellRule: (rule: ConditionResearchFormValues['sellRule']) => void
}

/** 把历史记录里保存的请求回填进条件研究表单。 */
export function useConditionResearchRestore(options: ConditionResearchRestoreOptions) {
  const {
    form,
    mode,
    customMetadata,
    parsedFormulaText,
    errors,
    customParseError,
    restoring,
    rankingValue,
    rankingOrder,
    rankingTopN,
    holdToEnd,
    alwaysInMarket,
    parseCustomFormula,
    setBuyRule,
    setSellRule,
  } = options

  function finiteNumber(value: unknown, fallback: number): number {
    return typeof value === 'number' && Number.isFinite(value) ? value : fallback
  }

  function storedBoards(value: unknown): InstrumentBoard[] {
    if (!Array.isArray(value)) return []
    const allowed = new Set<string>(STOCK_BOARD_OPTIONS.map((option) => option.key))
    return value.filter(
      (item): item is InstrumentBoard => typeof item === 'string' && allowed.has(item),
    )
  }

  /**
   * 把历史记录里保存的请求回填进表单。
   *
   * 后端存的是解析后的请求：日期已经是具体区间，所以这里还原的就是"当时真正跑的
   * 那套配置"，而不是用户填的原始模式。回填期间置位 ``restoring``，避免证券范围
   * 的 watch 顺手改写费用和板块。
   */
  async function applyStoredRequest(raw: unknown): Promise<void> {
    if (!raw || typeof raw !== 'object') return
    const request = raw as Record<string, unknown>
    restoring.value = true
    try {
      const types = Array.isArray(request.instrument_types) ? request.instrument_types : []
      const type = types.find(
        (item): item is InstrumentType => item === 'stock',
      )
      if (type) form.instrumentType = type
      if (request.universe === 'all' || request.universe === 'sh' || request.universe === 'sz') {
        form.universe = request.universe
      }
      form.boards = storedBoards(request.boards)

      const start = typeof request.start_date === 'string' ? request.start_date : ''
      const end = typeof request.end_date === 'string' ? request.end_date : ''
      if (start && end) {
        form.dateMode = 'custom'
        form.startDate = start
        form.endDate = end
      } else if (
        request.date_mode === 'recent5'
        || request.date_mode === 'full'
        || request.date_mode === 'custom'
      ) {
        form.dateMode = request.date_mode
        form.startDate = ''
        form.endDate = ''
      }

      if (
        request.search_sides === 'buy'
        || request.search_sides === 'sell'
        || request.search_sides === 'both'
      ) {
        form.searchSides = request.search_sides
      }
      form.minTrades = finiteNumber(request.min_trades, form.minTrades)
      form.minInstruments = finiteNumber(request.min_instruments, form.minInstruments)
      form.candidateLimit = finiteNumber(request.candidate_limit, form.candidateLimit)
      form.duplicateCorrelation = finiteNumber(
        request.duplicate_correlation,
        form.duplicateCorrelation,
      )
      form.holdoutCandidates = finiteNumber(request.holdout_candidates, form.holdoutCandidates)
      form.walkForwardWindows = finiteNumber(
        request.walk_forward_windows,
        form.walkForwardWindows,
      )
      form.significancePermutations = finiteNumber(
        request.significance_permutations,
        form.significancePermutations,
      )
      // 排序规则：存的时候是 null 表示「当年没指定」，别把它变成一个空字符串。
      rankingValue.value = typeof request.ranking_value === 'string' ? request.ranking_value : ''
      rankingOrder.value = request.rank_order === 'asc' ? 'asc' : 'desc'
      rankingTopN.value = finiteNumber(request.ranking_top_n, rankingTopN.value)
      form.initialCash = finiteNumber(request.initial_cash, form.initialCash)
      form.commission = finiteNumber(request.commission, form.commission)
      form.minCommission = finiteNumber(request.min_commission, form.minCommission)
      form.stampTax = finiteNumber(request.stamp_tax, form.stampTax)
      form.slippage = finiteNumber(request.slippage, form.slippage)
      if (request.execution === 'next_open' || request.execution === 'next_close') {
        form.execution = request.execution
      }

      const formulaText = typeof request.formula_text === 'string' ? request.formula_text.trim() : ''
      if (formulaText) {
        form.formulaText = formulaText
        if (mode.value !== 'custom') {
          mode.value = 'custom'
          customMetadata.value = null
          customParseError.value = ''
        }
        // 解析成功后公式输出才会进 availableValues，规则才能还原出可读标签。
        await parseCustomFormula()
        const parameters = request.formula_parameters
        if (parameters && typeof parameters === 'object') {
          for (const [name, value] of Object.entries(parameters as Record<string, unknown>)) {
            if (typeof value === 'number' && Number.isFinite(value)) {
              form.formulaParameters[name] = value
            }
          }
        }
      } else if (mode.value !== 'preset') {
        mode.value = 'preset'
        customMetadata.value = null
        parsedFormulaText.value = ''
      }

      // 规则放在最后：解析公式会把规则重置成默认值。
      // 历史里 buy_rule / sell_rule 为 null 就表示当年用的是「持续满仓」/「持有到期末」。
      const buyRule = parseStoredRuleGroup(request.buy_rule)
      alwaysInMarket.value = request.buy_rule === null
      if (buyRule) {
        setBuyRule(buyRule)
        alwaysInMarket.value = false
      }
      const sellRule = parseStoredRuleGroup(request.sell_rule)
      holdToEnd.value = request.sell_rule === null
      if (sellRule) {
        setSellRule(sellRule)
        holdToEnd.value = false
      }
      errors.value = {}
    } finally {
      // watch 是 pre-flush，同步赋值结束后才跑，所以等一个 tick 再解除屏蔽。
      await nextTick()
      restoring.value = false
    }
  }

  return { applyStoredRequest }
}
