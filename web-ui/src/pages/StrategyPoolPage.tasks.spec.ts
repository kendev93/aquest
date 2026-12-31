import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'

import StrategyPoolPage from './StrategyPoolPage.vue'
import { ApiError } from '../api/client'
import {
  baseCandidate,
  buySignal,
  entry,
  setupPoolPageMocks,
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

describe('StrategyPoolPage 任务排队与刷新', () => {
  it('queues a row rerun behind the active signal scan without replacing its progress', async () => {
    vi.useFakeTimers()
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs)
      .mockResolvedValueOnce([{ job_id: 'signal-running', status: 'running', mode: 'signals' }])
      .mockResolvedValueOnce([
        { job_id: 'single-queued', status: 'queued', mode: 'single', market: 'SH', code: '600000' },
        { job_id: 'signal-running', status: 'running', mode: 'signals' },
      ])
      .mockResolvedValueOnce([
        { job_id: 'single-queued', status: 'running', mode: 'single', market: 'SH', code: '600000' },
      ])
    vi.mocked(api.getStrategyPoolJob)
      .mockResolvedValueOnce({
        job_id: 'signal-running',
        status: 'running',
        progress: 0.25,
        started_at: Date.now() - 5_000,
        phase: '扫描信号',
        metadata: {
          phase_label: '增量跟踪各股账户',
          scan_session: '2026-09-03',
          total_symbols: 5224,
          completed_symbols: 1318,
          failed_symbols: 1,
          reused_symbols: 12,
          pending_snapshot_batches: 2,
        },
      })
      .mockResolvedValueOnce({
        job_id: 'signal-running',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          buy_signals: [],
          sell_signals: [],
          states: [],
        },
      })
      .mockResolvedValueOnce({ job_id: 'single-queued', status: 'running' })
    vi.mocked(api.createStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'single-queued',
      status: 'queued',
    })

    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      const rerun = wrapper.get('[data-testid="pool-rerun-entry-600000"]')
      expect((rerun.element as HTMLButtonElement).disabled).toBe(false)
      await rerun.trigger('click')
      await flushPromises()

      expect(api.createStrategyPoolJob).toHaveBeenCalledWith({
        mode: 'single',
        market: 'SH',
        code: '600000',
        risk_trials: 3_000,
        max_hold_days: 20,
      })
      expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('正在扫描当天信号')
      expect(wrapper.get('[data-testid="pool-rerun-entry-600000"]').text()).toContain('排队中')

      expect(wrapper.get('[data-testid="pool-signal-stage"]').text()).toBe(
        '交易日 2026-09-03 · 已处理 1319 / 5224 项策略 · 复用快照 12 · 失败 1 · 待确认保存 2 批',
      )
      expect(wrapper.get('[data-testid="pool-signal-elapsed"]').text()).toBe('已运行 5.0 秒')
      await vi.advanceTimersByTimeAsync(1_000)
      expect(wrapper.get('[data-testid="pool-signal-elapsed"]').text()).toBe('已运行 6.0 秒')

      await vi.advanceTimersByTimeAsync(500)
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('正在重跑单只股票')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('shows a transient polling warning without marking the running task failed', async () => {
    vi.useFakeTimers()
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([])
    vi.mocked(api.getStrategyPoolJob)
      .mockRejectedValueOnce(new ApiError('PostgreSQL 暂时被占用', 503))
      .mockResolvedValueOnce({
        job_id: 'signal-1',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          buy_signals: [],
          sell_signals: [],
          states: [],
        },
      })
    const wrapper = mount(StrategyPoolPage)
    try {
      await wrapper.get('[data-testid="pool-select-annual"]').trigger('click')
      await flushPromises()
      await wrapper.get('[data-testid="pool-refresh-signals"]').trigger('click')
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-poll-warning"]').text()).toContain('自动重试')
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)

      await vi.advanceTimersByTimeAsync(1_500)
      await flushPromises()
      expect(wrapper.find('[data-testid="pool-poll-warning"]').exists()).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows saved single rerun candidates without launching another signal scan', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.createStrategyPoolJob)
      .mockResolvedValueOnce({ job_id: 'single-1', status: 'queued' })
    vi.mocked(api.getStrategyPoolJob)
      .mockResolvedValueOnce({
        job_id: 'signal-1',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          buy_signals: [buySignal],
          sell_signals: [],
          states: [
            { ...buySignal, status: 'buy' },
            {
              ...buySignal,
              market: 'SH',
              code: '600001',
              name: '测试600001',
              symbol: 'SH600001',
              candidate_id: 'candidate-600001',
              status: 'flat',
              signal_type: '',
            },
          ],
          model_portfolio: { available: true, holdings: [], risk_exit_signals: [] },
        },
      })
      .mockResolvedValueOnce({
        job_id: 'single-1',
        status: 'completed',
        result: {
          mode: 'single',
          single_candidate: {
            market: 'SH',
            code: '600000',
            saved_to_pool: true,
            benchmark: { full_period: { total_return: 0.2 } },
            annual_candidate: baseCandidate,
            sharpe_candidate: null,
          },
        },
      })
      .mockResolvedValueOnce({
        job_id: 'signals-targeted',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          signal_target: { market: 'SH', code: '600000' },
          buy_signals: [],
          sell_signals: [{ ...buySignal, status: 'sell', signal_type: 'sell' }],
          states: [{ ...buySignal, status: 'sell', signal_type: 'sell' }],
          model_portfolio: { available: true, holdings: [], risk_exit_signals: [] },
        },
      })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    await wrapper.get('[data-testid="pool-single-code"]').setValue('600000')
    await wrapper.get('[data-testid="pool-rerun-single"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-single-candidates"]').text()).toContain('年化与夏普自动候选已保存')
    expect(wrapper.find('[data-testid="pool-single-candidates"] button').exists()).toBe(false)
    await flushPromises()

    expect(api.saveStrategyPoolOverride).not.toHaveBeenCalled()
    expect(api.createStrategyPoolJob).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('触发卖出')
    expect(wrapper.get('[data-testid="pool-row-600001"]').text()).toContain('策略可用 · 信号待刷新')
  })

  it('submits an explicit rebuild and clears the displayed old pool', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    // 清空重建是不可逆操作，页面上有确认框；这里按「确定」走下去。
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
        job_id: 'rebuild', status: 'running', progress: 0,
      })
      await wrapper.get('[data-testid="pool-start-full"]').trigger('click')
      await flushPromises()
      expect(api.createStrategyPoolJob).toHaveBeenLastCalledWith({
        mode: 'full', rebuild: true, risk_trials: 3000, max_hold_days: 20,
        boards: ['main', 'chinext', 'star'], exclude_st: false,
      })
      expect(wrapper.find('[data-testid="pool-row-600000"]').exists()).toBe(false)
    } finally {
      wrapper.unmount()
      confirmSpy.mockRestore()
    }
  })

  it('submits nothing and keeps the pool on screen when the rebuild is dismissed', async () => {
    // 误点一次的代价是整张策略池被删空 + 几小时重跑，所以取消必须是什么都不做。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      await wrapper.get('[data-testid="pool-start-full"]').trigger('click')
      await flushPromises()
      expect(confirmSpy).toHaveBeenCalledTimes(1)
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
      expect(wrapper.find('[data-testid="pool-row-600000"]').exists()).toBe(true)

      // 增量更新不删东西，不该跟着弹确认。
      confirmSpy.mockClear()
      await wrapper.get('[data-testid="pool-start-incremental"]').trigger('click')
      await flushPromises()
      expect(confirmSpy).not.toHaveBeenCalled()
      expect(api.createStrategyPoolJob).toHaveBeenLastCalledWith(expect.objectContaining({
        mode: 'full', rebuild: false,
      }))
    } finally {
      wrapper.unmount()
      confirmSpy.mockRestore()
    }
  })

  it('renders default universe checkboxes and persists toggles immediately', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      // 默认：三板块全选、不过滤 ST——与未保存偏好时的旧行为一致。
      expect((wrapper.get('[data-testid="pool-board-main"]').element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.get('[data-testid="pool-board-chinext"]').element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.get('[data-testid="pool-board-star"]').element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.get('[data-testid="pool-exclude-st"]').element as HTMLInputElement).checked).toBe(false)

      await wrapper.get('[data-testid="pool-board-star"]').setValue(false)
      await flushPromises()
      expect(api.saveResearchSettings).toHaveBeenLastCalledWith({
        boards: ['main', 'chinext'], exclude_st: false,
      })

      await wrapper.get('[data-testid="pool-exclude-st"]').setValue(true)
      await flushPromises()
      expect(api.saveResearchSettings).toHaveBeenLastCalledWith({
        boards: ['main', 'chinext'], exclude_st: true,
      })

      // 取消 main 后还剩创业板，是合法范围，照常保存；再取消创业板就会被拦下。
      await wrapper.get('[data-testid="pool-board-main"]').setValue(false)
      await flushPromises()
      expect(api.saveResearchSettings).toHaveBeenCalledTimes(3)
      expect(api.saveResearchSettings).toHaveBeenLastCalledWith({
        boards: ['chinext'], exclude_st: true,
      })

      await wrapper.get('[data-testid="pool-board-chinext"]').setValue(false)
      await flushPromises()
      expect(api.saveResearchSettings).toHaveBeenCalledTimes(3)
      expect(wrapper.text()).toContain('至少要保留一个板块')
    } finally {
      wrapper.unmount()
    }
  })

  it('shows a submitting state while the signal scan request is in flight', async () => {
    // 提交要写一次任务行，研究正在跑时库被它占着，可能要等十几秒；这段时间既没有进度条
    // 也没有任务 id，按钮必须自己说明「正在提交」，否则看起来就是点了没反应。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    let resolveCreate: (value: unknown) => void = () => {}
    vi.mocked(api.createStrategyPoolJob).mockImplementation(
      () => new Promise((resolve) => { resolveCreate = resolve }) as never,
    )
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const button = wrapper.get('[data-testid="pool-refresh-signals"]')
    await button.trigger('click')
    expect(button.text()).toBe('正在提交…')
    expect(button.attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="pool-submitting"]').text()).toContain('正在把任务提交给后端')

    resolveCreate({ job_id: 'scan-1', status: 'queued' })
    await flushPromises()
    expect(wrapper.find('[data-testid="pool-submitting"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="pool-refresh-signals"]').text()).toBe('刷新最新交易日信号')
    wrapper.unmount()
  })

  it('says so when the signal trading days cannot be read', async () => {
    // 一个空的禁用下拉框看不出是「读不到」还是「还没有历史」，所以读失败时换成一句说明。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([])
    vi.mocked(api.fetchPoolSignalDays).mockRejectedValue(new Error('temporary unavailable'))

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.find('[data-testid="pool-signal-date"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="pool-signal-day-unavailable"]').text())
      .toContain('暂时读不到交易日')
    wrapper.unmount()
  })

  it('lets the user review an earlier trading day through the signal date picker', async () => {
    // 「信号日期」下拉给的是后端每个交易日最后一次全市场扫描；默认最新那天，选更早的就按
    // 那天的名单显示，标题不能再宣称是「当天」。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      {
        job_id: 'scan-2', mode: 'signals', status: 'completed',
        objective: 'annual_return', dual_objectives: true, created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.fetchPoolSignalDays).mockResolvedValue([
      { as_of_date: '2026-10-02', job_id: 'scan-2' },
      { as_of_date: '2026-10-01', job_id: 'scan-1' },
    ])
    const resultFor = (asOf: string, withBuy: boolean): Record<string, unknown> => ({
      mode: 'signals',
      objective: 'annual_return',
      as_of_date: asOf,
      holding_scope: 'per_stock_strategy',
      holding_snapshot_complete: true,
      buy_signals: withBuy ? [{ ...buySignal }] : [],
      sell_signals: [],
      states: withBuy ? [{ ...buySignal }] : [],
      model_portfolio: {
        available: true,
        holding_scope: 'per_stock_strategy',
        holdings: [],
        risk_exit_signals: [],
      },
    })
    vi.mocked(api.getStrategyPoolJob).mockImplementation(async (jobId: string) => ({
      job_id: jobId,
      status: 'completed',
      result: jobId === 'scan-1'
        ? resultFor('2026-10-01', true)
        : resultFor('2026-10-02', false),
    } as never))

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const picker = wrapper.get('[data-testid="pool-signal-date"]')
    expect(picker.findAll('option').map((option) => option.text())).toEqual([
      '2026-10-02（最新）', '2026-10-01',
    ])
    expect((picker.element as HTMLSelectElement).value).toBe('2026-10-02')
    const buys = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(buys.text()).toContain('当前没有股票触发买入规则')

    let releaseOldDay: (state: Awaited<ReturnType<typeof api.getStrategyPoolJob>>) => void = () => {}
    vi.mocked(api.getStrategyPoolJob).mockImplementationOnce(() => new Promise((resolve) => { releaseOldDay = resolve }))
    await picker.setValue('2026-10-01')
    await picker.setValue('2026-10-02')
    await flushPromises()
    releaseOldDay({ job_id: 'scan-1', status: 'completed', result: resultFor('2026-10-01', true) } as never)
    await flushPromises()
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain('当前没有股票触发买入规则')

    await picker.setValue('2026-10-01')
    await flushPromises()
    const historical = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(historical.text()).toContain('触发买入 1')
    expect(historical.text()).toContain('SH600000')
    expect(historical.text()).not.toContain('当天')
    expect(wrapper.get('[data-testid="pool-signal-day-note"]').text())
      .toContain('2026-10-01 那天最后一次全市场扫描')

    // 切回最新那天：重新走「全市场扫描 + 逐股增量合并」那条路，不是留着历史那份。
    await picker.setValue('2026-10-02')
    await flushPromises()
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain('当前没有股票触发买入规则')
    expect(wrapper.find('[data-testid="pool-signal-day-note"]').exists()).toBe(true)
    vi.mocked(api.fetchPoolSignalDays).mockResolvedValue([
      { as_of_date: '2026-10-05', job_id: 'signal-1' },
      { as_of_date: '2026-10-02', job_id: 'scan-2' },
      { as_of_date: '2026-10-01', job_id: 'scan-1' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-1',
      status: 'completed',
      result: resultFor('2026-10-05', true),
    } as never)
    await wrapper.get('[data-testid="pool-refresh-signals"]').trigger('click')
    await flushPromises()
    expect((picker.element as HTMLSelectElement).value).toBe('2026-10-05')
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain('SH600000')
  })

  it('loads saved universe preferences and submits them with full research', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchResearchSettings).mockResolvedValue({
      boards: ['main', 'chinext'], exclude_st: true,
    })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect((wrapper.get('[data-testid="pool-board-main"]').element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.get('[data-testid="pool-board-chinext"]').element as HTMLInputElement).checked).toBe(true)
      expect((wrapper.get('[data-testid="pool-board-star"]').element as HTMLInputElement).checked).toBe(false)
      expect((wrapper.get('[data-testid="pool-exclude-st"]').element as HTMLInputElement).checked).toBe(true)

      await wrapper.get('[data-testid="pool-start-full"]').trigger('click')
      await flushPromises()
      expect(api.createStrategyPoolJob).toHaveBeenLastCalledWith(expect.objectContaining({
        mode: 'full', boards: ['main', 'chinext'], exclude_st: true,
      }))
    } finally {
      wrapper.unmount()
      confirmSpy.mockRestore()
    }
  })

  it('does not restore signal snapshots from before the latest rebuild', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'rebuild', mode: 'full', rebuild: true, status: 'running', created_at: 200 },
      { job_id: 'old-signal', mode: 'signals', objective: 'annual_return', status: 'completed', created_at: 100 },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({ job_id: 'rebuild', status: 'running' })
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(api.getStrategyPoolJob).not.toHaveBeenCalledWith('old-signal')
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })
  it('restores a same-day scan on reentry and permits an explicit manual scan after switching objectives', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'today', mode: 'signals', objective: 'annual_return',
      status: 'completed', created_at: Date.now() / 1000,
    }])
    let wrapper = mount(StrategyPoolPage)
    await flushPromises()
    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    wrapper.unmount()
    wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      await wrapper.get('[data-testid="pool-objective"]').setValue('sharpe')
      await flushPromises()
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
      await wrapper.get('[data-testid="pool-refresh-signals"]').trigger('click')
      await flushPromises()
      expect(api.createStrategyPoolJob).toHaveBeenCalledExactlyOnceWith({
        mode: 'signals', objective: 'sharpe', dual_objectives: false,
      })
    } finally {
      wrapper.unmount()
    }
  })

  it('refreshes only the current objective unless the dual-objective switch is on', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    const toggle = wrapper.get<HTMLInputElement>('[data-testid="pool-refresh-both-objectives"]')
    expect(toggle.element.checked).toBe(false)
    await wrapper.get('[data-testid="pool-refresh-signals"]').trigger('click')
    await flushPromises()
    expect(api.createStrategyPoolJob).toHaveBeenLastCalledWith(expect.objectContaining({
      mode: 'signals', objective: 'annual_return', dual_objectives: false,
    }))
    wrapper.unmount()

    vi.mocked(api.createStrategyPoolJob).mockClear()
    const both = mount(StrategyPoolPage)
    await flushPromises()
    await both.get('[data-testid="pool-refresh-both-objectives"]').setValue(true)
    await both.get('[data-testid="pool-refresh-signals"]').trigger('click')
    await flushPromises()
    expect(api.createStrategyPoolJob).toHaveBeenLastCalledWith(expect.objectContaining({
      mode: 'signals', objective: 'annual_return', dual_objectives: true,
    }))
  })

  it('does not append a signal scan when full research completes', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'research', mode: 'full', status: 'running',
    }])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'research', status: 'completed', result: {
        mode: 'full', unpersisted_entries: 1,
        strategy_changes: {
          new_symbols: 2, retained_symbols: 3, drawdown_increased_symbols: 0,
          annual_return: { improved_symbols: 1, median_delta: 0.02, top: [] },
          sharpe: { improved_symbols: 0, median_delta: null, top: [] },
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
      expect(wrapper.text()).toContain('同窗口验证：新增可用 2 只 · 年化收益改善 1 只 · 夏普改善 0 只 · 保留原策略 3 只')
      expect(wrapper.text()).toContain('另有 1 条尚未确认落库')
    } finally {
      wrapper.unmount()
    }
  })

  it('does not poll or show scanning when the server says today was already attempted', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.createStrategyPoolJob).mockResolvedValue({
      job_id: 'already-scanned', status: 'completed', skipped: true,
    })
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
      expect(api.getStrategyPoolJob).toHaveBeenCalledWith('signal-1')
      expect(wrapper.find('[data-testid="pool-job-progress"]').exists()).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('refreshes saved stock rows during full research without rescanning signals or resetting search', async () => {
    vi.useFakeTimers()
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    let saved = 0
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'full-live', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockImplementation(async () => ({
      job_id: 'full-live', status: 'running', progress: saved / 3,
      metadata: { finished_symbols: saved },
    }))
    vi.mocked(api.fetchStrategyPoolEntries).mockImplementation(async () =>
      saved ? [entry('600004', 0.3)] : [],
    )
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(api.fetchStrategyPoolEntries).toHaveBeenCalledTimes(1)
      await wrapper.get('[data-testid="pool-entry-search"]').setValue('600004')
      saved = 1
      await vi.advanceTimersByTimeAsync(1500)
      await flushPromises()
      expect(wrapper.find('[data-testid="pool-row-600004"]').exists()).toBe(true)
      expect(api.fetchStrategyPoolEntries).toHaveBeenCalledTimes(2)
      await vi.advanceTimersByTimeAsync(1500)
      await flushPromises()
      expect(api.fetchStrategyPoolEntries).toHaveBeenCalledTimes(2)
      saved = 2
      await vi.advanceTimersByTimeAsync(1500)
      await flushPromises()
      // 节流：上一次重取才过 3 秒，完成数变了也不重取整张表（4439 行 / 7 MB）。
      expect(api.fetchStrategyPoolEntries).toHaveBeenCalledTimes(2)
      await vi.advanceTimersByTimeAsync(20_000)
      await flushPromises()
      expect(api.fetchStrategyPoolEntries).toHaveBeenCalledTimes(3)
      expect((wrapper.get('[data-testid="pool-entry-search"]').element as HTMLInputElement).value).toBe('600004')
      expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('全市场研究进行中')
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('retries a transient live stock-list refresh failure while keeping full research running', async () => {
    vi.useFakeTimers()
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'full-live', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'full-live', status: 'running', metadata: { finished_symbols: 1 },
    })
    vi.mocked(api.fetchStrategyPoolEntries)
      .mockResolvedValueOnce([])
      .mockRejectedValueOnce(new Error('temporary database contention'))
      .mockResolvedValue([entry('600004', 0.3)])
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('全市场研究进行中')
      expect(wrapper.get('[data-testid="pool-poll-warning"]').text()).toContain('标的状态刷新暂时失败')
      await vi.advanceTimersByTimeAsync(1500)
      await flushPromises()
      expect(wrapper.find('[data-testid="pool-row-600004"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="pool-poll-warning"]').exists()).toBe(false)
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('refreshes the latest saved stock rows when full research is cancelled', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'full-live', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({ job_id: 'full-live', status: 'cancelled' })
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValueOnce([])
      .mockResolvedValue([entry('600004', 0.3)])
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(wrapper.find('[data-testid="pool-row-600004"]').exists()).toBe(true)
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })

  it('shows independent stock timers that keep ticking across progress updates and page reload', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-03T05:00:00Z'))
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const now = Date.now() / 1000
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'full-timed', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'full-timed', status: 'running', metadata: {
        active_symbols: [
          { symbol: 'SH:600000', name: '浦发银行', progress: 0.1, started_at: now - 65 },
          { symbol: 'SH:600004', name: '白云机场', progress: 0.2, started_at: now - 5 },
        ],
      },
    })
    let wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600000"]').text()).toContain('00:01:05')
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600004"]').text()).toContain('00:00:05')
      await vi.advanceTimersByTimeAsync(3000)
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600000"]').text()).toContain('00:01:08')
      wrapper.unmount()
      wrapper = mount(StrategyPoolPage)
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600000"]').text()).toContain('00:01:08')
      expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('uses the server start time for a single-stock rerun timer', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-03T05:00:00Z'))
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      { job_id: 'single-timed', mode: 'single', status: 'running' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'single-timed', status: 'running', metadata: {
        symbol: 'SH:600000', ticker_name: '浦发银行', ticker_progress: 0.4,
        ticker_started_at: Date.now() / 1000 - 3605,
      },
    })
    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600000"]').text()).toContain('01:00:05')
      await vi.advanceTimersByTimeAsync(1000)
      expect(wrapper.get('[data-testid="pool-elapsed-SH:600000"]').text()).toContain('01:00:06')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })
})
