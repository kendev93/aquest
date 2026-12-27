import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as api from '../api/strategyPool'

import type { StrategyPoolEntry } from '../types'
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
})
