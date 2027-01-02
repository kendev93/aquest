import { beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

import { parseFormula } from '../api/formulaScreen'
import type {
  CustomFormulaMetadata,
  FormulaScreenMetadata,
  RuleGroupPayload,
  ValueDefinition,
} from '../types'
import { emptyRule, useConditionResearchForm } from './useConditionResearchForm'

vi.mock('../api/formulaScreen', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/formulaScreen')>()
  return { ...actual, parseFormula: vi.fn() }
})

const value = (over: Partial<ValueDefinition>): ValueDefinition => ({
  id: 'indicator.one',
  name: '指标',
  ...over,
}) as ValueDefinition

const conditionRule = (): RuleGroupPayload => ({
  ...emptyRule(),
  conditions: [{ left_value: 'indicator.one', operator: 'gt', right_value: null, right_constant: 0 }],
})

const metadataWith = (values: ValueDefinition[]): FormulaScreenMetadata => ({
  indicators: [{ values }],
}) as unknown as FormulaScreenMetadata

const customMetadataWith = (values: ValueDefinition[], parameters = [{ name: 'p1', default: 5 }]): CustomFormulaMetadata => ({
  values,
  parameters,
}) as unknown as CustomFormulaMetadata

describe('useConditionResearchForm', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
  })

  it('initialises default rules from available values and toggles boards and rule setters', () => {
    const form = useConditionResearchForm()
    form.metadata.value = metadataWith([value({ id: 'indicator.one' })])
    form.resetRules()

    expect(form.form.buyRule.conditions[0]).toMatchObject({ left_value: 'indicator.one', operator: 'gt' })
    expect(form.form.sellRule.conditions[0]).toMatchObject({ left_value: 'indicator.one', operator: 'lte' })
    expect(form.noBidirectionalValue.value).toBe(true)

    form.metadata.value = metadataWith([value({ id: 'technical.macd', bidirectional: true })])
    form.resetRules()
    expect(form.form.sellRule.conditions[0]).toMatchObject({ left_value: 'technical.macd', operator: 'lt' })
    expect(form.noBidirectionalValue.value).toBe(false)

    form.toggleBoard('main')
    form.toggleBoard('chinext')
    form.toggleBoard('main')
    expect(form.form.boards).toEqual(['chinext'])

    form.setBuyRule({ ...conditionRule(), signals: ['s1'] as unknown as RuleGroupPayload['signals'] })
    form.setSellRule({ ...conditionRule(), signals: ['s2'] as unknown as RuleGroupPayload['signals'] })
    expect(form.form.buyRule.conditions).toHaveLength(1)
    expect(form.form.buyRule.signals).toEqual([])
    expect(form.form.sellRule.signals).toEqual([])
  })

  it('restores the matching rule when leaving hold-to-end or always-in-market', () => {
    const form = useConditionResearchForm()
    form.metadata.value = metadataWith([value({ id: 'indicator.one' })])

    form.setHoldToEnd(true)
    form.form.sellRule = emptyRule()
    form.setHoldToEnd(false)
    expect(form.form.sellRule.conditions).toHaveLength(1)

    form.setAlwaysInMarket(true)
    form.form.buyRule = emptyRule()
    form.setAlwaysInMarket(false)
    expect(form.form.buyRule.conditions).toHaveLength(1)
  })

  it('switches modes and resets formula metadata safely', () => {
    const form = useConditionResearchForm()
    form.metadata.value = metadataWith([value({ id: 'indicator.one' })])
    form.resetRules()

    form.setMode('custom')
    expect(form.mode.value).toBe('custom')
    expect(form.form.buyRule).toEqual(emptyRule())
    expect(form.form.sellRule).toEqual(emptyRule())
    expect(form.availableValues.value).toEqual([])

    form.customMetadata.value = customMetadataWith([
      value({ id: 'v1', price_scale: true }),
      value({ id: 'v2' }),
    ])
    expect(form.availableValues.value.map((item) => item.id)).toEqual(['v1', 'v2'])
    expect(form.priceScaleOutputs.value.map((item) => item.id)).toEqual(['v1'])

    form.setMode('custom')
    form.setMode('preset')
    expect(form.mode.value).toBe('preset')
    expect(form.form.buyRule.conditions).toHaveLength(1)
    expect(form.parsedFormulaText.value).toBe('')
    expect(form.customMetadata.value).toBeNull()
  })

  it('validates required rules, formula state, dates and numeric limits', () => {
    const form = useConditionResearchForm()

    expect(form.validate()).toMatchObject({ buyRule: expect.any(String), sellRule: expect.any(String) })

    form.setAlwaysInMarket(true)
    form.setHoldToEnd(true)
    expect(form.validate().buyRule).toContain('买入和卖出不能同时留空')

    form.setAlwaysInMarket(false)
    form.setHoldToEnd(false)
    form.form.buyRule = conditionRule()
    form.form.sellRule = conditionRule()

    form.setMode('custom')
    expect(form.validate().formulaText).toBe('请输入自定义公式。')
    form.form.formulaText = 'CLOSE > OPEN'
    expect(form.validate().formulaText).toBe('请先解析当前公式。')
    form.customMetadata.value = customMetadataWith([])
    form.parsedFormulaText.value = 'CLOSE > OPEN'
    expect(form.validate().formulaText).toContain('至少一个数值输出')

    form.setMode('preset')
    form.form.buyRule = conditionRule()
    form.form.sellRule = conditionRule()
    form.form.dateMode = 'custom'
    expect(form.validate()).toMatchObject({ startDate: expect.any(String), endDate: expect.any(String) })
    form.form.startDate = '2027-01-01'
    form.form.endDate = '2027-01-02'
    expect(form.validate().dateRange).toContain('至少需要 3 天')

    form.form.endDate = '2027-02-01'
    Object.assign(form.form, {
      minTrades: 0,
      minInstruments: 0,
      candidateLimit: 11,
      duplicateCorrelation: 0.4,
      holdoutCandidates: 4,
      walkForwardWindows: 6,
      significancePermutations: 501,
    })
    expect(form.validate()).toMatchObject({
      minTrades: expect.any(String),
      minInstruments: expect.any(String),
      candidateLimit: expect.any(String),
      duplicateCorrelation: expect.any(String),
      holdoutCandidates: expect.any(String),
      walkForwardWindows: expect.any(String),
      significancePermutations: expect.any(String),
    })
  })

  it('parses custom formulas, keeps matching rules and clears rankings removed by the new formula', async () => {
    const form = useConditionResearchForm()
    form.setMode('custom')
    form.form.formulaText = '  CLOSE > OPEN  '
    form.form.formulaParameters = { p1: 3 }
    form.rankingValue.value = 'removed'
    vi.mocked(parseFormula).mockResolvedValue(customMetadataWith(
      [value({ id: 'signal.one' })],
      [{ name: 'p1', default: 5 }, { name: 'p2', default: 7 }],
    ))

    await form.parseCustomFormula()

    expect(parseFormula).toHaveBeenCalledWith('CLOSE > OPEN')
    expect(form.parsedFormulaText.value).toBe('CLOSE > OPEN')
    expect(form.form.formulaParameters).toEqual({ p1: 3, p2: 7 })
    expect(form.rankingValue.value).toBe('')
    expect(form.form.buyRule.conditions).toHaveLength(1)

    form.form.buyRule = conditionRule()
    form.customMetadata.value = customMetadataWith([value({ id: 'signal.one' }), value({ id: 'signal.two' })])
    vi.mocked(parseFormula).mockResolvedValue(customMetadataWith(
      [value({ id: 'signal.one' }), value({ id: 'signal.two' })],
      [{ name: 'p1', default: 5 }],
    ))
    await form.parseCustomFormula()
    expect(form.form.buyRule.conditions[0]?.left_value).toBe('indicator.one')
  })

  it('reports formula parse errors, ignores stale responses and invalidates edited formulas', async () => {
    const form = useConditionResearchForm()
    form.setMode('custom')
    await form.parseCustomFormula()
    expect(form.customParseError.value).toContain('请输入通达信公式')

    form.form.formulaText = 'CLOSE > OPEN'
    vi.mocked(parseFormula).mockRejectedValueOnce(new Error('语法错误'))
    await form.parseCustomFormula()
    expect(form.customParseError.value).toContain('公式解析失败')
    expect(form.customMetadata.value).toBeNull()

    let resolveParse: (value: CustomFormulaMetadata) => void = () => {}
    vi.mocked(parseFormula).mockReturnValueOnce(new Promise((resolve) => { resolveParse = resolve }))
    const pending = form.parseCustomFormula()
    expect(form.customParseLoading.value).toBe(true)
    form.setMode('preset')
    resolveParse(customMetadataWith([value({ id: 'late' })]))
    await pending
    expect(form.customMetadata.value).toBeNull()
    expect(form.customParseLoading.value).toBe(false)

    form.setMode('custom')
    form.form.formulaText = 'CLOSE > OPEN'
    vi.mocked(parseFormula).mockResolvedValueOnce(customMetadataWith([value({ id: 'parsed' })]))
    await form.parseCustomFormula()
    form.form.formulaText = 'CLOSE > MA(CLOSE, 5)'
    await nextTick()
    expect(form.customParseError.value).toBe('公式已修改，请重新解析。')
    expect(form.customMetadata.value).toBeNull()
    expect(form.parsedFormulaText.value).toBe('')
  })

  it('builds preset and custom payloads with optional dates and null base rules', async () => {
    const form = useConditionResearchForm()
    form.form.buyRule = conditionRule()
    form.form.sellRule = conditionRule()

    expect(form.buildPayload()).toMatchObject({
      universe: 'all',
      instrument_types: ['stock'],
      buy_rule: form.form.buyRule,
      sell_rule: form.form.sellRule,
      formula_text: null,
      formula_parameters: {},
      date_mode: 'recent5',
      ranking_value: null,
      rank_order: 'desc',
      ranking_top_n: 5,
    })

    form.setMode('custom')
    form.form.formulaText = ' CLOSE > OPEN '
    form.form.formulaParameters = { p1: 4 }
    form.customMetadata.value = customMetadataWith([value({ id: 'v1' })])
    form.parsedFormulaText.value = 'CLOSE > OPEN'
    form.form.dateMode = 'custom'
    form.form.startDate = '2027-01-01'
    form.form.endDate = '2027-02-01'
    form.toggleBoard('main')
    form.setAlwaysInMarket(true)
    form.setHoldToEnd(true)

    const payload = form.buildPayload()
    expect(payload).toMatchObject({
      boards: ['main'],
      buy_rule: null,
      sell_rule: null,
      formula_text: 'CLOSE > OPEN',
      formula_parameters: { p1: 4 },
      date_mode: 'custom',
      start_date: '2027-01-01',
      end_date: '2027-02-01',
    })
  })
})
