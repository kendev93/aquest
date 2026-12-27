import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'
import * as marketDataApi from '../api/marketData'

import type { StrategyPoolResearchEstimate } from '../types'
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

describe('StrategyPoolPage 任务与进度', () => {
  it('restores the latest matching signal result while a portfolio backtest is active', async () => {
    vi.useFakeTimers()
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'portfolio-running', status: 'running', mode: 'portfolio' },
      {
        job_id: 'signals-complete',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
      },
    ])
    vi.mocked(api.getStrategyPoolJob)
      .mockResolvedValueOnce({
        job_id: 'signals-complete',
        status: 'completed',
        result: {
          mode: 'signals',
          objective: 'annual_return',
          holding_scope: 'per_stock_strategy',
          holding_snapshot_complete: true,
          as_of_date: '2026-10-01',
          buy_signals: [],
          sell_signals: [],
          states: [{ ...buySignal, status: 'no_strategy', candidate_id: undefined }],
          model_portfolio: {
            available: true,
            holding_scope: 'per_stock_strategy',
            holdings: [{ market: 'SH', code: '600000', name: '浦发银行' }],
            risk_exit_signals: [],
          },
        },
      })
      .mockResolvedValueOnce({
        job_id: 'portfolio-running',
        status: 'running',
        progress: 0.4,
      })

    const wrapper = mount(StrategyPoolPage)
    try {
      await flushPromises()

      expect(api.getStrategyPoolJob).toHaveBeenNthCalledWith(1, 'signals-complete')
      expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('持仓中')
      expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('策略可用 · 信号待刷新')
      expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('浦发银行')
      expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('组合回测任务进行中')
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('does not rescan on page entry when data and selected strategies match the saved signal scan', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(marketDataApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: 'aquest-primary',
      schema_version: 1,
      instrument_count: 2,
      bar_count: 300,
      data_start: '2025-01-01',
      data_end: '2026-10-01',
      last_online_sync_at: '2026-10-03T07:30:00+08:00',
    })
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      {
        job_id: 'signals-fresh',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-fresh',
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
        market_snapshot: {
          data_end: '2026-10-01',
          bar_count: 300,
          last_online_sync_at: '2026-10-01T18:00:00+08:00',
        },
        strategy_snapshot: [
          { market: 'SH', code: '600000', candidate_id: 'candidate-600000' },
          { market: 'SH', code: '600001', candidate_id: 'candidate-600001' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('触发买入')
  })

  it('does not automatically repeat a failed scan for unchanged data and strategies', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      {
        job_id: 'signals-failed',
        status: 'failed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
        finished_at: 1_790_984_500,
      },
      {
        job_id: 'full-cancelled',
        status: 'cancelled',
        mode: 'full',
        created_at: Date.now() / 1000,
        finished_at: 1_790_984_378,
      },
      {
        job_id: 'signals-before-research',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-before-research',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-09-30',
        buy_signals: [],
        sell_signals: [],
        states: [],
        market_snapshot: {
          data_end: '2026-10-01',
          bar_count: 300,
          last_online_sync_at: '2026-10-01T18:00:00+08:00',
        },
        strategy_snapshot: [],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('策略可用 · 信号待刷新')
  })

  it('does not repeat the same-day scan when local market data changes', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(marketDataApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: 'aquest-primary',
      schema_version: 1,
      instrument_count: 2,
      bar_count: 301,
      data_start: '2025-01-01',
      data_end: '2026-10-02',
      last_online_sync_at: '2026-10-02T18:00:00+08:00',
    })
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      {
        job_id: 'signals-old',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-old',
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
        market_snapshot: {
          data_end: '2026-10-01',
          bar_count: 300,
          last_online_sync_at: '2026-10-01T18:00:00+08:00',
        },
        strategy_snapshot: [
          { market: 'SH', code: '600000', candidate_id: 'candidate-600000' },
          { market: 'SH', code: '600001', candidate_id: 'candidate-600001' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [],
          risk_exit_signals: [],
        },
      },
    })

    mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
  })

  it('does not repeat the same-day scan after full reselection', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-newer', status: 'completed', mode: 'full', created_at: Date.now() / 1000 },
      {
        job_id: 'signals-older',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-older',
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
        market_snapshot: {
          data_end: '2026-10-01',
          bar_count: 300,
          last_online_sync_at: '2026-10-01T18:00:00+08:00',
        },
        strategy_snapshot: [
          { market: 'SH', code: '600000', candidate_id: 'candidate-600000' },
          { market: 'SH', code: '600001', candidate_id: 'candidate-600001' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [],
          risk_exit_signals: [],
        },
      },
    })

    mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
  })

  it('does not repeat the same-day scan when one strategy changes', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      {
        job_id: 'signals-before-edit',
        status: 'completed',
        mode: 'signals',
        objective: 'annual_return',
        created_at: Date.now() / 1000,
      },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-before-edit',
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
        market_snapshot: {
          data_end: '2026-10-01',
          bar_count: 300,
          last_online_sync_at: '2026-10-01T18:00:00+08:00',
        },
        strategy_snapshot: [
          { market: 'SH', code: '600000', candidate_id: 'candidate-600000' },
          { market: 'SH', code: '600001', candidate_id: 'old-candidate-600001' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [],
          risk_exit_signals: [],
        },
      },
    })

    mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
  })

  it('paginates the market status table instead of mounting every symbol at once', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue(
      Array.from({ length: 60 }, (_item, index) => entry(String(600000 + index), 0.2)),
    )
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.findAll('tbody tr')).toHaveLength(50)
    expect(wrapper.get('[data-testid="pool-pagination"]').text()).toContain('1–50 / 60')
    await wrapper.get('[data-testid="pool-pagination"] button:last-child').trigger('click')

    expect(wrapper.findAll('tbody tr')).toHaveLength(10)
    expect(wrapper.get('[data-testid="pool-pagination"]').text()).toContain('第 2 / 2 页')
  })

  it(
    'compares each strategy with its stock buy-and-hold baseline and shows drawdown and sample size',
    async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      const row = wrapper.get('[data-testid="pool-row-600000"]')
      expect(row.get('[data-testid="pool-entry-benchmark-600000"]').text()).toContain(
        '全段基准 +50.00%',
      )
      expect(row.get('[data-testid="pool-entry-benchmark-600000"]').text()).not.toContain('验证基准')
      expect(row.get('[data-testid="pool-entry-benchmark-600000"]').text()).not.toContain('留出基准')
      expect(row.get('[data-testid="pool-entry-benchmark-600000"]').text()).not.toContain('策略超额')
      const headers = wrapper.findAll('thead th').map((header) => header.text())
      const benchmarkColumn = headers.findIndex((header) => header.includes('基准涨跌'))
      const strategyReturnColumn = headers.findIndex((header) => header.includes('策略收益'))
      expect(benchmarkColumn).toBeLessThan(strategyReturnColumn)
      expect(wrapper.get('thead').text()).toContain('最大回撤')
      expect(wrapper.get('thead').text()).not.toContain('策略收益（年化）')
      expect(row.text()).toContain('72.00%')
      expect(row.text()).toContain('-22.00%')
      expect(row.text()).not.toContain('-18.00%')
      expect(row.text()).toContain('12.5 天')
      expect(row.text()).toContain('验证 12 · 留出 4 笔')
    },
  )

  it('says plainly that a full run is still queued instead of faking a zero plan', async () => {
    // 任务在被 worker 领取之前一直是 queued。标题写「进行中」、计数写「需重算 0 只（全 0）」
    // 时，排队两分钟和真的在跑完全分不出来——2026-10-16 一次认领响应丢失就是这样空转到被判死。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-queued', status: 'queued', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-queued',
      status: 'queued',
      progress: 0,
      total_candidates: 0,
      metadata: { mode: 'full', phase_label: '排队等待策略 worker' },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-progress-heading"]').text()).toContain('全市场研究排队中')
    expect(wrapper.find('[data-testid="pool-progress-count"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="pool-job-progress"]').text()).toContain('排队等待策略 worker')
  })

  it('shows the two-worker cap and active ticker progress during a full scan', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-1', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-1',
      status: 'running',
      progress: 0.01,
      metadata: {
        total_symbols: 5_223,
        finished_symbols: 85,
        completed_symbols: 80,
        skipped_symbols: 1,
        failed_symbols: 5,
        current_parallelism: 2,
        maximum_parallelism: 2,
        memory_worker_limit: 2,
        available_memory_mb: 9_000,
        cpu_worker_limit: 2,
        cpu_load_average_1m: 0.8,
        visible_cpus: 8,
        active_symbols: [
          { symbol: 'SH:600000', name: '浦发银行', progress: 0.37, phase_label: '规则 1/6 · 风控搜索' },
          { symbol: 'SH:600004', name: '白云机场', progress: 0.62, phase_label: '规则 2/6 · 验证' },
        ],
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-parallelism"]').text()).toContain('标的并行 2 / 最大 2')
    expect(wrapper.get('[data-testid="pool-parallelism"]').text()).toContain(
      'CPU允许 2 个标的并发（8核，系统1分钟负载 0.8）',
    )
    expect(wrapper.get('[data-testid="pool-progress-count"]').text()).toContain(
      '需重算 5223 只（已完成 79 · 进行中 2 · 复用 1 · 失败 5）',
    )
    expect(wrapper.findAll('[data-testid^="pool-active-symbol-"]')).toHaveLength(2)
    expect(
      wrapper.get('[data-testid="pool-active-symbol-SH:600000"]').text(),
    ).toContain('SH:600000 · 浦发银行')
    expect(wrapper.get('[data-testid="pool-active-symbol-SH:600000"]').text()).toContain('37%')
    expect(wrapper.get('[data-testid="pool-active-symbol-SH:600000"] [role="progressbar"]').attributes('aria-valuenow')).toBe('37')
  })

  it('breaks out the symbols skipped for insufficient history', async () => {
    // 2026-10-19 用户报告：进度条已经 100%，「已完成」却只有 20，看着像任务没干活。
    // 队列里那 59 只是上市历史不足，每轮都在几毫秒内以跳过结束——它们本来就在 skipped
    // 里，所以要摊开成单独一项，但不能从「已完成」里再减一次。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-1', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-1',
      status: 'running',
      progress: 0.9996,
      metadata: {
        total_symbols: 80,
        completed_symbols: 4_421,
        skipped_symbols: 4_401,
        insufficient_symbols: 59,
        failed_symbols: 0,
        current_parallelism: 1,
        maximum_parallelism: 4,
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const count = wrapper.get('[data-testid="pool-progress-count"]')
    expect(count.text()).toBe(
      '需重算 80 只（已完成 20 · 历史样本不足 59 · 进行中 1 · 复用 4342 · 失败 0）',
    )
    expect(count.attributes('title')).toContain('不产出策略结果')
  })

  it('reports scheduled symbols separately from the queue', async () => {
    // 排期出标的在预扫描就不进队列了：括号里的几项加起来仍然是队列长度，
    // 「另排期 N 只」单独报它们哪天自动回来，免得「需重算 0 只」看着像整池跑完了。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-1', status: 'running', mode: 'full' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-1',
      status: 'running',
      progress: 0.5,
      metadata: {
        total_symbols: 21,
        completed_symbols: 4_381,
        skipped_symbols: 4_360,
        insufficient_symbols: 0,
        deferred_insufficient_symbols: 59,
        next_eligible_date: '2026-11-30',
        failed_symbols: 0,
        current_parallelism: 1,
        maximum_parallelism: 4,
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const count = wrapper.get('[data-testid="pool-progress-count"]')
    expect(count.text()).toBe('需重算 21 只（已完成 21 · 进行中 1 · 复用 4360 · 失败 0） · 另排期 59 只')
    expect(count.attributes('title')).toContain('最早 2026-11-30 自动回到增量队列')
    expect(count.attributes('title')).toContain('不需要手动重跑')
  })

  it('does not bill insufficient-history symbols to the remaining time', async () => {
    // 那 59 只几乎不花时间；按「每只平均耗时」把它们算进剩余，会凭空多出几十分钟假预计。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-1', status: 'running', mode: 'full' },
    ])
    const startedAt = Date.now() / 1000 - 3_600
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-1',
      status: 'running',
      progress: 0.25,
      created_at: startedAt,
      started_at: startedAt,
      metadata: {
        total_symbols: 80,
        completed_symbols: 4_421,
        skipped_symbols: 4_401,
        insufficient_symbols: 59,
        failed_symbols: 0,
        current_parallelism: 1,
        maximum_parallelism: 4,
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const pace = wrapper.get('[data-testid="pool-research-pace"]').text()
    expect(pace).toContain('平均每只新研究标的 3 分钟')
    expect(pace).toContain('剩余 1 只预计还需 3 分钟')
    expect(pace).not.toContain('剩余 60 只')
  })

  it('extrapolates the remaining full-market research time from symbols actually researched', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-1', status: 'running', mode: 'full' },
    ])
    // 一小时前被 worker 认领，创建时间还要早半小时：耗时从 started_at 起算，
    // 分母只算真研究了的那 100 只（120 完成里有 20 只是复用，几乎不花时间）。
    // total_symbols 是预扫描剔除纯复用之后的队列长度，所以它比 completed 小是正常的。
    const startedAt = Date.now() / 1000 - 3_600
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-1',
      status: 'running',
      progress: 0.03,
      created_at: startedAt - 1_800,
      started_at: startedAt,
      metadata: {
        total_symbols: 1_000,
        completed_symbols: 120,
        skipped_symbols: 20,
        failed_symbols: 0,
        current_parallelism: 4,
        maximum_parallelism: 4,
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const pace = wrapper.get('[data-testid="pool-research-pace"]').text()
    expect(pace).toContain('已运行 1 小时')
    expect(pace).toContain('平均每只新研究标的 36.0 秒')
    expect(pace).toContain('剩余 900 只预计还需 9 小时')
    expect(pace).not.toContain('含排队')
  })

  it('keeps the estimate when most of the queue is reused results', async () => {
    // 2026-10-18 线上形状：1402 只待重算、3020 只复用直接计入 completed。
    // 拿 total − completed 会把剩余算成负数并夹到 0，「剩余预计」那一行就凭空消失了。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([
      { job_id: 'full-2', status: 'running', mode: 'full' },
    ])
    const startedAt = Date.now() / 1000 - 3_302
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'full-2',
      status: 'running',
      progress: 0.05,
      created_at: startedAt,
      started_at: startedAt,
      metadata: {
        total_symbols: 1_402,
        completed_symbols: 3_085,
        skipped_symbols: 3_020,
        failed_symbols: 2,
        current_parallelism: 4,
        maximum_parallelism: 4,
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const pace = wrapper.get('[data-testid="pool-research-pace"]').text()
    expect(pace).toContain('平均每只新研究标的 50.8 秒')
    expect(pace).toContain('剩余 1335 只预计还需')
  })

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

  describe('增量更新的工作量预估', () => {
    const estimate = {
      universe_symbols: 4417,
      pending_symbols: 112,
      reusable_symbols: 4305,
      rebuild: false,
      risk_trials: 3_000 as const,
      data_end: '2026-10-19',
    }

    it('explains the workload before the click, with the payload the click would send', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockResolvedValue(estimate)
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      const hint = wrapper.get('[data-testid="pool-research-estimate"]')
      expect(hint.text()).toBe('待重算 112 只 · 可复用 4305 只')
      expect(hint.attributes('title')).toContain('弱策略到期与上线后衰减的仍会重跑')
      expect(hint.attributes('title')).toContain('重研没有选出候选或新候选明显变差时保留旧策略')
      expect(api.fetchStrategyPoolResearchEstimate).toHaveBeenCalledWith(
        expect.objectContaining({ mode: 'full', rebuild: false, risk_trials: 3_000 }),
      )
    })

    it('re-estimates when a research parameter changes', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockResolvedValue(estimate)
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      await wrapper.get('[data-testid="pool-max-hold-days"]').setValue('30')
      await vi.waitFor(() => {
        expect(api.fetchStrategyPoolResearchEstimate).toHaveBeenLastCalledWith(
          expect.objectContaining({ max_hold_days: 30 }),
        )
      })
    })

    it('keeps the latest estimate when an older response arrives last', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      const resolvers: Array<(value: StrategyPoolResearchEstimate) => void> = []
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockImplementation(
        () => new Promise<StrategyPoolResearchEstimate>((resolve) => resolvers.push(resolve)),
      )
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      await wrapper.get('[data-testid="pool-max-hold-days"]').setValue('30')
      await flushPromises()
      expect(resolvers.length).toBeGreaterThan(1)

      // 新参数的响应先回、旧参数的后回：界面必须停在新参数的结果上。
      resolvers[resolvers.length - 1]!({ ...estimate, pending_symbols: 5, reusable_symbols: 4_400 })
      for (const resolve of resolvers.slice(0, -1)) {
        resolve({ ...estimate, pending_symbols: 112, reusable_symbols: 4_305 })
      }
      await flushPromises()

      expect(wrapper.get('[data-testid="pool-research-estimate"]').text())
        .toBe('待重算 5 只 · 可复用 4400 只')
    })

    it('names the day the deferred symbols come back on its own', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockResolvedValue({
        ...estimate,
        pending_symbols: 0,
        reusable_symbols: 4_305,
        deferred_symbols: 112,
        next_eligible_date: '2026-11-30',
      })
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      const hint = wrapper.get('[data-testid="pool-research-estimate"]')
      expect(hint.text())
        .toBe('没有待更新：4305 只可直接复用 · 112 只样本不足已排期（最早 2026-11-30）')
      expect(hint.attributes('title')).toContain('未满两年的排到「上市首日 + 730 天」')
    })

    it('says so when there is nothing to recompute', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockResolvedValue({
        ...estimate,
        pending_symbols: 0,
        reusable_symbols: 4417,
      })
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      expect(wrapper.get('[data-testid="pool-research-estimate"]').text())
        .toBe('没有待更新：4417 只可直接复用')
    })

    it('stays quiet while a pool job is running', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
        { job_id: 'full-1', mode: 'full', status: 'running', created_at: Date.now() / 1000 },
      ])
      vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
        job_id: 'full-1',
        status: 'running',
        progress: 0.01,
        metadata: { total_symbols: 151, finished_symbols: 12 },
      })
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockResolvedValue(estimate)
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      expect(api.fetchStrategyPoolResearchEstimate).not.toHaveBeenCalled()
      expect(wrapper.find('[data-testid="pool-research-estimate"]').exists()).toBe(false)
    })

    it('leaves the hint out when the estimate fails instead of showing a stale number', async () => {
      window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
      vi.mocked(api.fetchStrategyPoolResearchEstimate).mockRejectedValue(new Error('统计失败'))
      const wrapper = mount(StrategyPoolPage)
      await flushPromises()

      expect(wrapper.find('[data-testid="pool-research-estimate"]').exists()).toBe(false)
    })
  })
})
