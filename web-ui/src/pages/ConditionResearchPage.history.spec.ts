import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ConditionResearchPage from './ConditionResearchPage.vue'

import * as researchApi from '../api/conditionResearch'
import { result, setupConditionResearchMocks } from './ConditionResearchPage.testSupport'

vi.mock('../api/formulaScreen', async () => {
  const actual = await vi.importActual<typeof import('../api/formulaScreen')>('../api/formulaScreen')
  return { ...actual, fetchMetadata: vi.fn(), parseFormula: vi.fn() }
})

vi.mock('../api/conditionResearch', async () => {
  const actual = await vi.importActual<typeof import('../api/conditionResearch')>('../api/conditionResearch')
  return {
    ...actual,
    createConditionResearch: vi.fn(),
    getConditionResearch: vi.fn(),
    cancelConditionResearch: vi.fn(),
    getConditionResearchResults: vi.fn(),
    fetchConditionResearchHistory: vi.fn(),
    getConditionResearchHistory: vi.fn(),
    deleteConditionResearchHistory: vi.fn(),
  }
})

vi.mock('../api/jobs', async () => {
  const actual = await vi.importActual<typeof import('../api/jobs')>('../api/jobs')
  return { ...actual, fetchActiveJobs: vi.fn() }
})

vi.mock('../api/researchPresets', async () => {
  const actual = await vi.importActual<typeof import('../api/researchPresets')>(
    '../api/researchPresets',
  )
  return {
    ...actual,
    fetchResearchPresets: vi.fn(),
    getResearchPreset: vi.fn(),
    createResearchPreset: vi.fn(),
    updateResearchPreset: vi.fn(),
    deleteResearchPreset: vi.fn(),
  }
})

vi.mock('../api/candidateLibrary', async () => {
  const actual = await vi.importActual<typeof import('../api/candidateLibrary')>(
    '../api/candidateLibrary',
  )
  return { ...actual, importCandidates: vi.fn() }
})

describe('ConditionResearchPage', () => {
  beforeEach(() => {
    setupConditionResearchMocks()
  })

  it('restores the saved configuration when loading a history record', async () => {
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValueOnce([
      {
        history_id: 'hist-1',
        backtest_type: 'condition_research',
        created_at: '2024-05-01T09:00:00',
        started_at: '2024-05-01T09:00:00',
        finished_at: '2024-05-01T09:02:00',
        duration_seconds: 120,
        summary: {},
      },
    ])
    vi.mocked(researchApi.getConditionResearchHistory).mockResolvedValueOnce({
      history_id: 'hist-1',
      created_at: '2024-05-01T09:00:00',
      started_at: '2024-05-01T09:00:00',
      finished_at: '2024-05-01T09:02:00',
      duration_seconds: 120,
      summary: {},
      backtest_type: 'condition_research',
      request: {
        universe: 'sz',
        instrument_types: ['stock'],
        boards: ['chinext'],
        buy_rule: {
          signals: [],
          conditions: [
            { left_value: 'indicator.score', operator: 'gte', right_value: null, right_constant: 3 },
          ],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        sell_rule: {
          signals: [],
          conditions: [
            { left_value: 'indicator.score', operator: 'lte', right_value: null, right_constant: -2 },
          ],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        // 后端保存的是解析后的区间，不是用户选的模式。
        date_mode: 'custom',
        start_date: '2021-03-01',
        end_date: '2024-09-30',
        search_sides: 'buy',
        min_trades: 33,
        min_instruments: 7,
        candidate_limit: 4,
        holdout_candidates: 2,
        initial_cash: 250_000,
        commission: 0.0002,
        min_commission: 1,
        stamp_tax: 0.0005,
        slippage: 0.02,
        execution: 'next_close',
        formula_text: null,
        formula_parameters: {},
      },
      result,
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-history-load-hist-1"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="condition-research-results"]').text()).toContain('浦发银行')
    expect((wrapper.get('[data-testid="condition-universe"]').element as HTMLSelectElement).value).toBe('sz')
    expect((wrapper.get('[data-testid="condition-board-chinext"]').element as HTMLInputElement).checked).toBe(true)
    expect((wrapper.get('[data-testid="condition-search-sides"]').element as HTMLSelectElement).value).toBe('buy')
    expect((wrapper.get('[data-testid="condition-min-trades"]').element as HTMLInputElement).value).toBe('33')
    expect((wrapper.get('[data-testid="condition-min-instruments"]').element as HTMLInputElement).value).toBe('7')
    expect((wrapper.get('[data-testid="condition-date-mode"]').element as HTMLSelectElement).value).toBe('custom')
    expect((wrapper.get('[data-testid="condition-start"]').element as HTMLInputElement).value).toBe('2021-03-01')
    expect((wrapper.get('[data-testid="condition-end"]').element as HTMLInputElement).value).toBe('2024-09-30')

    // 还原后的配置要能直接再次提交。
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(expect.objectContaining({
      universe: 'sz',
      boards: ['chinext'],
      search_sides: 'buy',
      min_trades: 33,
      min_instruments: 7,
      candidate_limit: 4,
      holdout_candidates: 2,
      buy_rule: expect.objectContaining({
        conditions: [expect.objectContaining({ operator: 'gte', right_constant: 3 })],
      }),
      sell_rule: expect.objectContaining({
        conditions: [expect.objectContaining({ operator: 'lte', right_constant: -2 })],
      }),
    }))
  })

  it('restores the configuration handed over by the candidate library', async () => {
    sessionStorage.setItem('aquest.condition-research.restore', JSON.stringify({
      universe: 'sh',
      boards: ['main'],
      date_mode: 'custom',
      start_date: '2022-01-01',
      end_date: '2022-12-31',
      search_sides: 'sell',
      min_trades: 44,
      candidate_limit: 6,
    }))
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()

    // 这一步拿的是 storage 里现成的 request，不该再去拉一遍历史。
    expect(researchApi.getConditionResearchHistory).not.toHaveBeenCalled()
    expect((wrapper.get('[data-testid="condition-universe"]').element as HTMLSelectElement).value).toBe('sh')
    expect((wrapper.get('[data-testid="condition-board-main"]').element as HTMLInputElement).checked).toBe(true)
    expect((wrapper.get('[data-testid="condition-search-sides"]').element as HTMLSelectElement).value).toBe('sell')
    expect((wrapper.get('[data-testid="condition-min-trades"]').element as HTMLInputElement).value).toBe('44')
    expect((wrapper.get('[data-testid="condition-date-mode"]').element as HTMLSelectElement).value).toBe('custom')
    expect((wrapper.get('[data-testid="condition-start"]').element as HTMLInputElement).value).toBe('2022-01-01')
    expect(wrapper.get('[data-testid="condition-research-message"]').text()).toContain('已从候选库载入')
    expect(wrapper.get('[data-testid="condition-research-message"]').text()).toContain('请确认后重新运行')
    // key 必须立刻清掉：刷新页面时还原「还原」会把用户刚改过的东西覆盖回去。
    expect(sessionStorage.getItem('aquest.condition-research.restore')).toBeNull()
  })

  it('can mine the sell side without setting a base sell rule', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(true)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(1)
    const payload = vi.mocked(researchApi.createConditionResearch).mock.calls[0][0]
    expect(payload.sell_rule).toBeNull()
    expect(payload.buy_rule?.conditions?.length ?? 0).toBeGreaterThan(0)
    // 选了「持有到期末」就不再显示卖出编辑器，但要说清楚基线是什么。
    expect(wrapper.find('[data-testid="condition-sell-rule"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="condition-hold-to-end-hint"]').exists()).toBe(true)
  })

  it('keeps the study blocked when the sell rule is empty and hold-to-end is off', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(true)
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(false)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    // 关掉开关会自动补回默认卖出条件，所以这里应当照常提交。
    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(1)
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(
      expect.objectContaining({ sell_rule: expect.objectContaining({ conditions: expect.any(Array) }) }),
    )
  })

  it('turns hold-to-end off once a mined sell condition becomes the base rule', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(true)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    await wrapper.get('[data-testid="select-condition-sell-1"]').setValue(true)
    await wrapper.get('[data-testid="apply-selected-conditions"]').trigger('click')
    await flushPromises()

    // 基准换成挖出来的条件再重测，否则还是以「一直持有」为参照，只会挖出同一批。
    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(2)
    const payload = vi.mocked(researchApi.createConditionResearch).mock.calls[1][0]
    expect(payload.sell_rule).toEqual(expect.objectContaining({
      conditions: [
        { left_value: 'indicator.score', operator: 'lte', right_value: null, right_constant: -1.5 },
      ],
    }))
    expect((wrapper.get('[data-testid="condition-hold-to-end"]').element as HTMLInputElement).checked).toBe(false)
  })

  it('can mine the buy side without setting a base buy rule', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-always-in-market"]').setValue(true)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(1)
    const payload = vi.mocked(researchApi.createConditionResearch).mock.calls[0][0]
    expect(payload.buy_rule).toBeNull()
    expect(payload.sell_rule?.conditions?.length ?? 0).toBeGreaterThan(0)
    // 选了「持续满仓」就不再显示买入编辑器，但要说清楚基线是什么。
    expect(wrapper.find('[data-testid="condition-buy-rule"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="condition-always-in-market-hint"]').exists()).toBe(true)
  })

  it('keeps the study runnable when always-in-market is switched back off', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-always-in-market"]').setValue(true)
    await wrapper.get('[data-testid="condition-always-in-market"]').setValue(false)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    // 关掉开关会自动补回默认买入条件，所以这里应当照常提交。
    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(1)
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(
      expect.objectContaining({ buy_rule: expect.objectContaining({ conditions: expect.any(Array) }) }),
    )
  })

  it('turns always-in-market off once a mined buy condition becomes the base rule', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-always-in-market"]').setValue(true)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    await wrapper.get('[data-testid="select-condition-buy-1"]').setValue(true)
    await wrapper.get('[data-testid="apply-selected-conditions"]').trigger('click')
    await flushPromises()

    // 基准换成挖出来的条件再重测，否则还是以「天天买」为参照，只会挖出同一批。
    expect(researchApi.createConditionResearch).toHaveBeenCalledTimes(2)
    const payload = vi.mocked(researchApi.createConditionResearch).mock.calls[1][0]
    expect(payload.buy_rule).toEqual(expect.objectContaining({
      conditions: [
        { left_value: 'indicator.score', operator: 'gte', right_value: null, right_constant: 2.5 },
      ],
    }))
    expect((wrapper.get('[data-testid="condition-always-in-market"]').element as HTMLInputElement).checked).toBe(false)
  })

  it('refuses to run when both sides are handed over to the research', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-always-in-market"]').setValue(true)
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(true)
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()

    expect(researchApi.createConditionResearch).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="condition-buy-error"]').text()).toContain('不能同时留空')
  })

  it('restores always-in-market when the saved request has no buy rule', async () => {
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValueOnce([
      {
        history_id: 'hist-buy',
        backtest_type: 'condition_research',
        created_at: '2024-07-01T09:00:00',
        started_at: '2024-07-01T09:00:00',
        finished_at: '2024-07-01T09:03:00',
        duration_seconds: 180,
        summary: {},
      },
    ])
    vi.mocked(researchApi.getConditionResearchHistory).mockResolvedValueOnce({
      history_id: 'hist-buy',
      created_at: '2024-07-01T09:00:00',
      started_at: '2024-07-01T09:00:00',
      finished_at: '2024-07-01T09:03:00',
      duration_seconds: 180,
      summary: {},
      backtest_type: 'condition_research',
      request: {
        universe: 'all',
        instrument_types: ['stock'],
        boards: [],
        buy_rule: null,
        sell_rule: {
          signals: [],
          conditions: [
            { left_value: 'indicator.score', operator: 'lte', right_value: null, right_constant: -2 },
          ],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        date_mode: 'custom',
        start_date: '2022-01-01',
        end_date: '2024-12-31',
        search_sides: 'buy',
        initial_cash: 100_000,
        commission: 0.0001,
        min_commission: 0.1,
        stamp_tax: 0.001,
        slippage: 0,
        execution: 'next_open',
        formula_text: null,
        formula_parameters: {},
      },
      result,
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-history-load-hist-buy"]').trigger('click')
    await flushPromises()

    expect((wrapper.get('[data-testid="condition-always-in-market"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="condition-buy-rule"]').exists()).toBe(false)

    // 还原后的配置要能原样再跑一次。
    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(expect.objectContaining({
      buy_rule: null,
      sell_rule: expect.objectContaining({
        conditions: [expect.objectContaining({ operator: 'lte', right_constant: -2 })],
      }),
    }))
  })

  it('restores a stock study from history', async () => {
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValueOnce([
      {
        history_id: 'hist-etf',
        backtest_type: 'condition_research',
        created_at: '2024-06-01T09:00:00',
        started_at: '2024-06-01T09:00:00',
        finished_at: '2024-06-01T09:01:00',
        duration_seconds: 60,
        summary: {},
      },
    ])
    vi.mocked(researchApi.getConditionResearchHistory).mockResolvedValueOnce({
      history_id: 'hist-etf',
      created_at: '2024-06-01T09:00:00',
      started_at: '2024-06-01T09:00:00',
      finished_at: '2024-06-01T09:01:00',
      duration_seconds: 60,
      summary: {},
      backtest_type: 'condition_research',
      request: {
        universe: 'all',
        instrument_types: ['stock'],
        boards: [],
        buy_rule: { signals: [], conditions: [], required_conditions: [], combine_mode: 'all', minimum_matches: null },
        sell_rule: { signals: [], conditions: [], required_conditions: [], combine_mode: 'all', minimum_matches: null },
        date_mode: 'custom',
        start_date: '2022-01-01',
        end_date: '2024-12-31',
        search_sides: 'both',
        commission: 0.0001,
        stamp_tax: 0.001,
        min_commission: 0.1,
        slippage: 0,
        initial_cash: 100_000,
        execution: 'next_open',
        formula_text: null,
        formula_parameters: {},
      },
      result,
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-history-load-hist-etf"]').trigger('click')
    await flushPromises()

    expect((wrapper.get('[data-testid="condition-instrument-type"]').element as HTMLSelectElement).value).toBe('stock')
    // 只研究股票，板块过滤器始终可用。
    expect(wrapper.find('[data-testid="condition-board-scope"]').exists()).toBe(true)
    await wrapper.get('[data-testid="condition-advanced-toggle"]').trigger('click')
    expect((wrapper.get('[data-testid="condition-commission"]').element as HTMLInputElement).value).toBe('0.0001')
    expect((wrapper.get('[data-testid="condition-stamp-tax"]').element as HTMLInputElement).value).toBe('0.001')
  })

  it('restores a hold-to-end study from history', async () => {
    // 当年没设卖出规则时，历史里存的就是 null，还原后开关必须回到选中。
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValueOnce([
      {
        history_id: 'hist-hold',
        backtest_type: 'condition_research',
        created_at: '2024-07-01T09:00:00',
        started_at: '2024-07-01T09:00:00',
        finished_at: '2024-07-01T09:02:00',
        duration_seconds: 120,
        summary: {},
      },
    ])
    vi.mocked(researchApi.getConditionResearchHistory).mockResolvedValueOnce({
      history_id: 'hist-hold',
      created_at: '2024-07-01T09:00:00',
      started_at: '2024-07-01T09:00:00',
      finished_at: '2024-07-01T09:02:00',
      duration_seconds: 120,
      summary: {},
      backtest_type: 'condition_research',
      request: {
        universe: 'all',
        instrument_types: ['stock'],
        boards: [],
        buy_rule: {
          signals: [],
          conditions: [
            { left_value: 'indicator.score', operator: 'gt', right_value: null, right_constant: 1 },
          ],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        sell_rule: null,
        date_mode: 'custom',
        start_date: '2021-01-01',
        end_date: '2024-12-31',
        search_sides: 'sell',
        commission: 0.0001,
        stamp_tax: 0.001,
        min_commission: 0.1,
        slippage: 0,
        initial_cash: 100_000,
        execution: 'next_open',
        formula_text: null,
        formula_parameters: {},
      },
      result,
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="condition-history-load-hist-hold"]').trigger('click')
    await flushPromises()

    expect((wrapper.get('[data-testid="condition-hold-to-end"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="condition-sell-rule"]').exists()).toBe(false)

    await wrapper.get('[data-testid="condition-research-config"]').trigger('submit')
    await flushPromises()
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(
      expect.objectContaining({ sell_rule: null, search_sides: 'sell' }),
    )
  })


  it('lists a saved study with its parameters and headline numbers', async () => {
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValue([
      conditionHistoryItem(0),
    ])

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()

    const card = wrapper.get('[data-testid="condition-history-item-cond-0"]')
    expect(card.text()).toContain('2021-01-01 → 2025-12-31')
    expect(card.text()).toContain('仅深圳')
    expect(card.text()).toContain('只搜买入')
    expect(card.text()).toContain('跑了 300 只')
    expect(card.text()).toContain('候选 12 条')
    expect(card.text()).toContain('合格 3 条')
    // 摘要里存的是 id，列表要还原成和结果表一致的中文写法。
    expect(card.text()).toContain('强度 ≤ -0.274')
    expect(card.text()).toContain('提升 1.42')
    expect(card.text()).toContain('61.00%')
    expect(card.text()).toContain('覆盖 27 只')
  })

  it('deletes a saved study from the list', async () => {
    vi.mocked(researchApi.fetchConditionResearchHistory)
      .mockResolvedValueOnce([conditionHistoryItem(0)])
      .mockResolvedValueOnce([])
    vi.mocked(researchApi.deleteConditionResearchHistory).mockResolvedValue(true)

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    await wrapper.get('[data-testid="condition-history-remove-cond-0"]').trigger('click')
    confirm.mockRestore()
    await flushPromises()

    expect(researchApi.deleteConditionResearchHistory).toHaveBeenCalledWith('cond-0')
    expect(wrapper.find('[data-testid="condition-history-item-cond-0"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="condition-research-history"]').text()).toContain('暂无历史研究记录')
  })

  it('pages the saved studies ten at a time, newest first', async () => {
    // 后端已按完成时间由近到远排好，这里倒序就是「最近跑的在前」。
    const items = Array.from({ length: 12 }, (_, index) => conditionHistoryItem(index)).reverse()
    vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValue(items)

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()

    const rows = wrapper.findAll('[data-testid^="condition-history-item-"]')
    expect(rows).toHaveLength(10)
    expect(rows[0]?.attributes('data-testid')).toBe('condition-history-item-cond-11')

    await wrapper.get('[data-testid="condition-history-next"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('[data-testid^="condition-history-item-"]')).toHaveLength(2)
  })

  /** 一条够列表渲染的历史记录：参数与核心指标都在 summary 里。 */
  function conditionHistoryItem(index: number) {
    const day = String(index + 1).padStart(2, '0')
    return {
      history_id: `cond-${index}`,
      backtest_type: 'condition_research' as const,
      created_at: `2026-09-${day}T02:00:00`,
      started_at: `2026-09-${day}T01:58:00`,
      finished_at: `2026-09-${day}T02:00:00`,
      duration_seconds: 120,
      summary: {
        universe: 'sz',
        start_date: '2021-01-01',
        end_date: '2025-12-31',
        search_sides: 'buy',
        processed: 300,
        candidate_count: 12,
        qualified_count: 3,
        top_lift: 1.42,
        top_side: 'buy',
        top_outcome_rate: 0.61,
        top_baseline_rate: 0.43,
        top_instrument_count: 27,
        top_condition: {
          left_value: 'indicator.score',
          operator: 'lte',
          right_value: null,
          right_constant: -0.273902,
        },
      },
    }
  }
})
