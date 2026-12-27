import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'

import type { StrategyPoolEntry, StrategyPoolJobSummary } from '../types'
import StrategyPoolPage from './StrategyPoolPage.vue'
import {
  buySignal,
  entry,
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

describe('StrategyPoolPage 历史与持仓', () => {
  it('splits task history into research and signal-scan groups so long runs stay visible', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const rows = (mode: 'single' | 'signals', count: number): StrategyPoolJobSummary[] =>
      Array.from({ length: count }, (_, index) => ({
        job_id: `${mode}-${index}`,
        status: 'completed',
        mode,
        market: 'SH',
        code: `6000${String(index).padStart(2, '0')}`,
        created_at: index,
      }))
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([
      ...rows('signals', 8),
      ...rows('single', 8),
    ])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 后台跟踪每十分钟写一条扫描记录：不分组的话十条里十条是同一句话的扫描，
    // 跑了几小时的全市场重选一条都看不见。
    const groups = wrapper.findAll('.history-group')
    expect(groups).toHaveLength(2)
    expect(groups[0]?.text()).toContain('研究与重跑任务')
    expect(groups[0]?.findAll('.history-row')).toHaveLength(4)
    expect(groups[1]?.text()).toContain('当天信号扫描')
    expect(groups[1]?.findAll('.history-row')).toHaveLength(5)
    expect(wrapper.findAll('.history-row')).toHaveLength(9)
    expect(wrapper.text()).not.toContain('组合留出段验证')
    expect(wrapper.text()).not.toContain('载入结果')
  })

  it.each(['completed', 'cancelled'] as const)('shows research outcomes for %s tasks', async (status) => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'full-1',
      status,
      mode: 'full',
      created_at: 1_700_000_000,
      duration_seconds: 18_720,
      duration_includes_queue: false,
      completed_symbols: 3_498,
      skipped_symbols: 859,
      newly_researched_symbols: 2_639,
      failed_symbols: 10,
      total_symbols: 2_650,
      finished_symbols: 2_650,
      strategy_changes: {
        new_symbols: 12, retained_symbols: 37, drawdown_increased_symbols: 2,
        annual_return: { improved_symbols: 1, median_delta: 0.024,
          top: [{ market: 'SH', code: '600000', delta: 0.024 }] },
        sharpe: { improved_symbols: 0, median_delta: null, top: [] },
      },
      maximum_parallelism: 4,
      automatic: false,
    }])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const row = wrapper.get('[data-testid="pool-history-full-1"]').text()
    expect(row).toContain('全市场重选')
    expect(row).toContain(`${status === 'completed' ? '已完成' : '已取消'} · 耗时 5 小时 12 分钟`)
    // completed_symbols 把复用也算进去了，只说「3498 只完成」看不出真研究了几只。
    expect(row).toContain('研究队列 2650/2650 · 新研究 2639 · 复用 859')
    expect(row).toContain('新增可用 12 只 · 年化收益改善 1 只 · 夏普改善 0 只 · 保留原策略 37 只')
    const changes = wrapper.get('[data-testid="pool-history-full-1"] details')
    expect(changes.text()).toContain('+2.40 个百分点')
    expect(changes.text()).toContain('最大回撤扩大 2 只')
    expect(changes.get('a').attributes('href')).toContain('/strategy-pool/SH/600000')
    expect(row).not.toContain('3498/2650')
    expect(row).toContain('失败 10')
    expect(row).toContain('并行 4')
    expect(row).toContain('手动触发')
    expect(row).not.toContain('含排队')
  })

  it('marks durations that had to include queue time', async () => {
    // started_at 是 worker 认领时才写的；在那之前入库的任务只能从创建时间起算。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'full-old',
      status: 'cancelled',
      mode: 'full',
      created_at: 1_700_000_000,
      duration_seconds: 3_600,
      duration_includes_queue: true,
      newly_researched_symbols: 40,
      automatic: true,
    }])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const row = wrapper.get('[data-testid="pool-history-full-old"]').text()
    expect(row).toContain('已取消')
    expect(row).toContain('耗时 1 小时（含排队）')
    expect(row).toContain('自动触发')
  })

  it('summarizes recent task durations by mode above the history list', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobStats).mockResolvedValue({
      sample_limit: 60,
      modes: {
        full: {
          samples: 5,
          avg_duration_seconds: 3_000,
          median_duration_seconds: 2_400,
          started_at_samples: 3,
          throughput_samples: 6,
          avg_seconds_per_symbol: 40,
          median_seconds_per_symbol: 36,
          avg_parallelism: 3.5,
        },
        single: {
          samples: 0,
          avg_duration_seconds: null,
          median_duration_seconds: null,
          started_at_samples: 0,
          throughput_samples: 0,
          avg_seconds_per_symbol: null,
          median_seconds_per_symbol: null,
          avg_parallelism: null,
        },
        signals: {
          samples: 60,
          avg_duration_seconds: 30,
          median_duration_seconds: 26,
          started_at_samples: 60,
          throughput_samples: 60,
          avg_seconds_per_symbol: 13,
          median_seconds_per_symbol: 12,
          avg_parallelism: 1,
        },
        portfolio: {
          samples: 0,
          avg_duration_seconds: null,
          median_duration_seconds: null,
          started_at_samples: 0,
          throughput_samples: 0,
          avg_seconds_per_symbol: null,
          median_seconds_per_symbol: null,
          avg_parallelism: null,
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const stats = wrapper.get('[data-testid="pool-history-stats"]').text()
    expect(stats).toContain('全市场重选近 5 次完成耗时：中位 40 分钟 · 平均 50 分钟')
    expect(stats).toContain('每只新研究标的中位 36.0 秒（6 轮样本，平均并行 3.5）')
    expect(stats).toContain('信号扫描近 60 次中位 26.0 秒')
    expect(stats).not.toContain('单股重跑')
    const note = wrapper.get('[data-testid="pool-history-stats-note"]').text()
    expect(note).toContain('每种任务各取最近 60 次终态记录')
    expect(note).toContain('其中 2 次全市场重选没有记录开始时间')
  })

  it('says why there is no average completion time when no full run finished', async () => {
    // 2026-10-18 线上形状：最近 60 次全市场终态里没有一次 completed（全是失败/取消），
    // 「平均完成耗时」那一行整条消失，用户读到的是「统计坏了」而不是「没有可平均的样本」。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobStats).mockResolvedValue({
      sample_limit: 60,
      modes: {
        full: {
          samples: 0, avg_duration_seconds: null, median_duration_seconds: null,
          started_at_samples: 0, throughput_samples: 36,
          avg_seconds_per_symbol: 674.3, median_seconds_per_symbol: 659.6, avg_parallelism: 2.1,
        },
        single: {
          samples: 0, avg_duration_seconds: null, median_duration_seconds: null,
          started_at_samples: 0, throughput_samples: 0,
          avg_seconds_per_symbol: null, median_seconds_per_symbol: null, avg_parallelism: null,
        },
        signals: {
          samples: 60, avg_duration_seconds: 24.1, median_duration_seconds: 22.3,
          started_at_samples: 60, throughput_samples: 60,
          avg_seconds_per_symbol: 12.4, median_seconds_per_symbol: 10.5, avg_parallelism: 4,
        },
        portfolio: {
          samples: 0, avg_duration_seconds: null, median_duration_seconds: null,
          started_at_samples: 0, throughput_samples: 0,
          avg_seconds_per_symbol: null, median_seconds_per_symbol: null, avg_parallelism: null,
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const stats = wrapper.get('[data-testid="pool-history-stats"]').text()
    expect(stats).toContain('最近 60 次终态里没有一次正常完成')
    expect(stats).not.toContain('完成耗时：中位')
    // 每只新研究标的的耗时仍然给得出：被取消的半截轮次只进这一项。
    expect(stats).toContain('每只新研究标的中位 11 分钟（36 轮样本，平均并行 2.1）')
  })

  it('shows task history timestamps in China time, not the browser zone', async () => {
    // created_at 是后端 `_now()` 落库时去掉 tzinfo 的裸 UTC 串。按浏览器时区解释会整体
    // 差 8 小时，和站内其它走 formatChinaTimestamp 的位置也对不上。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'job-utc',
      status: 'completed',
      mode: 'signals',
      created_at: '2026-10-01T01:00:00',
    }])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const row = wrapper.get('.history-row')
    expect(row.text()).toContain('2026-10-01 09:00:00')
    expect(row.text()).not.toContain('01:00:00')
  })

  it('shows simulated current holdings in a separate panel from daily signal status', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [{ ...buySignal, status: 'sell', signal_type: 'sell' }],
        states: [{ ...buySignal, status: 'sell' }],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{
            market: 'SH',
            code: '600000',
            name: '浦发银行',
            holding_return_pct: 0.12,
          }],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('持仓中 1')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('SH600000 · 浦发银行')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('今日触发卖出 · 下一交易日卖出')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('当前持仓收益 +12.00%')
    expect(wrapper.get('[data-testid="pool-holding-return-600000"]').text()).toContain('+12.00%')
    expect(wrapper.get('[data-testid="pool-holding-return-600001"]').text()).toBe('—')
    // 信号行只给全区间口径，与排序口径一致；验证段指标不再混进来。
    const sellPanel = wrapper.get('[data-testid="pool-sell-signals"]').text()
    expect(sellPanel).toContain('全区间年化 19.00%')
    expect(sellPanel).toContain('全区间夏普 1.25')
    expect(sellPanel).not.toContain('验证收益')
    expect(sellPanel).not.toContain('验证年化')
    expect(sellPanel).not.toContain('留出收益')
    expect(sellPanel).not.toContain('交易数 验证')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).not.toContain('成本')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).not.toContain('浮盈')
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('持仓中')
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('触发卖出')
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).not.toContain('空仓')
  })

  it('merges a rule sell and a same-day risk exit for the same stock', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-merged',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [{ ...buySignal, status: 'sell', signal_type: 'sell' }],
        states: [{ ...buySignal, status: 'sell' }],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{
            market: 'SH',
            code: '600000',
            name: '浦发银行',
            holding_return_pct: 0.12,
            pending_exit_reason: '移动止盈',
            pending_exit_risk_trigger: 'trailing_stop',
            pending_exit_signal_date: '2026-10-01',
          }],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 同日卖出规则与移动止盈对同一只票都成立：执行上只是一笔清仓，面板只留一行。
    const panel = wrapper.get('[data-testid="pool-sell-signals"]')
    expect(panel.findAll('.signal-row')).toHaveLength(1)
    expect(panel.get('h2').text()).toContain('1')
    expect(panel.text()).toContain('卖出规则触发')
    expect(panel.text()).toContain('同日触发移动止盈')
    expect(panel.text()).not.toContain('下一交易日开盘待成交')
  })

  it('labels a risk exit by the day it triggered and the day it filled', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolFocus).mockResolvedValue([
      { market: 'SH', code: '600001', name: '在途止损' },
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-risk',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [{ ...signalFor('600001'), signal_type: 'buy' }, { ...signalFor('600000'), signal_type: 'buy' }],
        sell_signals: [],
        states: [
          { ...signalFor('600001'), status: 'buy' },
          { ...signalFor('600000'), status: 'flat' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{
            market: 'SH',
            code: '600001',
            name: '在途止损',
            status: 'held',
            holding_return_pct: -0.06,
            pending_exit_reason: '止损',
            pending_exit_signal_date: '2026-10-01',
            pending_exit_risk_trigger: 'stop_loss',
            stop_loss_price: 9,
            trailing_stop_price: 11.4,
            take_profit_price: null,
            risk_level_as_of: '2026-10-01',
            max_hold_days: 20,
            max_hold_days_left: 3,
            max_hold_expiry_date: '2026-10-28',
          }],
          risk_exit_signals: [{
            market: 'SH',
            code: '600000',
            name: '浦发银行',
            reason: '止损',
            risk_trigger: 'stop_loss',
            signal_date: '2026-09-30',
            date: '2026-10-01',
            price: 10,
            trade_return_pct: -0.08,
          }, { market: 'SH', code: '600001', name: '在途止损', reason: '止损', signal_date: '2026-09-30', date: '2026-10-01' }],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 昨收触发、今开成交：挂单在途那天它仍是持仓，标签要说清是哪条线、按哪天的数据算。
    const holdings = wrapper.get('[data-testid="pool-current-holdings"]')
    expect(holdings.text()).toContain('今日触发止损 · 下一交易日开盘卖出')
    expect(holdings.get('[data-testid="pool-holding-risk-600001"]').text()).toBe(
      '止损 9.00 · 移动止盈 11.40（截至 2026-10-01 收盘） · 2026-10-28 到期 · 还剩 3 个交易日',
    )

    const buys = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(buys.text()).not.toContain('600001')
    expect(buys.text()).toContain('600000')

    const sells = wrapper.get('[data-testid="pool-sell-signals"]')
    expect(sells.text()).not.toContain('2026-09-30 收盘触发止损')
    expect(sells.text()).not.toContain('本次持仓收益 -8.00%')
    // 触发日当天就要看到卖出信号：成交前它只挂在持仓行的 pending_exit_* 上。
    expect(sells.text()).toContain('2026-10-01 收盘触发止损 · 下一交易日开盘待成交')
    expect(sells.text()).toContain('当前持仓收益 -6.00%')
    expect(sells.text()).not.toContain('按风控成交规则处理')
    // 面板标题不能再说「当天触发卖出」：风控退出是昨天收盘触发、今天开盘成交。
    expect(sells.text()).toContain('卖出规则与风控退出 1')
    // 标题行保持一行，完整口径放在日期说明的悬停提示里。
    const sellCaption = sells.get('small')
    expect(sellCaption.text()).toContain('2026-10-01')
    expect(sellCaption.attributes('title')).toBe('2026-10-01 收盘判定卖出规则 · 风控退出在下一交易日开盘成交')
    expect(wrapper.text()).toContain('止损、止盈、移动止盈走同一条口径')

    // 三个状态并列：风控触发日仍持仓、买入规则照常成立、卖出（次日开盘执行）。
    for (const testid of ['pool-row-600001', 'focus-row-600001']) {
      const row = wrapper.get(`[data-testid="${testid}"]`)
      expect(row.text()).toContain('持仓中')
      expect(row.text()).toContain('触发买入')
      expect(row.text()).toContain('触发卖出')
    }
    // 成交日已不在持仓：只剩卖出，不能凭空多一个持仓徽章。
    const exited = wrapper.get('[data-testid="pool-row-600000"]')
    expect(exited.text()).not.toContain('触发卖出')
    expect(exited.text()).not.toContain('持仓中')
  })

  it('shows confirmed holdings and their signal badge when the per-stock snapshot is incomplete', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-partial',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: false,
        as_of_date: '2026-10-01',
        buy_signals: [buySignal],
        sell_signals: [],
        states: [buySignal],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          failed_symbols: 7,
          holdings: [{
            market: 'SH',
            code: '600000',
            name: '浦发银行',
            status: 'held',
            holding_return_pct: 0.05,
          }],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const holdings = wrapper.get('[data-testid="pool-current-holdings"]')
    expect(holdings.text()).toContain('持仓中 1')
    expect(holdings.text()).toContain('SH600000 · 浦发银行')
    expect(holdings.text()).toContain('当前持仓收益 +5.00%')
    expect(holdings.text()).toContain('有 7 个标的未能确认')
    const buySignals = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(buySignals.text()).toContain('当前持仓收益 +5.00%')
    expect(buySignals.text()).toContain('买入信号触发')
  })

  it('keeps an incomplete empty snapshot distinct from a confirmed no-holdings result', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-empty-partial',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: false,
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [],
        states: [],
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

    const holdings = wrapper.get('[data-testid="pool-current-holdings"]')
    expect(holdings.text()).toContain('结果不完整')
    expect(holdings.text()).not.toContain('当前没有仍处于持仓状态的标的')
  })

  it('does not show holdings from an unavailable portfolio even when they are present in the payload', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signal-unavailable',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: false,
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [],
        states: [],
        model_portfolio: {
          available: false,
          reason: '策略持仓计算失败',
          holdings: [{ market: 'SH', code: '600000', name: '不应显示' }],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const holdings = wrapper.get('[data-testid="pool-current-holdings"]')
    expect(holdings.text()).toContain('策略持仓计算失败')
    expect(holdings.text()).not.toContain('不应显示')
  })

  it('paginates each daily signal and holding panel by ten rows', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const signals = Array.from({ length: 12 }, (_value, index) => {
      const code = String(620000 + index)
      return {
        ...buySignal,
        code,
        name: `测试${code}`,
        symbol: `SH${code}`,
        candidate_id: `candidate-${code}`,
      }
    })
    const riskExits = Array.from({ length: 2 }, (_value, index) => ({
      market: 'SH',
      code: `61000${index}`,
      name: `风控标的${index}`,
      date: '2026-10-01',
      risk_trigger: 'stop_loss',
      reason: '止损',
      trade_return_pct: -0.08,
    }))
    const holdings = Array.from({ length: 12 }, (_value, index) => {
      const code = String(600000 + index)
      return {
        market: 'SH' as const,
        code,
        name: `持仓标的${index}`,
        status: 'held' as const,
        holding_return_pct: index / 100,
      }
    })
    // 卖出规则只对持仓可执行：用同一批持仓代码构造卖出信号，面板才会完整分页。
    const sellSignals = holdings.map((holding) => ({
      ...buySignal,
      code: holding.code,
      name: holding.name,
      symbol: `SH${holding.code}`,
      candidate_id: `candidate-${holding.code}`,
      status: 'sell' as const,
      signal_type: 'sell' as const,
    }))
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValueOnce([{
      job_id: 'signals-paged',
      status: 'completed',
      mode: 'signals',
      objective: 'annual_return',
      created_at: Date.now() / 1000,
    }])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'signals-paged',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: signals,
        sell_signals: sellSignals,
        states: [
          { ...buySignal, status: 'flat' },
          { ...buySignal, code: '600001', symbol: 'SH600001', candidate_id: 'candidate-600001', status: 'flat' },
        ],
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
          holdings,
          risk_exit_signals: riskExits,
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.findAll('[data-testid="pool-buy-signals"] .signal-row')).toHaveLength(10)
    expect(wrapper.findAll('[data-testid="pool-sell-signals"] .signal-row')).toHaveLength(10)
    expect(wrapper.findAll('[data-testid="pool-current-holdings"] .signal-row')).toHaveLength(10)

    await wrapper.get('[data-testid="pool-buy-pagination"] button:last-child').trigger('click')
    await wrapper.get('[data-testid="pool-sell-pagination"] button:last-child').trigger('click')
    await wrapper.get('[data-testid="pool-holdings-pagination"] button:last-child').trigger('click')

    expect(wrapper.findAll('[data-testid="pool-buy-signals"] .signal-row')).toHaveLength(2)
    expect(wrapper.findAll('[data-testid="pool-sell-signals"] .signal-row')).toHaveLength(2)
    expect(wrapper.findAll('[data-testid="pool-current-holdings"] .signal-row')).toHaveLength(2)
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('当前持仓收益 +10.00%')
  })

  it('replaces a legacy five-slot signal snapshot before showing per-stock holdings', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{
      job_id: 'legacy-signals',
      mode: 'signals',
      status: 'completed',
      objective: 'annual_return',
      created_at: '2026-10-01T10:00:00+08:00',
    }])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValueOnce({
      job_id: 'legacy-signals',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        as_of_date: '2026-10-01',
        buy_signals: [],
        sell_signals: [],
        states: [],
        model_portfolio: {
          available: true,
          holdings: [{ market: 'SH', code: '600000', name: '旧版组合持仓' }],
          risk_exit_signals: [],
        },
      },
    })

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).not.toContain('旧版组合持仓')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('当前历史结果没有逐股持仓快照')
  })


  it('ignores entries from an objective the user already switched away from', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    let resolveSharpe: ((rows: StrategyPoolEntry[]) => void) | null = null
    vi.mocked(api.fetchStrategyPoolEntries).mockImplementation((objective) => {
      if (objective === 'sharpe') {
        return new Promise<StrategyPoolEntry[]>((resolve) => { resolveSharpe = resolve })
      }
      return Promise.resolve([entry('600000', 0.2)])
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    await wrapper.get('[data-testid="pool-objective"]').setValue('sharpe')
    await wrapper.get('[data-testid="pool-objective"]').setValue('annual_return')
    await flushPromises()

    // 旧目标的响应晚到，不能覆盖已经切回的年度收益列表。
    resolveSharpe!([entry('600009', 0.9)])
    await flushPromises()

    expect(wrapper.text()).toContain('600000')
    expect(wrapper.text()).not.toContain('600009')
  })
})
