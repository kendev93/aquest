import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import {
  createStockGroup,
  deleteStockGroup,
  fetchStockGroupPerformance,
  fetchStockGroups,
  fetchStockGroupsSummary,
  getStockGroup,
  removeStockGroupMembers,
  renameStockGroup,
} from '../api/stockGroups'
import type {
  ResultsMeta,
  ScreenFormState,
  ScreenResult,
  StockGroup,
  StockGroupPerformance,
  StockGroupsSummary,
  StockGroupSummary,
  ValueDefinition,
} from '../types'
import { savePortfolioBacktestHandoff } from '../utils/portfolioBacktestHandoff'
import { useFormulaScreenStockGroups } from './useFormulaScreenStockGroups'

vi.mock('../api/stockGroups', () => ({
  createStockGroup: vi.fn(),
  deleteStockGroup: vi.fn(),
  fetchStockGroups: vi.fn(),
  fetchStockGroupsSummary: vi.fn(),
  fetchStockGroupPerformance: vi.fn(),
  getStockGroup: vi.fn(),
  removeStockGroupMembers: vi.fn(),
  renameStockGroup: vi.fn(),
}))

vi.mock('../utils/formulaScreen', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../utils/formulaScreen')>()
  return {
    ...actual,
    buildScanPayload: vi.fn(() => ({ built: true })),
    describeScreenForm: vi.fn(() => '筛选条件摘要'),
  }
})

vi.mock('../utils/screenPresets', () => ({
  researchToFormState: vi.fn(() => ({ state: { mode: 'preset' } })),
}))

vi.mock('../utils/portfolioBacktestHandoff', () => ({
  savePortfolioBacktestHandoff: vi.fn(() => true),
}))

const result = (market: string, code: string, signalDate: string): ScreenResult => ({
  market,
  code,
  name: `${code}名称`,
  signal_date: signalDate,
}) as unknown as ScreenResult

const summary = (id: string, name = `组${id}`): StockGroupSummary => ({
  group_id: id,
  name,
  item_count: 1,
  created_at: '2027-01-01T16:00:00+00:00',
}) as unknown as StockGroupSummary

const performance = (id: string): StockGroupPerformance => ({
  group_id: id,
  group_curve: { totals: [1, 1.05] },
  market_curve: { totals: [1, 1.02] },
}) as unknown as StockGroupPerformance

const members = (id: string): StockGroup => ({
  group_id: id,
  name: `组${id}`,
  items: [{ market: 'sh', code: '600000', name: '浦发银行' }],
}) as unknown as StockGroup

function setup() {
  const results = ref<ScreenResult[]>([
    result('SH', '600000', '2027-01-02'),
    result('SZ', '000001', '2027-01-03'),
  ])
  const resultMeta = ref<ResultsMeta | null>(null)
  const availableValues = ref<ValueDefinition[]>([])
  const metadata = ref(null)
  const customMetadata = ref(null)
  const parsedFormulaText = ref('')
  const form = {
    mode: 'preset',
    formulaText: '',
    formulaParameters: {},
  } as unknown as ScreenFormState
  const apiMessage = vi.fn((error: unknown, context: string) => (
    `${context}: ${error instanceof Error ? error.message : '失败'}`
  ))
  const showMessage = vi.fn()
  const groups = useFormulaScreenStockGroups({
    results,
    resultKey: (item) => `${item.market}:${item.code}`,
    form,
    availableValues,
    metadata,
    customMetadata,
    resultMeta,
    parsedFormulaText,
    displayedRankingOrder: () => 'desc',
    apiMessage,
    showMessage,
  })
  return { groups, results, resultMeta, form, parsedFormulaText, availableValues, apiMessage, showMessage }
}

describe('useFormulaScreenStockGroups', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(fetchStockGroups).mockResolvedValue([summary('g1')])
    vi.mocked(fetchStockGroupsSummary).mockResolvedValue({ labels: {}, groups: [] } as unknown as StockGroupsSummary)
    vi.mocked(fetchStockGroupPerformance).mockResolvedValue(performance('g1'))
    vi.mocked(getStockGroup).mockResolvedValue(members('g1'))
    vi.mocked(createStockGroup).mockResolvedValue(members('new-group'))
    vi.mocked(deleteStockGroup).mockResolvedValue(true)
    vi.mocked(renameStockGroup).mockResolvedValue(members('g1'))
    vi.mocked(removeStockGroupMembers).mockResolvedValue(members('g1'))
    vi.mocked(savePortfolioBacktestHandoff).mockReturnValue(true)
  })

  it('limits visible groups, toggles expansion and tracks selected results', () => {
    const { groups } = setup()
    groups.stockGroups.value = Array.from({ length: 25 }, (_, index) => summary(`g${index}`))
    expect(groups.visibleGroups.value).toHaveLength(20)
    expect(groups.VISIBLE_GROUP_LIMIT).toBe(20)

    groups.showAllGroups.value = true
    expect(groups.visibleGroups.value).toHaveLength(25)

    const [first, second] = groups.stockGroups.value
    groups.toggleResultPick({ market: 'SH', code: '600000' } as ScreenResult, true)
    groups.toggleResultPick({ market: 'SZ', code: '000001' } as ScreenResult, true)
    expect(groups.selectedResultCount.value).toBe(2)
    expect(groups.selectedResultKeys.size).toBe(2)
    groups.toggleResultPick({ market: 'SH', code: '600000' } as ScreenResult, false)
    expect(groups.selectedResultCount.value).toBe(1)
    expect(first).toBeTruthy()
    expect(second).toBeTruthy()
  })

  it('formats folded stats, group dates and detail helpers', () => {
    const { groups } = setup()
    expect(groups.foldedStats(summary('g1'))).toEqual([])
    expect(groups.detailList(summary('g1'))).toEqual([])
    expect(groups.memberList(summary('g1'))).toEqual([])
    expect(groups.chartList(summary('g1'))).toEqual([])
    expect(groups.groupDay('2027-01-01T16:00:00+00:00')).toBe('2027-01-02')
    expect(groups.toneClass(1)).toBe('tone-up')
    expect(groups.toneClass(-1)).toBe('tone-down')
    expect(groups.toneClass(0)).toBe('')
    expect(groups.toneClass(null)).toBe('')
    expect(groups.formatPoints(0.0123)).toBe('+1.23 个百分点')
    expect(groups.formatPoints(-0.01)).toBe('-1.00 个百分点')
    expect(groups.formatPoints(Number.NaN)).toBe('—')
  })

  it('refreshes group lists and summaries and degrades gracefully on errors', async () => {
    const { groups } = setup()
    vi.mocked(fetchStockGroupsSummary).mockResolvedValueOnce({
      labels: { '20': '近 1 月' },
      groups: [{
        group_id: 'g1',
        windows: [{ window: 20, group_return: 0.03, excess_return: 0.01, trading_days: 20, complete: true }],
      }],
    } as unknown as StockGroupsSummary)

    await groups.refreshStockGroups()
    await groups.refreshGroupSummaries()
    expect(groups.stockGroups.value.map((item) => item.group_id)).toEqual(['g1'])
    expect(groups.foldedStats(summary('g1'))).toEqual([
      { label: '近 1 月', value: 0.03, excess: 0.01, trading_days: 20, complete: true },
    ])

    vi.mocked(fetchStockGroups).mockRejectedValueOnce(new Error('列表失败'))
    vi.mocked(fetchStockGroupsSummary).mockRejectedValueOnce(new Error('摘要失败'))
    await groups.refreshStockGroups()
    await groups.refreshGroupSummaries()
    expect(groups.foldedStats(summary('g1'))).toEqual([])
  })

  it('saves selected rows as a stock group and loads its performance', async () => {
    const { groups, results, resultMeta, availableValues } = setup()
    await groups.saveResultsAsGroup(false)
    expect(groups.groupError.value).toBe('请先勾选要保存的标的。')
    const originalResults = results.value
    results.value = []
    await groups.saveResultsAsGroup(true)
    expect(groups.groupError.value).toBe('还没有扫描结果可以保存。')
    results.value = originalResults
    expect(createStockGroup).not.toHaveBeenCalled()

    groups.toggleResultPick(result('SH', '600000', '2027-01-02'), true)
    groups.groupName.value = ' 我的分组 '
    groups.showAllGroups.value = false
    resultMeta.value = null
    availableValues.value = []
    vi.mocked(createStockGroup).mockResolvedValueOnce(members('created'))
    vi.mocked(fetchStockGroups).mockResolvedValue([summary('created')])
    vi.mocked(getStockGroup).mockResolvedValue(members('created'))
    vi.mocked(fetchStockGroupPerformance).mockResolvedValue(performance('created'))

    await groups.saveResultsAsGroup(false)

    expect(createStockGroup).toHaveBeenCalledWith(expect.objectContaining({
      name: '我的分组',
      source: 'screen',
      items: [{ market: 'SH', code: '600000', name: '600000名称' }],
      criteria: { summary: '筛选条件摘要', payload: { built: true } },
    }))
    expect(groups.expandedGroupIds.has('created')).toBe(true)
    expect(groups.groupBusy.value).toBe(false)
    expect(groups.detailList(summary('created'))).toHaveLength(1)
  })

  it('uses the saved research snapshot and reports save failures', async () => {
    const { groups, results, resultMeta, form, parsedFormulaText } = setup()
    form.mode = 'custom'
    form.formulaText = 'CLOSE > OPEN'
    form.formulaParameters = { p1: 2 }
    parsedFormulaText.value = 'CLOSE > OPEN'
    resultMeta.value = {
      settings: { formula_text: 'CLOSE > OPEN', selected_signals: [] },
      ranking_value: 'r1',
      rank_order: 'asc',
    } as unknown as ResultsMeta
    results.value = [result('SH', '600000', '2027-01-02')]

    await groups.saveResultsAsGroup(true)
    expect(createStockGroup).toHaveBeenCalledWith(expect.objectContaining({
      name: expect.stringMatching(/选股结果$/),
      criteria: expect.objectContaining({
        payload: { formula_text: 'CLOSE > OPEN', selected_signals: [] },
      }),
    }))

    vi.mocked(createStockGroup).mockRejectedValueOnce(new Error('保存超时'))
    await groups.saveResultsAsGroup(true)
    expect(groups.groupError.value).toBe('保存失败: 保存超时')
  })

  it('hands off selected and full screen results to portfolio backtest', () => {
    const { groups, results, resultMeta, form, parsedFormulaText, showMessage } = setup()
    groups.toggleResultPick(result('SH', '600000', '2027-01-02'), true)
    form.mode = 'custom'
    form.formulaText = 'CLOSE > OPEN'
    form.formulaParameters = { p1: 1 }
    parsedFormulaText.value = 'CLOSE > OPEN'
    resultMeta.value = { ranking_value: 'r1', rank_order: 'asc' } as unknown as ResultsMeta

    groups.handoffScreenResults(true)
    expect(savePortfolioBacktestHandoff).toHaveBeenLastCalledWith(expect.objectContaining({
      kind: 'stock-pool',
      source: 'formula-screen',
      source_label: '公式选股勾选结果（1 只）',
      codes: ['SH:600000'],
      ranking_value: 'r1',
      rank_order: 'asc',
      mode: 'custom',
      formula_text: 'CLOSE > OPEN',
      formula_parameters: { p1: 1 },
      signal_date: '2027-01-02',
    }))

    groups.handoffScreenResults(false)
    expect(savePortfolioBacktestHandoff).toHaveBeenLastCalledWith(expect.objectContaining({
      source_label: '公式选股整批结果（2 只）',
      codes: ['SH:600000', 'SZ:000001'],
      signal_date: null,
    }))

    results.value = []
    groups.selectedResultKeys.clear()
    groups.handoffScreenResults(true)
    expect(showMessage).toHaveBeenCalledWith('这组没有可回测的标的。', true)

    results.value = [result('SH', '600000', '2027-01-02')]
    vi.mocked(savePortfolioBacktestHandoff).mockReturnValueOnce(false)
    groups.handoffScreenResults(false)
    expect(showMessage).toHaveBeenCalledWith('浏览器暂时无法保存这次跨页配置，请检查隐私模式或存储权限。', true)
  })

  it('hands off an existing stock group, caching members and tolerating errors', async () => {
    const { groups, apiMessage } = setup()
    const group = { ...summary('g1', '核心'), criteria: { payload: { ranking_value: ' r1 ', rank_order: 'asc' } } } as unknown as StockGroupSummary

    await groups.handoffStockGroup(group)
    expect(getStockGroup).toHaveBeenCalledWith('g1')
    expect(savePortfolioBacktestHandoff).toHaveBeenCalledWith(expect.objectContaining({
      source_label: '股票组「核心」',
      codes: ['SH:600000'],
      ranking_value: 'r1',
      rank_order: 'asc',
    }))
    expect(groups.handoffGroupId.value).toBe('')
    expect(groups.memberList(group)).toHaveLength(1)

    await groups.handoffStockGroup(group)
    expect(getStockGroup).toHaveBeenCalledTimes(1)

    vi.mocked(getStockGroup).mockRejectedValueOnce(new Error('读取超时'))
    await groups.handoffStockGroup(summary('g2', '失败组'))
    expect(groups.groupError.value).toBe('读取股票组失败: 读取超时')
    expect(apiMessage).toHaveBeenCalled()
  })

  it('expands and collapses groups, loading performance only once', async () => {
    const { groups } = setup()
    const group = summary('g1')

    await groups.toggleGroup(group)
    expect(groups.expandedGroupIds.has('g1')).toBe(true)
    expect(groups.detailList(group)).toHaveLength(1)
    expect(groups.chartList(group)[0]).toBeTruthy()

    await groups.toggleGroup(group)
    expect(groups.expandedGroupIds.has('g1')).toBe(false)

    vi.mocked(fetchStockGroupPerformance).mockClear()
    await groups.toggleGroup(group)
    expect(fetchStockGroupPerformance).not.toHaveBeenCalled()

    vi.mocked(fetchStockGroupPerformance).mockRejectedValueOnce(new Error('扫描失败'))
    await groups.toggleGroup(summary('g2'))
    expect(groups.groupError.value).toBe('表现读取失败: 扫描失败')
    expect(groups.loadingGroupId.value).toBe('')
  })

  it('renames groups, removes members and deletes groups with confirmation', async () => {
    const { groups } = setup()
    const group = summary('g1', '核心')
    await groups.toggleGroup(group)

    const prompt = vi.spyOn(window, 'prompt').mockReturnValue(' 新核心 ')
    await groups.renameGroup(group)
    expect(renameStockGroup).toHaveBeenCalledWith('g1', '新核心')
    expect(groups.memberList(group)[0]?.name).toBe('新核心')
    expect(groups.groupBusy.value).toBe(false)

    prompt.mockReturnValueOnce('核心')
    await groups.renameGroup(group)
    prompt.mockReturnValueOnce(' ')
    await groups.renameGroup(group)
    expect(renameStockGroup).toHaveBeenCalledTimes(1)

    vi.mocked(renameStockGroup).mockRejectedValueOnce(new Error('冲突'))
    prompt.mockReturnValueOnce('重复名')
    await groups.renameGroup(group)
    expect(groups.groupError.value).toBe('改名失败: 冲突')

    await groups.removeGroupMember(group, { market: 'SH', code: '600000', name: '浦发银行' } as never)
    expect(removeStockGroupMembers).toHaveBeenCalledWith('g1', [{ market: 'SH', code: '600000' }])
    expect(fetchStockGroupsSummary).toHaveBeenCalled()

    vi.mocked(removeStockGroupMembers).mockRejectedValueOnce(new Error('移除失败'))
    await groups.removeGroupMember(group, { market: 'SH', code: '600000', name: '浦发银行' } as never)
    expect(groups.groupError.value).toBe('移除失败: 移除失败')

    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await groups.deleteGroup(group)
    expect(deleteStockGroup).not.toHaveBeenCalled()

    confirm.mockReturnValue(true)
    await groups.deleteGroup(group)
    expect(deleteStockGroup).toHaveBeenCalledWith('g1')
    expect(groups.expandedGroupIds.has('g1')).toBe(false)
    expect(groups.detailList(group)).toHaveLength(0)

    vi.mocked(deleteStockGroup).mockRejectedValueOnce(new Error('删除失败'))
    await groups.deleteGroup(group)
    expect(groups.groupError.value).toBe('删除失败: 删除失败')
    confirm.mockRestore()
    prompt.mockRestore()
  })
})
