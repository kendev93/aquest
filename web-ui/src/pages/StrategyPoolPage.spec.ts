import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'

import type { StrategyPoolEntry, StrategyPoolJobSummary } from '../types'
import StrategyPoolPage from './StrategyPoolPage.vue'
import {
  buySignal,
  entry,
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

describe('StrategyPoolPage', () => {
  it('requires a first objective choice, persists it, and shows current signal groups', async () => {
    const wrapper = mount(StrategyPoolPage)

    expect(wrapper.get('[data-testid="strategy-pool-first-choice"]').text()).toContain('关注年化收益')
    await wrapper.get('[data-testid="pool-select-annual"]').trigger('click')
    await flushPromises()

    expect(window.localStorage.getItem('aquest.strategy-pool.objective')).toBe('annual_return')
    expect(api.createStrategyPoolJob).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain('SH600000')
    expect(wrapper.get('[data-testid="pool-sell-signals"]').text()).toContain('当前没有卖出条件')
  })

  it('keeps already-held symbols out of the buy panel and explains the filtered count', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const held = signalFor('600000')
    const fresh = signalFor('600001')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [held, fresh],
        sell_signals: [],
        states: [held, fresh],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{
            market: 'SH', code: '600000', size: 100,
            entry_date: '2026-09-01', entry_price: 10, close: 11,
          }],
          risk_exit_signals: [],
        },
      },
    } as never)

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const panel = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(panel.text()).not.toContain('SH600000')
    expect(panel.text()).toContain('SH600001')
    expect(panel.text()).toContain('1 只已持仓未列入')

    // 开关默认关闭；勾选后显示全部买入信号，过滤说明同步消失。
    await wrapper.get('[data-testid="pool-buy-show-held"]').setValue(true)
    expect(panel.text()).toContain('SH600000')
    expect(panel.text()).not.toContain('只已持仓未列入')
  })

  it('keeps unheld symbols out of the sell panel and explains the filtered count', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const held = { ...signalFor('600000'), status: 'sell' as const, signal_type: 'sell' as const }
    const flat = { ...signalFor('600001'), status: 'sell' as const, signal_type: 'sell' as const }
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
        sell_signals: [held, flat],
        states: [held, flat],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{
            market: 'SH', code: '600000', size: 100,
            entry_date: '2026-09-01', entry_price: 10, close: 11,
          }],
          risk_exit_signals: [],
        },
      },
    } as never)

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const panel = wrapper.get('[data-testid="pool-sell-signals"]')
    expect(panel.text()).toContain('SH600000')
    expect(panel.text()).not.toContain('SH600001')
    expect(panel.text()).toContain('1 只未持仓未列入')

    // 开关默认关闭；勾选后显示全部卖出信号，过滤说明同步消失。
    await wrapper.get('[data-testid="pool-sell-show-unheld"]').setValue(true)
    expect(panel.text()).toContain('SH600001')
    expect(panel.text()).not.toContain('只未持仓未列入')
  })

  it('links every signal and holding row to its strategy detail', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const buy = signalFor('600000')
    const sell = signalFor('600001')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [buy],
        sell_signals: [sell],
        states: [buy, sell],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          // 风控行来自「已触发、下一交易日待成交」的持仓（pending_exit_*），不是历史成交记录。
          holdings: [{
            market: 'SH',
            code: '600002',
            name: '持仓股',
            status: 'held',
            holding_return_pct: -0.02,
            pending_exit_reason: '止损',
            pending_exit_risk_trigger: 'stop_loss',
            pending_exit_signal_date: '2026-10-01',
          }, {
            market: 'SH',
            code: '600001',
            name: '卖出股',
            status: 'held',
            holding_return_pct: 0.04,
          }],
          risk_exit_signals: [],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 每行都能进详情，地址与表格同源：目标 + 当前列表状态，返回时回到原视图。
    const href = (testid: string) => wrapper.get(`[data-testid="${testid}"]`).attributes('href')
    for (const [testid, code] of [
      ['pool-buy-detail-600000', '600000'],
      ['pool-sell-rule-detail-600001', '600001'],
      ['pool-sell-risk-detail-600002', '600002'],
      ['pool-holding-detail-600002', '600002'],
    ] as const) {
      expect(href(testid)).toMatch(new RegExp(`^/strategy-pool/SH/${code}\\?objective=annual_return&list=`))
      expect(wrapper.get(`[data-testid="${testid}"]`).text()).toBe('详情')
    }
    // 关注与详情是同一行的两个动作，不能各占一行。
    for (const panel of ['pool-buy-signals', 'pool-current-holdings']) {
      const actions = wrapper.get(`[data-testid="${panel}"] .signal-actions`)
      expect(actions.findAll('button, a')).toHaveLength(2)
    }
  })

  it('shows the valid strategy count next to the pool size', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([
      entry('600000', 0.24),
      { ...entry('600001', 0.12), active_candidate: null, status: 'no_strategy' },
    ])
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-valid-strategy-count"]').text()).toBe('有效策略数 1')
  })

  it('explains when the latest trading day has no synced bars yet', async () => {
    // 周末重跑时如果上一交易日的行情还没同步，扫描日会落在更早的一天；
    // 只说日期而不说缺口，用户只会以为信号日期错了。
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-22',
        data_lag: { expected_session: '2026-10-23', scanned_session: '2026-10-22' },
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

    const notice = wrapper.get('[data-testid="pool-signal-lag"]').text()
    expect(notice).toContain('2026-10-23 的行情尚未同步')
    expect(notice).toContain('2026-10-22 扫描')
  })

  it('hides same-day buy when the sell rule also fires', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const other = signalFor('600001')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1', status: 'completed', result: {
        mode: 'signals', objective: 'annual_return', as_of_date: '2026-10-01',
        holding_scope: 'per_stock_strategy', holding_snapshot_complete: true,
        buy_signals: [buySignal, other], sell_signals: [{ ...buySignal, status: 'sell', signal_type: 'sell' }],
        states: [buySignal, other], model_portfolio: { available: true, holdings: [], risk_exit_signals: [] },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    const buys = wrapper.get('[data-testid="pool-buy-signals"]')
    expect(buys.text()).toContain('600001')
    expect(buys.text()).not.toContain('600000')
    // 卖出规则确实触发，但该标的当前空仓：面板不把它列为可执行卖出。
    const sells = wrapper.get('[data-testid="pool-sell-signals"]')
    expect(sells.text()).not.toContain('600000')
    expect(sells.text()).toContain('1 只未持仓未列入')
    expect(sells.text()).toContain('当前触发卖出的 1 只均未持仓')
    expect(buys.text()).toContain('触发买入 1')
  })

  it('shows full-period quality metrics on buy, sell and holding rows', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: [signalFor('600001')],
        sell_signals: [],
        states: [signalFor('600001')],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [
            {
              market: 'SH',
              code: '600000',
              name: '测试600000',
              status: 'held',
              holding_return_pct: 0.05,
            },
          ],
          risk_exit_signals: [{ market: 'SH', code: '600000', signal_date: '2026-09-30', date: '2026-10-01', reason: '止损' }],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 质量指标统一取条目的全区间口径（与表格一致），跟踪来源的行也能显示
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain('全区间胜率 55.00%')
    expect(wrapper.get('[data-testid="pool-current-holdings"]').text()).toContain('平均持仓 12.5 天')
  })

  it('sorts buy and sell signal rows by full-period payoff ratio, win rate and annualized return', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    // 跟踪增量路径返回的信号行不带指标，顺序是证券代码升序；排序只能靠条目表补全区间口径。
    // SH600003 没有全区间指标，按指标排序时落到末尾。四组指标刻意排成互相不同的顺序：
    // 累计收益（600000 最高）与年化（600002 最高）必须能被区分开。
    const qualityEntries = [
      entryWithQuality('600000', { win_rate: 0.4, payoff_ratio: 3, total_return: 0.9, annual_return: 0.2 }),
      entryWithQuality('600001', { win_rate: 0.7, payoff_ratio: 1, total_return: 0.3, annual_return: 0.1 }),
      entryWithQuality('600002', { win_rate: 0.55, payoff_ratio: 2, total_return: 0.2, annual_return: 0.3 }),
    ]
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([...qualityEntries, ...qualityEntries.map((row) => ({ ...row, market: 'SZ' as const }))])
    const codes = ['600003', '600000', '600001', '600002']
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: codes.map((code) => ({ ...signalFor(code), market: 'SZ' as const, symbol: `SZ${code}` })),
        sell_signals: codes.map((code) => ({ ...signalFor(code), status: 'sell', signal_type: 'sell' })),
        states: codes.map((code) => ({ ...signalFor(code), status: 'flat' })),
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: codes.map((code) => ({
            market: 'SH',
            code,
            name: `测试${code}`,
            status: 'held',
            holding_return_pct: 0.01,
          })),
          risk_exit_signals: [],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const rowSymbols = (testid: string) => wrapper
      .findAll(`[data-testid="${testid}"] .signal-row`)
      .map((row) => row.text().slice(0, 8))
    const returned = ['SH600003', 'SH600000', 'SH600001', 'SH600002']
    expect(rowSymbols('pool-buy-signals')).toEqual(returned.map((code) => code.replace('SH', 'SZ')))
    expect(rowSymbols('pool-current-holdings')).toEqual(returned)

    const sort = wrapper.get('[data-testid="pool-signal-sort"]')
    await sort.setValue('payoff_ratio')
    expect(rowSymbols('pool-buy-signals')).toEqual(['SZ600000', 'SZ600002', 'SZ600001', 'SZ600003'])
    expect(rowSymbols('pool-sell-signals')).toEqual(['SH600000', 'SH600002', 'SH600001', 'SH600003'])
    // 持仓面板跟着同一个排序，不再是固定的 API 顺序。
    expect(rowSymbols('pool-current-holdings')).toEqual([
      'SH600000',
      'SH600002',
      'SH600001',
      'SH600003',
    ])

    await sort.setValue('win_rate')
    expect(rowSymbols('pool-buy-signals')).toEqual(['SZ600001', 'SZ600002', 'SZ600000', 'SZ600003'])
    const simulationLink = wrapper.get('[data-testid="pool-signal-controls"] [data-testid="pool-simulations"]')
    expect(simulationLink.text()).toBe('模拟盘')
    const createHref = simulationLink.attributes('href')
    expect(new URL(createHref ?? '', window.location.origin).searchParams.get('ranking')).toBe('win_rate')

    await sort.setValue('annual_return')
    // 按年化而不是累计收益：600002 年化最高，累计最高的 600000 只排第二。
    expect(rowSymbols('pool-buy-signals')).toEqual(['SZ600002', 'SZ600000', 'SZ600001', 'SZ600003'])

    await sort.setValue('default')
    expect(rowSymbols('pool-buy-signals')).toEqual(returned.map((code) => code.replace('SH', 'SZ')))
  })
  it('ranks the composite sort by the average of the four in-list ranks', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    // 四组指标刻意排成「每项冠军都不同」：年化 600000、盈亏比 600001、胜率 600003、夏普 600002。
    // 600002 三项第二、夏普第一，任何一个单项档都给不了它头名以外的位置，综合名次平均以后它最高。
    const qualityEntries = [
      entryWithQuality('600000', { annual_return: 0.3, win_rate: 0.5, payoff_ratio: 1, sharpe: 1.3 }),
      entryWithQuality('600001', { annual_return: 0.1, win_rate: 0.4, payoff_ratio: 3, sharpe: 1.8 }),
      entryWithQuality('600002', { annual_return: 0.25, win_rate: 0.6, payoff_ratio: 2, sharpe: 2.6 }),
      entryWithQuality('600003', { annual_return: 0.15, win_rate: 0.8, payoff_ratio: 0.5, sharpe: 0.9 }),
    ]
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([...qualityEntries, ...qualityEntries.map((row) => ({ ...row, market: 'SZ' as const }))])
    // 600004 没有条目，也就拿不出任何全区间指标：凑不齐四项就没有综合名次，排到最后。
    const codes = ['600004', '600000', '600001', '600002', '600003']
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-1',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-10-01',
        buy_signals: codes.map((code) => ({ ...signalFor(code), market: 'SZ' as const, symbol: `SZ${code}` })),
        sell_signals: codes.map((code) => ({ ...signalFor(code), status: 'sell', signal_type: 'sell' })),
        states: codes.map((code) => ({ ...signalFor(code), status: 'flat' })),
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: codes.map((code) => ({
            market: 'SH',
            code,
            name: `测试${code}`,
            status: 'held',
            holding_return_pct: 0.01,
          })),
          risk_exit_signals: [],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const rowSymbols = (testid: string) => wrapper
      .findAll(`[data-testid="${testid}"] .signal-row`)
      .map((row) => row.text().slice(0, 8))
    const expected = ['SH600002', 'SH600000', 'SH600001', 'SH600003', 'SH600004']

    const sort = wrapper.get('[data-testid="pool-signal-sort"]')
    // 这一档是加在四个单项档旁边的，不是替换：下拉里必须仍然看得见每一项。
    expect(Array.from(sort.findAll('option')).map((option) => option.text())).toEqual([
      '默认顺序（关注置顶）',
      '全区间胜率 高→低',
      '全区间盈亏比 高→低',
      '全区间年化收益 高→低',
      '全区间夏普 高→低',
      '综合（全区间 年化·夏普·胜率·盈亏比 名次平均）',
    ])

    await sort.setValue('composite')
    // 四项名次平均：600002 0.75 > 600000 0.50 > 600001 0.42 > 600003 0.33。
    // 只算三项时末位是 600001、倒数第二是 600003；把夏普计入以后两者换位——600003 夏普垫底、
    // 600001 夏普第二。这个换位就是第四项确实参与计算的证据。
    expect(rowSymbols('pool-buy-signals')).toEqual(expected.map((code) => code.replace('SH', 'SZ')))
    expect(rowSymbols('pool-sell-signals')).toEqual(expected)
    expect(rowSymbols('pool-current-holdings')).toEqual(expected)

    // 单项档各自把各自的冠军抬到第一，用来证明综合档不是在复现其中任何一档。
    await sort.setValue('annual_return')
    expect(rowSymbols('pool-buy-signals')[0]).toBe('SZ600000')
    await sort.setValue('payoff_ratio')
    expect(rowSymbols('pool-buy-signals')[0]).toBe('SZ600001')
    await sort.setValue('win_rate')
    expect(rowSymbols('pool-buy-signals')[0]).toBe('SZ600003')
    await sort.setValue('sharpe')
    expect(rowSymbols('pool-buy-signals')[0]).toBe('SZ600002')
  })
  it('gives risk exits and rule sells the same full-period metric string, sharpe included', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    // 行内那段全区间口径来自条目表：风控行是引擎的宽松对象、跟踪返回的规则行也不带指标，
    // 两边都只能按代码去条目表取同一份数，否则同一个策略在两行里显示的口径会不一样。
    const quality = {
      annual_return: 0.285,
      sharpe: 1.9,
      win_rate: 0.619,
      payoff_ratio: 4.5,
      avg_holding_days: 21.2,
    }
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([
      entryWithQuality('600000', quality),
      entryWithQuality('600001', quality),
      entryWithQuality('600002', quality),
    ])
    vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
      job_id: 'signal-unified',
      status: 'completed',
      result: {
        mode: 'signals',
        objective: 'annual_return',
        holding_scope: 'per_stock_strategy',
        holding_snapshot_complete: true,
        as_of_date: '2026-11-03',
        buy_signals: [{ ...signalFor('600002'), signal_type: 'buy' }],
        sell_signals: [{ ...signalFor('600001'), status: 'sell', signal_type: 'sell' }],
        states: [
          { ...signalFor('600001'), status: 'sell' },
          { ...signalFor('600000'), status: 'flat' },
        ],
        model_portfolio: {
          available: true,
          holding_scope: 'per_stock_strategy',
          holdings: [{ market: 'SH', code: '600000', name: '测试600000', status: 'held', holding_return_pct: 0.115, pending_exit_reason: '止盈', pending_exit_signal_date: '2026-11-03', pending_exit_risk_trigger: 'take_profit' }, {
            market: 'SH',
            code: '600001',
            name: '测试600001',
            status: 'held',
            holding_return_pct: 0.031,
          }],
          risk_exit_signals: [{
            market: 'SH',
            code: '600000',
            name: '测试600000',
            reason: '止盈',
            risk_trigger: 'take_profit',
            signal_date: '2026-11-02',
            date: '2026-11-03',
            trade_return_pct: 0.115,
          }],
        },
      },
    })
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const metrics = '全区间年化 28.50% · 全区间夏普 1.90 · 全区间胜率 61.90% · 全区间盈亏比 4.50 · 平均持仓 21.2 天'
    const sells = wrapper.get('[data-testid="pool-sell-signals"]')
    // 成交的风控行与规则行给出同一段全区间口径，差别只在触发说明与收益的口径标签。
    expect(sells.text()).toContain(`2026-11-03 收盘触发止盈 · 下一交易日开盘待成交 · 当前持仓收益 +11.50% · ${metrics}`)
    expect(sells.text()).toContain('卖出规则触发 · 下一交易日执行 · 当前持仓收益 +3.10%')
    // 规则行在持仓收益之后还夹一段研究分段指标，所以指标串单独断言它出现了，不比顺序。
    expect(sells.text()).toContain(metrics)
    // 买入行同样带上夏普，三个面板共用一条拼接规则。
    expect(wrapper.get('[data-testid="pool-buy-signals"]').text()).toContain(
      '全区间夏普 1.90',
    )
  })

  it('switches the saved objective and lets metric sorting change only the table view', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    await wrapper.get('[data-testid="pool-objective"]').setValue('sharpe')
    await flushPromises()
    expect(window.localStorage.getItem('aquest.strategy-pool.objective')).toBe('sharpe')
    expect(api.fetchStrategyPoolEntries).toHaveBeenCalledWith('sharpe')

    await wrapper.get('thead button').trigger('click')
    expect(wrapper.findAll('tbody tr')[0]?.text()).toContain('600000')
  })

  it('ranks post-launch returns off the same objective-scoped list the table reads', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const withWindow = (code: string, post: number, benchmark: number) => ({
      ...entry(code, 0.2),
      tracking: { version_id: `v-${code}` },
      tracking_status: 'ready',
      tracking_as_of_date: '2026-10-01',
      created_return: post / 2,
      post_launch_return: post,
      post_launch_benchmark_return: benchmark,
      post_launch_days: 40,
      post_launch_has_data: true,
    })
    vi.mocked(api.fetchStrategyPoolEntries).mockImplementation(async (objective) =>
      objective === 'sharpe'
        ? [withWindow('600009', 0.02, 0.3)]
        : [withWindow('600000', 0.3, 0.1), withWindow('600001', 0.5, -0.2)])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const board = wrapper.get('[data-testid="pool-post-launch-board"]')
    expect(board.findAll('tbody tr')[0].text()).toContain('600001')
    expect(board.text()).toContain('50.00%')
    expect(board.text()).toContain('+70.00%')
    // 位置：特别关注之后、全市场状态表之前——它是概览，不是另一张全量清单。
    expect(
      wrapper
        .findAll('[data-testid="pool-focus-section"], [data-testid="pool-post-launch-board"], [data-testid="pool-entry-table-section"]')
        .map((node) => node.attributes('data-testid')),
    ).toEqual(['pool-focus-section', 'pool-post-launch-board', 'pool-entry-table-section'])

    // 换目标要跟着换：上线后窗口是「当前生效版本」的，两个目标各自一条榜。
    await wrapper.get('[data-testid="pool-objective"]').setValue('sharpe')
    await flushPromises()
    expect(wrapper.get('[data-testid="pool-post-launch-board"]').findAll('tbody tr')[0].text()).toContain('600009')
  })

  it('cycles a metric column through 高→低, 低→高 and back to the status grouping', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    // 全区间收益：600000 = 0.72，600001 = 0.36；默认档按状态分组，600000 触发买入在前。
    const rowCodes = () => wrapper
      .findAll('[data-testid^="pool-row-"]')
      .map((row) => row.attributes('data-testid')?.replace('pool-row-', ''))
    const sortButton = () => wrapper.get('[data-testid="pool-sort-strategy_return"]')

    expect(sortButton().text()).toBe('策略收益')
    expect(rowCodes()).toEqual(['600000', '600001'])

    await sortButton().trigger('click')
    expect(sortButton().text()).toBe('策略收益 ↓')
    expect(rowCodes()).toEqual(['600000', '600001'])

    await sortButton().trigger('click')
    expect(sortButton().text()).toBe('策略收益 ↑')
    expect(rowCodes()).toEqual(['600001', '600000'])

    await sortButton().trigger('click')
    expect(sortButton().text()).toBe('策略收益')
    expect(rowCodes()).toEqual(['600000', '600001'])
  })

  it('sorts the focused group independently of the market table', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    vi.mocked(api.fetchFocusGroups).mockResolvedValue([{ id: 'default', name: '默认分组', items: [
      { market: 'SH', code: '600000', name: '测试600000' },
      { market: 'SH', code: '600001', name: '测试600001' },
    ] }])
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()
    const focused = () => wrapper.findAll('[data-testid^="focus-row-"]').map((row) => row.attributes('data-testid'))
    const market = () => wrapper.findAll('[data-testid^="pool-row-"]').map((row) => row.attributes('data-testid'))
    const original = market()
    const sort = wrapper.get('[data-testid="focus-sort-strategy_return"]')
    await sort.trigger('click')
    expect(focused()).toEqual(['focus-row-600000', 'focus-row-600001'])
    await sort.trigger('click')
    expect(focused()).toEqual(['focus-row-600001', 'focus-row-600000'])
    expect(market()).toEqual(original)
    await sort.trigger('click')
    expect(sort.text()).toBe('策略收益')
  })

  it('restores the ascending direction from the list query so 返回 keeps the column order', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    window.history.replaceState({}, '', '/strategy-pool?objective=annual_return&sort=strategy_return&dir=asc')
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-sort-strategy_return"]').text()).toBe('策略收益 ↑')
    expect(wrapper.findAll('[data-testid^="pool-row-"]')[0]?.attributes('data-testid'))
      .toBe('pool-row-600001')
    // 进详情时把方向一起带过去，返回列表不会掉回高→低。
    expect(wrapper.get('[data-testid="pool-detail-600000"]').attributes('href')).toContain('dir%3Dasc')

    window.history.replaceState({}, '', '/strategy-pool')
  })

  it('searches the status table by code and Chinese stock name', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    const search = wrapper.get('[data-testid="pool-entry-search"]')
    await search.setValue('600001')
    expect(wrapper.findAll('tbody tr[data-testid^="pool-row-"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="pool-row-600001"]')?.exists()).toBe(true)

    await search.setValue('测试600000')
    expect(wrapper.findAll('tbody tr[data-testid^="pool-row-"]')).toHaveLength(1)
    expect(wrapper.find('[data-testid="pool-row-600000"]')?.exists()).toBe(true)

    await search.setValue('不存在的股票')
    expect(wrapper.findAll('tbody tr[data-testid^="pool-row-"]')).toHaveLength(0)
    expect(wrapper.get('[data-testid="pool-entry-empty"]').text()).toContain('没有符合代码或名称的标的')
  })

  it('labels cached stocks with insufficient history instead of no strategy', async () => {
    window.localStorage.setItem('aquest.strategy-pool.objective', 'annual_return')
    const insufficient: StrategyPoolEntry = {
      ...entry('600000', 0.24),
      active_candidate: null,
      status: 'insufficient_history',
      last_error: '历史样本不足：无法切出训练、验证、留出三段',
    }
    vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([insufficient])

    const wrapper = mount(StrategyPoolPage)
    await flushPromises()

    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('历史样本不足')
  })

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
