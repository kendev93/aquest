import { computed, reactive, ref, watch, type ComputedRef, type Ref } from 'vue'

import { describeError } from '../api/client'
import { parseFormula } from '../api/formulaScreen'
import type {
  BacktestExecution,
  ConditionResearchPayload,
  CustomFormulaMetadata,
  DateRangeMode,
  FormulaScreenMetadata,
  InstrumentBoard,
  InstrumentType,
  RankOrder,
  RuleGroupPayload,
  ValueDefinition,
} from '../types'

/** 空白买卖规则。 */
export function emptyRule(): RuleGroupPayload {
  return { signals: [], conditions: [], required_conditions: [], combine_mode: 'all', minimum_matches: null }
}

export interface ConditionResearchFormValues {

    universe: 'all' | 'sh' | 'sz'
    instrumentType: InstrumentType
    boards: InstrumentBoard[]
    buyRule: RuleGroupPayload
    sellRule: RuleGroupPayload
    formulaText: string
    formulaParameters: Record<string, number>
    dateMode: DateRangeMode
    startDate: string
    endDate: string
    searchSides: ConditionResearchPayload['search_sides']
    minTrades: number
    minInstruments: number
    candidateLimit: number
    duplicateCorrelation: number
    holdoutCandidates: number
    walkForwardWindows: number
    significancePermutations: number
    initialCash: number
    commission: number
    minCommission: number
    stampTax: number
    slippage: number
    execution: BacktestExecution
}

export interface ConditionResearchFormState {
  metadata: Ref<FormulaScreenMetadata | null>
  customMetadata: Ref<CustomFormulaMetadata | null>
  parsedFormulaText: Ref<string>
  mode: Ref<'preset' | 'custom'>
  form: ConditionResearchFormValues
  errors: Ref<Record<string, string>>
  message: Ref<string>
  saving: Ref<boolean>
  customParseLoading: Ref<boolean>
  customParseError: Ref<string>
  showAdvanced: Ref<boolean>
  rankingValue: Ref<string>
  rankingOrder: Ref<RankOrder>
  rankingTopN: Ref<number>
  holdToEnd: Ref<boolean>
  alwaysInMarket: Ref<boolean>
  restoring: Ref<boolean>
  availableValues: ComputedRef<ValueDefinition[]>
  noBidirectionalValue: ComputedRef<boolean>
  priceScaleOutputs: ComputedRef<ValueDefinition[]>
  resetRules: () => void
  setHoldToEnd: (next: boolean) => void
  setAlwaysInMarket: (next: boolean) => void
  toggleBoard: (board: InstrumentBoard) => void
  setBuyRule: (rule: RuleGroupPayload) => void
  setSellRule: (rule: RuleGroupPayload) => void
  setMode: (next: 'preset' | 'custom') => void
  parseCustomFormula: () => Promise<void>
  validate: () => Record<string, string>
  buildPayload: () => ConditionResearchPayload
}

/** 条件研究表单：证券范围、规则、公式解析与提交校验。 */
export function useConditionResearchForm(): ConditionResearchFormState {
  const metadata = ref<FormulaScreenMetadata | null>(null)
  const customMetadata = ref<CustomFormulaMetadata | null>(null)
  const parsedFormulaText = ref('')
  let pendingFormulaText = ''
  let parseSequence = 0
  const mode = ref<'preset' | 'custom'>('preset')
  const form = reactive({
    universe: 'all' as 'all' | 'sh' | 'sz',
    instrumentType: 'stock' as InstrumentType,
    boards: [] as InstrumentBoard[],
    buyRule: emptyRule(),
    sellRule: emptyRule(),
    formulaText: '',
    formulaParameters: {} as Record<string, number>,
    dateMode: 'recent5' as DateRangeMode,
    startDate: '',
    endDate: '',
    searchSides: 'both' as ConditionResearchPayload['search_sides'],
    minTrades: 20,
    minInstruments: 5,
    candidateLimit: 5,
    // 同义条件合并门槛：0.6 会合并同一指标相邻分位的阈值（实测相关性 0.61~0.67），
    // 相隔一个分位的（0.41）保留为独立候选。
    duplicateCorrelation: 0.6,
    holdoutCandidates: 1,
    walkForwardWindows: 1,
    // 0 = 不做检验。默认 200 次：20 次时名义 5% 的门槛实测误报 11.7%，
    // 200 次回落到 3.3%（后端默认值已同步为 200，前端不能把它覆盖回 20）。
    significancePermutations: 200,
    initialCash: 100_000,
    commission: 0.0001,
    minCommission: 0.1,
    stampTax: 0.001,
    slippage: 0,
    execution: 'next_open' as BacktestExecution,
  })
  const errors = ref<Record<string, string>>({})
  const message = ref('')
  // loading 由 useConditionResearchJob 持有（任务执行期间为真）。
  const saving = ref(false)
  const customParseLoading = ref(false)
  const customParseError = ref('')
  const showAdvanced = ref(false)
  // 排序规则：研究不建组合，但结论要落到组合回测的「候选池 + 有限槽位」模型上。
  const rankingValue = ref('')
  const rankingOrder = ref<RankOrder>('desc')
  const rankingTopN = ref(5)
  // 「持有到期末」：不设基础卖出条件，让研究以「一直持有」为基准去搜索卖点。
  const holdToEnd = ref(false)
  // 「持续满仓」：持有到期末的对偶。不设基础买入条件，让研究以「天天买」为基准去搜索买点。
  const alwaysInMarket = ref(false)
  // 正在把历史记录回填进表单：此时不要让它触发的 watch 改写费用或板块。
  const restoring = ref(false)

  const availableValues = computed<ValueDefinition[]>(() => (
    mode.value === 'custom'
      ? customMetadata.value?.values ?? []
      : metadata.value?.indicators.flatMap((indicator) => indicator.values ?? []) ?? []
  ))

  // A bare `> 0` / `< 0` pair is only meaningful for an output that crosses zero.
  // Most catalog outputs are one-sided (indicator_one.wash is 0 or positive), and
  // the previous default of `availableValues[0] < 0` could never fire at all.
  const BIDIRECTIONAL_PREFERENCE = [
    'technical.macd_histogram',
    'technical.macd',
    'technical.macd_signal',
  ]

  function defaultSellOperand(): ValueDefinition | undefined {
    const values = availableValues.value
    for (const id of BIDIRECTIONAL_PREFERENCE) {
      const preferred = values.find((value) => value.id === id)
      if (preferred) return preferred
    }
    return values.find((value) => value.bidirectional === true)
  }

  const noBidirectionalValue = computed(() => availableValues.value.length > 0 && !defaultSellOperand())

  // 自定义公式里保持价格量纲的输出会被后端排除在挖掘特征之外，这里同步说明。
  const priceScaleOutputs = computed(() => (
    mode.value === 'custom'
      ? (customMetadata.value?.values ?? []).filter((value) => value.price_scale === true)
      : []
  ))

  function condition(
    leftValue: string,
    operator: 'gt' | 'lt' | 'gte' | 'lte',
  ): RuleGroupPayload['conditions'][number] {
    return { left_value: leftValue, operator, right_value: null, right_constant: 0 }
  }

  function initialRule(side: 'buy' | 'sell'): RuleGroupPayload {
    const bidirectional = defaultSellOperand()
    const fallback = availableValues.value[0]?.id ?? ''
    const operand = bidirectional?.id ?? fallback
    if (!operand) return emptyRule()
    if (bidirectional) {
      // Zero-centred operand: buy above zero, sell below zero, both reachable.
      return { ...emptyRule(), conditions: [condition(operand, side === 'buy' ? 'gt' : 'lt')] }
    }
    // One-sided operand: a strict mirror is unsatisfiable, so sell uses the
    // complementary operator to keep both sides able to produce trades.
    return { ...emptyRule(), conditions: [condition(operand, side === 'buy' ? 'gt' : 'lte')] }
  }

  function resetRules(): void {
    form.buyRule = initialRule('buy')
    form.sellRule = initialRule('sell')
    holdToEnd.value = false
    alwaysInMarket.value = false
  }

  function setHoldToEnd(next: boolean): void {
    holdToEnd.value = next
    // 关掉开关后必须有卖出条件可填，否则提交会被拦下来；回到默认写法最省事。
    if (!next && !form.sellRule.conditions.length && !form.sellRule.required_conditions?.length) form.sellRule = initialRule('sell')
  }

  function setAlwaysInMarket(next: boolean): void {
    alwaysInMarket.value = next
    // 同理：关掉开关后买入条件不能是空的。
    if (!next && !form.buyRule.conditions.length && !form.buyRule.required_conditions?.length) form.buyRule = initialRule('buy')
  }

  function toggleBoard(board: InstrumentBoard): void {
    form.boards = form.boards.includes(board)
      ? form.boards.filter((value) => value !== board)
      : [...form.boards, board]
  }

  function setBuyRule(rule: RuleGroupPayload): void {
    form.buyRule = { ...rule, signals: [] }
  }

  function setSellRule(rule: RuleGroupPayload): void {
    form.sellRule = { ...rule, signals: [] }
  }

  function setMode(next: 'preset' | 'custom'): void {
    if (mode.value === next) return
    mode.value = next
    parseSequence += 1
    pendingFormulaText = ''
    customParseLoading.value = false
    customMetadata.value = null
    customParseError.value = ''
    if (next === 'preset') {
      parsedFormulaText.value = ''
      resetRules()
    } else {
      form.buyRule = emptyRule()
      form.sellRule = emptyRule()
    }
  }

  async function parseCustomFormula(): Promise<void> {
    customParseError.value = ''
    const text = form.formulaText.trim()
    const request = ++parseSequence
    pendingFormulaText = text
    if (!text) {
      customParseLoading.value = false
      customParseError.value = '请输入通达信公式后再解析。'
      return
    }
    const isCurrent = () => request === parseSequence
      && form.formulaText.trim() === text && mode.value === 'custom'
    customParseLoading.value = true
    try {
      const parsed = await parseFormula(text)
      if (!isCurrent()) return
      const sameFormula = parsedFormulaText.value === text && customMetadata.value !== null
      customMetadata.value = parsed
      parsedFormulaText.value = text
      form.formulaParameters = Object.fromEntries(
        parsed.parameters.map((parameter) => [
          parameter.name,
          form.formulaParameters[parameter.name] ?? parameter.default,
        ]),
      )
      if (!sameFormula) {
        form.buyRule = initialRule('buy')
        form.sellRule = initialRule('sell')
      }
      if (rankingValue.value && !parsed.values?.some((value) => value.id === rankingValue.value)) {
        rankingValue.value = ''
      }
      errors.value = {}
    } catch (error) {
      if (!isCurrent()) return
      customMetadata.value = null
      parsedFormulaText.value = ''
      customParseError.value = describeError(error, { fallback: '公式解析失败，请检查语法。' })
    } finally {
      if (request === parseSequence) {
        pendingFormulaText = ''
        customParseLoading.value = false
      }
    }
  }

  watch(() => form.formulaText.trim(), (text) => {
    if (mode.value !== 'custom' || text === parsedFormulaText.value
      || (customParseLoading.value && text === pendingFormulaText)) return
    if (customMetadata.value === null && !customParseLoading.value) return
    parseSequence += 1
    pendingFormulaText = ''
    customParseLoading.value = false
    customMetadata.value = null
    parsedFormulaText.value = ''
    customParseError.value = '公式已修改，请重新解析。'
  })

  function validate(): Record<string, string> {
    const next: Record<string, string> = {}
    if (!alwaysInMarket.value && !form.buyRule.conditions.length && !form.buyRule.required_conditions?.length) {
      next.buyRule = '请至少设置一个买入指标条件，或勾选「持续满仓」。'
    }
    if (!holdToEnd.value && !form.sellRule.conditions.length && !form.sellRule.required_conditions?.length) {
      next.sellRule = '请至少设置一个卖出指标条件，或勾选「持有到期末」。'
    }
    if (alwaysInMarket.value && holdToEnd.value) {
      next.buyRule = '买入和卖出不能同时留空，至少要保留一侧条件作为研究基准。'
    }
    if (mode.value === 'custom') {
      if (!form.formulaText.trim()) next.formulaText = '请输入自定义公式。'
      else if (!customMetadata.value || parsedFormulaText.value !== form.formulaText.trim()) {
        next.formulaText = '请先解析当前公式。'
      }
      else if (!availableValues.value.length) next.formulaText = '公式需要包含至少一个数值输出供条件挖掘。'
    }
    if (form.dateMode === 'custom') {
      if (!form.startDate) next.startDate = '请选择开始日期。'
      if (!form.endDate) next.endDate = '请选择结束日期。'
      if (form.startDate && form.endDate
        && Date.parse(form.endDate) - Date.parse(form.startDate) < 2 * 86400000) {
        next.dateRange = '研究区间至少需要 3 天，结束日期必须晚于开始日期。'
      }
    }
    if (!Number.isInteger(form.minTrades) || form.minTrades < 1) next.minTrades = '最少交易数必须是正整数。'
    if (!Number.isInteger(form.minInstruments) || form.minInstruments < 1) next.minInstruments = '覆盖股票数必须是正整数。'
    if (!Number.isInteger(form.candidateLimit) || form.candidateLimit < 1 || form.candidateLimit > 10) {
      next.candidateLimit = '候选条件数量必须在 1 到 10 之间。'
    }
    if (!Number.isFinite(form.duplicateCorrelation) || form.duplicateCorrelation < 0.5 || form.duplicateCorrelation > 1) {
      next.duplicateCorrelation = '同义条件合并门槛必须在 0.5 到 1 之间。'
    }
    if (!Number.isInteger(form.holdoutCandidates) || form.holdoutCandidates < 1 || form.holdoutCandidates > 3) {
      next.holdoutCandidates = '最终留出候选数必须在 1 到 3 之间。'
    }
    if (!Number.isInteger(form.walkForwardWindows) || form.walkForwardWindows < 1 || form.walkForwardWindows > 5) {
      next.walkForwardWindows = '滚动复验窗口数必须在 1 到 5 之间。'
    }
    if (
      !Number.isInteger(form.significancePermutations)
      || form.significancePermutations < 0
      || form.significancePermutations > 500
    ) {
      next.significancePermutations = '噪声门槛检验次数必须在 0 到 500 之间（0 表示不检验）。'
    }
    return next
  }

  function buildPayload(): ConditionResearchPayload {
    return {
      universe: form.universe,
      instrument_types: [form.instrumentType] as ConditionResearchPayload['instrument_types'],
      ...(form.boards.length ? { boards: [...form.boards] as ConditionResearchPayload['boards'] } : {}),
      // null 表示「不设基础买入条件」，后端据此按持续满仓处理。
      buy_rule: alwaysInMarket.value ? null : form.buyRule,
      // null 表示「不设基础卖出条件」，后端据此按持有到期末处理。
      sell_rule: holdToEnd.value ? null : form.sellRule,
      formula_text: mode.value === 'custom' ? form.formulaText.trim() : null,
      formula_parameters: mode.value === 'custom' ? { ...form.formulaParameters } : {},
      date_mode: form.dateMode,
      ...(form.dateMode === 'custom'
        ? { start_date: form.startDate, end_date: form.endDate }
        : {}),
      search_sides: form.searchSides,
      initial_cash: form.initialCash,
      commission: form.commission,
      min_commission: form.minCommission,
      stamp_tax: form.stampTax,
      slippage: form.slippage,
      execution: form.execution,
      min_trades: form.minTrades,
      min_instruments: form.minInstruments,
      candidate_limit: form.candidateLimit,
      duplicate_correlation: form.duplicateCorrelation,
      holdout_candidates: form.holdoutCandidates,
      walk_forward_windows: form.walkForwardWindows,
      significance_permutations: form.significancePermutations,
      ranking_value: rankingValue.value || null,
      rank_order: rankingOrder.value,
      ranking_top_n: rankingTopN.value,
    }
  }

  return {
    metadata,
    customMetadata,
    parsedFormulaText,
    mode,
    form,
    errors,
    message,
    saving,
    customParseLoading,
    customParseError,
    showAdvanced,
    rankingValue,
    rankingOrder,
    rankingTopN,
    holdToEnd,
    alwaysInMarket,
    restoring,
    availableValues,
    noBidirectionalValue,
    priceScaleOutputs,
    resetRules,
    setHoldToEnd,
    setAlwaysInMarket,
    toggleBoard,
    setBuyRule,
    setSellRule,
    setMode,
    parseCustomFormula,
    validate,
    buildPayload,
  }
}
