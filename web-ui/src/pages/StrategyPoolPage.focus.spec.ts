import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'

import type { StrategyPoolHolding } from '../types'
import StrategyPoolPage from './StrategyPoolPage.vue'
import { ApiError } from '../api/client'
import {
  buySignal,
  entryWithQuality,
  setupPoolPageMocks,
  signalFor,
} from './StrategyPoolPage.testSupport'

vi.mock('../api/strategyPool', () => ({
  addStrategyPoolFocus: vi.fn(),
  fetchFocusGroups: vi.fn(),
  createFocusGroup: vi.fn(),
  renameFocusGroup: vi.fn(),
  deleteFocusGroup: vi.fn(),
  setFocusMembership: vi.fn(),
  cancelStrategyPoolJob: vi.fn(),
  clearStrategyPoolOverride: vi.fn(),
  createStrategyPoolJob: vi.fn(),
  fetchResearchSettings: vi.fn(),
  fetchPoolSignalDays: vi.fn(),
  fetchStrategyPoolEntries: vi.fn(),
  fetchStrategyPoolFocus: vi.fn(),
  fetchStrategyPoolJobs: vi.fn(),
  fetchStrategyPoolResearchEstimate: vi.fn(),
  fetchStrategyPoolJobStats: vi.fn(),
  getStrategyPoolJob: vi.fn(),
  removeStrategyPoolFocus: vi.fn(),
  saveResearchSettings: vi.fn(),
  saveStrategyPoolOverride: vi.fn(),
}))

vi.mock('../api/marketData', () => ({ fetchStoreStatus: vi.fn() }))

enableAutoUnmount(afterEach)

beforeEach(() => {
  setupPoolPageMocks()
})

describe('StrategyPoolPage 特别关注分组', () => {
  describe('特别关注分组', () => {
    it('selects multiple groups and shows the active group only', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const groups = [
        { id: 'default', name: '默认分组', items: [] },
        { id: 'banks', name: '银行', items: [] },
      ]
      vi.mocked(api.fetchFocusGroups).mockResolvedValue(groups)
      vi.mocked(api.setFocusMembership).mockImplementation(async (item, ids) =>
        groups.map((group) => ({ ...group, items: ids.includes(group.id) ? [item] : [] })),
      )
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      await wrapper.get('[data-testid="pool-follow-entry-600000"]').trigger('click')
      const dialog = wrapper.get('[role="dialog"]')
      const boxes = dialog.findAll('input[type="checkbox"]')
      await boxes[0]!.setValue(true)
      await boxes[1]!.setValue(true)
      await dialog.findAll('button').find((button) => button.text() === '保存')!.trigger('click')
      await flushPromises()
      expect(api.setFocusMembership).toHaveBeenCalledWith(
        expect.objectContaining({ code: '600000' }), ['default', 'banks'],
      )
      expect(wrapper.find('[data-testid="focus-row-600000"]').exists()).toBe(true)
      await wrapper.findAll('button').find((button) => button.text().includes('银行（1）'))!.trigger('click')
      expect(wrapper.find('[data-testid="focus-row-600000"]').exists()).toBe(true)
    })

    it('creates a group from the selector and selects it for the symbol', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const initial = [{ id: 'default', name: '默认分组', items: [] }]
      vi.mocked(api.fetchFocusGroups).mockResolvedValue(initial)
      vi.mocked(api.createFocusGroup).mockResolvedValue([...initial, { id: 'bank', name: '银行', items: [] }])
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      await wrapper.get('[data-testid="pool-follow-entry-600000"]').trigger('click')
      const dialog = wrapper.get('[role="dialog"]')
      await dialog.get('input[aria-label="在选择器中新建分组"]').setValue('银行')
      await dialog.get('form').trigger('submit')
      await flushPromises()
      expect(api.createFocusGroup).toHaveBeenCalledWith('银行')
      expect((dialog.findAll('input[type="checkbox"]')[1]!.element as HTMLInputElement).checked).toBe(true)
    })

    it('does not edit memberships when groups cannot be loaded and allows retry', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchFocusGroups).mockRejectedValueOnce(new Error('读取失败')).mockResolvedValueOnce([
        { id: 'default', name: '默认分组', items: [] },
      ])
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-follow-entry-600000"]').attributes('disabled')).toBeDefined()
      await wrapper.findAll('button').find((button) => button.text() === '重试读取')!.trigger('click')
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-follow-entry-600000"]').attributes('disabled')).toBeUndefined()
    })

    it('prunes missing members only from the selected group', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const missing = { market: 'SZ' as const, code: '000001', name: '平安银行' }
      vi.mocked(api.fetchFocusGroups).mockResolvedValue([
        { id: 'default', name: '默认分组', items: [missing] },
        { id: 'bank', name: '银行', items: [missing] },
      ])
      vi.mocked(api.setFocusMembership).mockResolvedValue([
        { id: 'default', name: '默认分组', items: [] },
        { id: 'bank', name: '银行', items: [missing] },
      ])
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      await wrapper.get('[data-testid="pool-focus-prune"]').trigger('click')
      await flushPromises()
      expect(api.setFocusMembership).toHaveBeenCalledWith(missing, ['bank'])
      expect(wrapper.find('[data-testid="pool-focus-missing"]').exists()).toBe(false)
      await wrapper.findAll('button').find((button) => button.text().includes('银行（1）'))!.trigger('click')
      expect(wrapper.get('[data-testid="pool-focus-missing"]').text()).toContain('1 只')
    })

    it('removes a focused symbol from every group in one click', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const focused = { market: 'SH' as const, code: '600000', name: '测试600000' }
      vi.mocked(api.fetchFocusGroups).mockResolvedValue([
        { id: 'default', name: '默认分组', items: [focused] },
        { id: 'bank', name: '银行', items: [focused] },
      ])
      vi.mocked(api.setFocusMembership).mockResolvedValue([
        { id: 'default', name: '默认分组', items: [] },
        { id: 'bank', name: '银行', items: [] },
      ])
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      expect(wrapper.get('[data-testid="focus-row-600000"]').text()).toContain('移除关注')

      await wrapper.get('[data-testid="focus-remove-focus-600000"]').trigger('click')
      await flushPromises()

      // 一键移除＝把所有分组一起取消勾选，而不是只移出当前分组。
      expect(api.setFocusMembership).toHaveBeenCalledWith(focused, [])
      expect(wrapper.find('[data-testid="focus-row-600000"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="pool-focus-empty"]').exists()).toBe(true)
    })

    it('tags symbols with their custom group names but not the default group', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const focused = { market: 'SH' as const, code: '600000', name: '测试600000' }
      const heldSymbol = { market: 'SH' as const, code: '600001', name: '测试600001' }
      vi.mocked(api.fetchFocusGroups).mockResolvedValue([
        { id: 'default', name: '默认分组', items: [focused, heldSymbol] },
        { id: 'annual', name: '年化', items: [focused, heldSymbol] },
        { id: 'swing', name: '短线', items: [focused, heldSymbol] },
      ])
      vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
        job_id: 'signal-1',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          holding_scope: 'per_stock_strategy',
          holding_snapshot_complete: true,
          as_of_date: '2026-10-01',
          buy_signals: [buySignal],
          sell_signals: [],
          states: [buySignal],
          model_portfolio: {
            available: true,
            holding_scope: 'per_stock_strategy',
            holdings: [
              { market: 'SH', code: '600001', name: '测试600001', status: 'held', holding_return_pct: 0.05 },
            ],
            risk_exit_signals: [{ market: 'SH', code: '600001', signal_date: '2026-09-30', date: '2026-10-01', reason: '止损' }],
          },
        },
      })

      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      for (const panel of ['pool-buy-signals', 'pool-current-holdings']) {
        const tags = wrapper.findAll(`[data-testid="${panel}"] .focus-group-tag`).map((tag) => tag.text())
        expect(tags).toEqual(['年化', '短线'])
      }
    })

    it('preserves the previous state when saving fails', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.setFocusMembership).mockRejectedValue(new ApiError('保存失败', 422))
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()
      await wrapper.get('[data-testid="pool-follow-entry-600000"]').trigger('click')
      await wrapper.get('[role="dialog"] input[type="checkbox"]').setValue(true)
      await wrapper.get('[role="dialog"]').findAll('button').find((button) => button.text() === '保存')!.trigger('click')
      await flushPromises()
      expect(wrapper.get('[role="dialog"]').text()).toContain('保存失败')
      expect(wrapper.find('[data-testid="focus-row-600000"]').exists()).toBe(false)
    })
  })
  it('pins followed symbols only under the default sort, not under a metric sort', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolFocus).mockResolvedValue([
      { market: 'SH', code: '600000', name: '测试600000' },
    ])
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([
      entryWithQuality('600000', { annual_return: 0.2 }),
      entryWithQuality('600002', { annual_return: 0.9 }),
    ])
    const focused = buySignal
    const other = signalFor('600002')
    const sellFocused = { ...focused, status: 'sell' as const, signal_type: 'sell' as const }
    const sellOther = { ...other, status: 'sell' as const, signal_type: 'sell' as const }
    const focusedHolding: StrategyPoolHolding = {
      market: 'SH',
      code: '600000',
      name: '测试600000',
      status: 'held',
      holding_return_pct: 0.05,
    }
    const otherHolding = { ...focusedHolding, code: '600002', name: '测试600002' }
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [other, focused],
        sell_signals: [sellOther, sellFocused],
        states: [other, focused],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [otherHolding, focusedHolding],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    await wrapper.get('[data-testid="pool-signal-sort"]').setValue('annual_return')
    await flushPromises()

    const firstRow = (panel: string) => wrapper.findAll(`${panel} .signal-row`)[0]
    // 按指标排序时关注行不再置顶：年化 0.9 的 600002 排第一，0.2 的关注票排第二。
    expect(firstRow('[data-testid="pool-sell-signals"]')?.find('[data-testid="pool-sell-rule-follow-600002"]').exists()).toBe(true)
    // 持仓面板共用同一个排序：同样按年化，600002 在前、关注票在后。
    expect(firstRow('[data-testid="pool-current-holdings"]')?.find('[data-testid="pool-holding-follow-600002"]').exists()).toBe(true)

    // 切回默认排序：三个面板的关注行都重新置顶。
    await wrapper.get('[data-testid="pool-signal-sort"]').setValue('default')
    await flushPromises()
    expect(firstRow('[data-testid="pool-current-holdings"]')?.find('[data-testid="pool-holding-follow-600000"]').exists()).toBe(true)
  })

  it('pins followed symbols only under the default sort in the buy panel too', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolFocus).mockResolvedValue([
      { market: 'SH', code: '600000', name: '测试600000' },
    ])
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([
      entryWithQuality('600000', { annual_return: 0.2 }),
      entryWithQuality('600002', { annual_return: 0.9 }),
    ])
    const focused = buySignal
    const other = signalFor('600002')
    const held = (code: string) => ({
      market: 'SH' as const, code, name: `测试${code}`, status: 'held' as const, holding_return_pct: 0.01,
    })
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        // 后端顺序把关注票放在前面，指标排序必须把它压回按指标的位置。
        buy_signals: [focused, other],
        sell_signals: [],
        states: [focused, other],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [held('600000'), held('600002')],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    await wrapper.get('[data-testid="pool-buy-show-held"]').setValue(true)
    const firstBuy = () => wrapper.findAll('[data-testid="pool-buy-signals"] .signal-row')[0]
    expect(firstBuy()?.text()).toContain('SH600000')

    await wrapper.get('[data-testid="pool-signal-sort"]').setValue('annual_return')
    await flushPromises()
    expect(firstBuy()?.text()).toContain('SH600002')
  })

  it('resets the holdings page when the shared signal sort changes', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const codes = Array.from({ length: 11 }, (_, index) => `6000${String(index).padStart(2, '0')}`)
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue(
      codes.map((code, index) => entryWithQuality(code, { annual_return: index / 100 })),
    )
    const holdings: StrategyPoolHolding[] = codes.map((code): StrategyPoolHolding => ({
      market: 'SH',
      code,
      name: `测试${code}`,
      status: 'held',
      holding_return_pct: 0.01,
    }))
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [],
        states: [],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings,
          risk_exit_signals: [],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const pagination = () => wrapper.get('[data-testid="pool-holdings-pagination"]').text()
    expect(pagination()).toContain('第 1 / 2 页')
    await wrapper.get('[data-testid="pool-holdings-pagination"] button:last-child').trigger('click')
    expect(pagination()).toContain('第 2 / 2 页')

    await wrapper.get('[data-testid="pool-signal-sort"]').setValue('annual_return')
    expect(pagination()).toContain('第 1 / 2 页')
  })
})
