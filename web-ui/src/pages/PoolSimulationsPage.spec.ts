import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive } from 'vue'
import { expect, it, vi } from 'vitest'

import PoolSimulationsPage from './PoolSimulationsPage.vue'

it('creates from the chosen signal-board settings and opens the account detail', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations?create=1&objective=sharpe&ranking=composite&start_date=2026-11-26')
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const data = url.includes('/signal-days') ? ['2026-11-26']
      : init?.method === 'POST' ? { id: 'test' }
      : url.includes('/test?') ? {
        id: 'test', name: '超额盘', positions: [], trades: [], trades_total: 0, equity: [],
        initial_cash: 1000000, cash: 1000000, value: 1000000, holding_count: 0,
      } : []
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('form input').setValue('超额盘')
    const slots = wrapper.get<HTMLInputElement>('[data-testid="simulation-max-positions"]')
    expect(slots.element.value).toBe('5')
    await slots.setValue(3)
    const band = wrapper.get<HTMLInputElement>('[data-testid="simulation-rebalance-band"]')
    expect(band.element.value).toBe('5')
    await band.setValue(8)
    const reducedPct = wrapper.get<HTMLInputElement>('[data-testid="simulation-reduced-pct"]')
    expect(reducedPct.element.value).toBe('50')
    expect(reducedPct.element.disabled).toBe(true)
    expect(reducedPct.element.required).toBe(false)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const post = api.mock.calls.find(([, init]) => init?.method === 'POST')
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
      name: '超额盘', objective: 'sharpe', ranking: 'composite', start_date: '2026-11-26', max_positions: 3,
      rebalance_band_pct: 8, reduced_months: [], reduced_position_pct: 50,
    })
    expect(wrapper.text()).toContain('超额盘 · 持仓与成交')
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('sorts the comparison table by cumulative return by default and by other metrics on click', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = (
    id: string, name: string, total: number, day: number | null, drawdown: number,
  ) => ({
    id, name, objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: total, max_drawdown: drawdown,
    day_return: day, turnover: 0, holding_count: 0, equity: [], positions: [], trades: [], trades_total: 0,
  })
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? [] : [
      account('low', '低收益盘', 0.1, 0.02, 0.2),
      account('high', '高收益盘', 0.3, -0.01, 0.05),
      account('mid', '中收益盘', 0.2, null, 0.1),
    ]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  const order = () => wrapper.get('[data-testid="simulation-comparison-table"]')
    .findAll('tbody tr').map(row => row.find('.simulation-name').text())
  try {
    await flushPromises()
    // 默认按累计收益从高到低，列头带方向箭头。
    expect(order()).toEqual(['高收益盘', '中收益盘', '低收益盘'])
    expect(wrapper.get('[data-testid="simulation-sort-total-return"]').text()).toBe('累计收益 ↓')
    // 最新交易日收益：先高→低，没有当日收益的盘无论升降都排末尾。
    await wrapper.get('[data-testid="simulation-sort-day-return"]').trigger('click')
    expect(order()).toEqual(['低收益盘', '高收益盘', '中收益盘'])
    await wrapper.get('[data-testid="simulation-sort-day-return"]').trigger('click')
    expect(order()).toEqual(['高收益盘', '低收益盘', '中收益盘'])
    // 换一列从高→低重新开始。
    await wrapper.get('[data-testid="simulation-sort-max-drawdown"]').trigger('click')
    expect(order()).toEqual(['低收益盘', '中收益盘', '高收益盘'])
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('deletes an account after confirmation and clears its detail', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'gone', name: '待删盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 0, equity: [], positions: [], trades: [], trades_total: 0,
  }
  let deleted = false
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const data = init?.method === 'DELETE' ? { id: 'gone' }
      : url.includes('/signal-days') ? []
      : url.includes('/gone?') ? account
      : deleted ? []
      : [account]
    if (init?.method === 'DELETE') deleted = true
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('.simulation-name').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('待删盘 · 持仓与成交')
    await wrapper.get('.simulation-delete').trigger('click')
    await flushPromises()
    expect(api.mock.calls.some(([url, init]) => init?.method === 'DELETE' && String(url).endsWith('/gone'))).toBe(true)
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('待删盘'))
    expect(wrapper.text()).toContain('还没有模拟盘')
    expect(wrapper.text()).not.toContain('持仓与成交')
  } finally {
    wrapper.unmount()
    confirm.mockRestore()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('rebuilds an account after confirmation and opens the new account', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'old', name: '重建盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 0, equity: [], positions: [], trades: [], trades_total: 0,
  }
  const rebuilt = { ...account, id: 'new' }
  let didRebuild = false
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST' && String(url).endsWith('/old/rebuild')) {
      didRebuild = true
      return { ok: true, text: async () => JSON.stringify({ data: { id: 'new' } }) }
    }
    const data = url.includes('/signal-days') ? []
      : url.includes('/new?') ? rebuilt
      : didRebuild ? [rebuilt] : [account]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('[data-testid="simulation-rebuild"]').trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('重建盘'))
    expect(
      api.mock.calls.some(
        ([url, init]) => init?.method === 'POST' && String(url).endsWith('/old/rebuild'),
      ),
    ).toBe(true)
    expect(wrapper.text()).toContain('重建盘 · 持仓与成交')
  } finally {
    wrapper.unmount()
    confirm.mockRestore()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('links a held symbol to its strategy detail with a return path', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'linked', name: '持仓盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 1, equity: [],
    positions: [{
      market: 'SH', code: '600000', name: '浦发银行', size: 100,
      entry_date: '2026-11-27', entry_price: 10, mark: 11,
      highest_price: 11, cost: 1000, tracking_version_id: 'version-1',
    }],
    trades: [], trades_total: 1,
  }
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? []
      : url.includes('/linked?') ? account
      : [account]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('.simulation-name').trigger('click')
    await flushPromises()
    const link = wrapper.get('[data-testid="simulation-position-link"]')
    expect(link.attributes('href')).toContain('/strategy-pool/SH/600000?')
    expect(link.attributes('href')).toContain('objective=annual_return')
    expect(link.attributes('href')).toContain('back=%2Fstrategy-pool%2Fsimulations')
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('renames an account from the list and keeps the open detail in sync', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'rename', name: '旧名称', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 0, equity: [], positions: [], trades: [], trades_total: 0,
  }
  let renamed = false
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const data = init?.method === 'PATCH' ? { id: 'rename', name: '新名称', paused: null }
      : url.includes('/signal-days') ? []
      : url.includes('/rename?') ? { ...account, name: renamed ? '新名称' : account.name }
      : [renamed ? { ...account, name: '新名称' } : account]
    if (init?.method === 'PATCH') renamed = true
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const prompt = vi.spyOn(window, 'prompt').mockReturnValue('新名称')
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('.simulation-name').trigger('click')
    await flushPromises()
    await wrapper.get('.simulation-rename').trigger('click')
    await flushPromises()
    const patch = api.mock.calls.find(([, init]) => init?.method === 'PATCH')
    expect(JSON.parse(String(patch?.[1]?.body))).toEqual({ name: '新名称' })
    expect(prompt).toHaveBeenCalledWith('输入新的模拟盘名称', '旧名称')
    expect(wrapper.text()).toContain('新名称 · 持仓与成交')
  } finally {
    wrapper.unmount()
    prompt.mockRestore()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('starts the comparison at the creation date so two net-value days connect', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'one-day', name: '首日盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 200000, value: 1074700, total_return: 0.0747, max_drawdown: 0, turnover: 0.8,
    holding_count: 5, equity: [{ date: '2026-11-27', value: 1074700 }],
    positions: [], trades: [], trades_total: 0,
  }
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? [] : [account]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    expect(wrapper.findAll('.simulation-chart polyline')).toHaveLength(1)
    expect(wrapper.findAll('.simulation-chart circle')).toHaveLength(0)
    const dateLabels = wrapper.findAll('.simulation-chart text')
      .map(node => node.text()).filter(text => /^\d{4}-\d{2}-\d{2}$/.test(text))
    expect(dateLabels).toEqual(['2026-11-26', '2026-11-27'])
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('spaces the comparison chart on trading days, not calendar days', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'weekend', name: '跨周末盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1180000, total_return: 0.18, max_drawdown: 0, turnover: 0,
    holding_count: 0, equity: [
      { date: '2026-11-26', value: 1000000 },
      { date: '2026-11-27', value: 1090000 },
      { date: '2026-11-30', value: 1180000 },
    ],
    positions: [], trades: [], trades_total: 0,
  }
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? [] : [account]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    const xs = wrapper.get('.simulation-chart polyline').attributes('points')!
      .split(' ')
      .map(point => Number(point.split(',')[0]))
    // 11-27 到 11-30 隔着周末：中间点仍落在两端正中，不按自然日偏向左侧。
    expect(xs).toHaveLength(3)
    expect(xs[1]).toBeCloseTo((xs[0]! + xs[2]!) / 2, 0)
    const labels = wrapper.findAll('.simulation-chart text')
      .map(node => node.text())
      .filter(text => /^\d{4}-\d{2}-\d{2}$/.test(text))
    // 交易日的刻度要写全：不能只剩首尾，中间那个交易日被吞掉。
    expect(labels).toEqual(['2026-11-26', '2026-11-27', '2026-11-30'])
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('shows the detail return curve with range shortcuts and buy/sell markers', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = {
    id: 'curve', name: '曲线盘', objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-06-30', initial_cash: 1000000, paused: false,
    cash: 900000, value: 1020000, total_return: 0.02, max_drawdown: 0,
    turnover: 0.1, holding_count: 1, equity: [
      { date: '2026-06-30', value: 1000000 },
      { date: '2026-11-26', value: 1010000 },
      { date: '2026-11-27', value: 1020000 },
    ],
    positions: [
      { market: 'SH', code: '600000', name: '浦发银行', size: 10000, entry_price: 9, mark: 10, entry_date: '2026-11-26', latest_change_pct: -0.02, latest_change_date: '2026-11-27' },
    ],
    trades: [
      { date: '2026-11-27', signal_date: '2026-11-26', symbol: 'SH600000', name: '浦发银行', direction: 'SELL', price: 11, size: 100, reason: '卖出条件', pnl: 90 },
    ],
    trades_total: 2,
    day_return: 0.01, benchmark_return: 0.02, smallcap_return: 0.025, nasdaq_return: 0.03, holdings_return: 0.015,
    benchmark_day_return: 0.005, smallcap_day_return: 0.002, nasdaq_day_return: -0.001, holdings_day_return: -0.003,
    excess_benchmark: -0.01, excess_smallcap: -0.015, excess_nasdaq: -0.01, excess_holdings: -0.005,
    metrics: {
      trading: {
        closed: 1, win_rate: 1, payoff_ratio: null, profit_factor: null,
        avg_win: 90, avg_loss: null, best_trade: 90, worst_trade: null, expectancy: 90,
        realized_pnl: 90, unrealized_pnl: 0, avg_rank: 1,
      },
      risk: {
        max_drawdown: 0, max_drawdown_days: 0, avg_drawdown: 0, current_drawdown: 0,
        underwater_ratio: 0, sample_days: 3, annual_return: null, volatility: null,
        downside_volatility: null, sharpe: null, sortino: null, calmar: null, var95: null,
        max_daily_gain: 0.01, max_daily_loss: 0, daily_win_rate: 0.5, avg_daily_return: 0.005,
        max_up_streak: 1, max_down_streak: 0,
      },
      relative: {
        days: 3, beta: null, correlation: null, tracking_error: null, information_ratio: null,
        up_capture: null, down_capture: null, excess_max_drawdown: 0,
      },
      concentration: { max_weight: 0, top3_weight: 0, hhi: 0, cash_ratio: 0.9 },
      ranges: [{ key: '1m', label: '近 1 月', start: '2026-06-30', strategy: 0.02, benchmark: 0.05, smallcap: 0.045, nasdaq: 0.04, holdings: 0.03, excess_benchmark: -0.03, excess_smallcap: -0.025, excess_nasdaq: -0.02, excess_holdings: -0.01 }],
      stages: [{ key: '5d', label: '近 5 日', days: 2, start: '2026-06-30', strategy: 0.02, benchmark: 0.05, smallcap: 0.045, nasdaq: 0.04, holdings: 0.03, excess_benchmark: -0.03, excess_smallcap: -0.025, excess_nasdaq: -0.02, excess_holdings: -0.01 }],
    },
    next_actions: {
      signal_date: '2026-11-27',
      warning: null,
      actions: [
        { direction: 'SELL', symbol: 'SH600000', name: '浦发银行', reason: '止损', kind: 'exit' },
        { direction: 'BUY', symbol: 'SH600001', name: '邯郸钢铁', reason: '买入榜第 1 名', kind: 'entry' },
      ],
    },
    benchmark: {
      label: '沪深300ETF 510300 · 前复权',
      dates: ['2026-06-30', '2026-11-26', '2026-11-27'],
      totals: [4.0, 4.1, 4.2],
    },
    smallcap_benchmark: {
      label: '中证2000ETF 563300 · 前复权',
      dates: ['2026-06-30', '2026-11-26', '2026-11-27'],
      totals: [2.0, 2.1, 2.2],
    },
    nasdaq_benchmark: {
      label: '纳指ETF 159941 · 前复权',
      dates: ['2026-06-30', '2026-11-26', '2026-11-27'],
      totals: [1.0, 1.1, 1.2],
    },
    holdings_benchmark: {
      label: '持仓等权 · 每日再平衡',
      dates: ['2026-06-30', '2026-11-26', '2026-11-27'],
      totals: [1.0, 1.03, 1.05],
    },
    all_trades: [
      { date: '2026-06-30', signal_date: '2026-06-27', symbol: 'SH600000', direction: 'BUY', price: 10, size: 150, reason: '成立建仓' },
      { date: '2026-11-27', signal_date: '2026-11-26', symbol: 'SH600000', direction: 'SELL', price: 11, size: 100, reason: '卖出条件', pnl: 90 },
      { date: '2026-06-30', signal_date: '2026-11-26', symbol: 'SH600000', name: '浦发银行', direction: 'SELL', price: 9, size: 50, reason: '减仓', pnl: -20 },
      { date: '2026-06-30', signal_date: '2026-11-26', symbol: 'SZ000001', direction: 'SELL', price: 9, size: 100, reason: '卖出条件', pnl: -30 },
    ],
  }
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? [] : url.includes('/curve?') ? account : [account]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    expect(wrapper.text()).toContain('最新交易日收益')
    expect(wrapper.text()).toContain('沪深300同期')
    expect(wrapper.text()).toContain('中证2000同期')
    expect(wrapper.text()).toContain('纳斯达克同期')
    expect(wrapper.text()).toContain('持仓等权同期')
    expect(wrapper.text()).toContain('较上日 +0.50%')
    expect(wrapper.text()).toContain('较上日 -0.30%')
    await wrapper.get('.simulation-name').trigger('click')
    await flushPromises()
    const pnl = wrapper.get('[data-testid="simulation-pnl-by-symbol"]')
    expect(pnl.findAll('tbody tr').map(row => row.findAll('td').map(cell => cell.text()))).toEqual([
      ['SH600000 浦发银行', '150', '1 / 2', '90.00', '-20.00', '70.00'],
      ['SZ000001', '—', '0 / 1', '0.00', '-30.00', '-30.00'],
    ])
    await pnl.get('th:last-child button').trigger('click')
    expect(pnl.get('tbody tr').text()).toContain('SZ000001')
    await pnl.get('th:nth-child(2) button').trigger('click')
    expect(pnl.get('tbody tr').text()).toContain('SH600000')
    await pnl.get('th:nth-child(3) button').trigger('click')
    await pnl.get('th:nth-child(3) button').trigger('click')
    expect(pnl.get('tbody tr').text()).toContain('SZ000001')
    expect(wrapper.text()).toContain('2026-06-30 → 2026-11-27 · 3 个交易日 · 4 笔交易')
    expect(wrapper.findAll('.segmented-tabs button').map(button => button.text()))
      .toEqual(['近 1 月', '近 3 月', '近半年', '近 1 年', '今年以来', '成立以来'])
    expect(wrapper.text()).toContain('沪深300ETF 510300 · 前复权')
    expect(wrapper.text()).toContain('中证2000ETF 563300 · 前复权')
    expect(wrapper.text()).toContain('纳指ETF 159941 · 前复权')
    expect(wrapper.text()).toContain('持仓等权 · 每日再平衡')
    expect(wrapper.text()).toContain('区间表现')
    const daily = wrapper.get('.simulation-daily')
    expect(daily.get('tbody tr').text()).toContain('2026-11-27')
    await daily.get('button:last-child').trigger('click')
    expect(daily.get('tbody tr').text()).toContain('2026-11-26')
    expect(wrapper.text()).toContain('下个交易日操作')
    expect(wrapper.findAll('[data-testid="simulation-action-link"]').map(link => link.attributes('href'))).toEqual([
      '/strategy-pool/SH/600000?objective=annual_return&back=%2Fstrategy-pool%2Fsimulations',
      '/strategy-pool/SH/600001?objective=annual_return&back=%2Fstrategy-pool%2Fsimulations',
    ])
    expect(wrapper.text()).toContain('止损')
    expect(wrapper.text()).toContain('买入榜第 1 名')
    expect(wrapper.text()).toContain('收益与回撤')
    expect(wrapper.text()).toContain('风险调整')
    expect(wrapper.text()).toContain('相对沪深300')
    expect(wrapper.text()).toContain('交易与集中度')
    expect(wrapper.text()).toContain('已平仓')
    // 成交记录的标的一列要带中文名，不能只剩代码。
    expect(wrapper.text()).toContain('SH600000 浦发银行')
    // 当前持仓要能直接看到持仓金额与占总资产的比例：10000 股 × 10 元 = 100000，
    // 总资产 1020000 时占 9.80%。
    const holdings = wrapper.findAll('table').find(table => table.text().includes('持仓金额'))
    expect(holdings).toBeTruthy()
    const holdingCells = holdings!.find('tbody tr').findAll('td').map(cell => cell.text())
    expect(holdingCells).toContain('100000.00')
    expect(holdingCells).toContain('9.80%')
    expect(holdings!.text()).toContain('-2.00%')
    // 2026-11-26 建仓，最新净值日 2026-11-27，自然日口径持仓 1 天。
    expect(holdings!.get('[data-testid="simulation-position-days-600000"]').text()).toBe('1 天')
    const metricLabels = wrapper.findAll('.simulation-metrics dt').map(node => node.text())
    expect(metricLabels).toContain('索提诺比率')
    expect(metricLabels).toContain('贝塔系数')
    expect(metricLabels).toContain('赫芬达尔指数')
    expect(metricLabels.some(label => /Ulcer|Sortino|Calmar|Omega|Beta|HHI|VaR|Treynor/.test(label))).toBe(false)
    // 每张指标卡右上角都要有问号，悬浮显示该指标的中英文名与解释。
    expect(wrapper.findAll('[data-testid^="term-hint-"]'))
      .toHaveLength(wrapper.findAll('.simulation-metrics > div').length)
    expect(wrapper.get('[data-testid="term-hint-sortino"]').attributes('aria-label')).toBe('索提诺比率说明')
    expect(wrapper.findAll('polyline[stroke="#f59e0b"]')).toHaveLength(1)
    expect(wrapper.findAll('polyline[stroke="#38bdf8"]')).toHaveLength(1)
    const labels = wrapper.findAll('svg g[aria-label]').map(marker => marker.attributes('aria-label') ?? '')
    expect(labels).toHaveLength(2)
    expect(labels[0]).toContain('标的：SH600000')
    expect(labels[0]).toContain('方向：买入')
    await wrapper.findAll('.segmented-tabs button')[0].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('2026-11-26 → 2026-11-27 · 2 个交易日 · 1 笔交易')
    expect(wrapper.findAll('svg g[aria-label]').map(marker => marker.attributes('aria-label') ?? '').join('\n'))
      .toBe('日期：2026-11-27\n标的：SH600000\n方向：卖出\n价格：11.00\n数量：100\n盈亏：90.00\n原因：卖出条件\n信号日：2026-11-26')
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('keeps the account the user just picked when the 30s refresh fires mid-request', async () => {
  vi.useFakeTimers()
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = (id: string, name: string) => ({
    id, name, objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-26', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 0, equity: [], positions: [], trades: [], trades_total: 0,
  })
  const first = account('first', '甲盘')
  const second = account('second', '乙盘')
  const response = (data: unknown) => ({ ok: true, text: async () => JSON.stringify({ data }) })
  let resolveSecond: ((value: unknown) => void) | null = null
  const api = vi.fn(async (url: string) => {
    if (url.includes('/signal-days')) return response([])
    if (url.endsWith('/simulations')) return response([first, second])
    if (url.includes('/first?')) return response(first)
    if (url.includes('/second?')) {
      return new Promise(resolve => { resolveSecond = resolve })
    }
    return response(null)
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    const names = () => wrapper.findAll('button.simulation-name')
    await names()[0].trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('甲盘 · 持仓与成交')

    await names()[1].trigger('click')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(30_000)
    await flushPromises()

    resolveSecond!(response(second))
    await flushPromises()

    expect(wrapper.text()).toContain('乙盘 · 持仓与成交')
  } finally {
    wrapper.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('submits month risk rules and shows market cap style distribution', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations?create=1&objective=annual_return&ranking=composite&start_date=2026-01-05')
  const detail = {
    id: 'risk', name: '月份风控盘', objective: 'annual_return', ranking: 'composite', min_days: 0,
    direction: 'desc', start_date: '2026-01-05', initial_cash: 1000000, paused: false,
    cash: 500000, value: 1000000, total_return: 0, max_drawdown: 0,
    turnover: 0, holding_count: 2, equity: [], positions: [], trades: [], trades_total: 0,
    empty_months: [4, 12], reduced_months: [7], reduced_position_pct: 40,
    market_cap_style: {
      as_of: '2026-12-30', count: 2, covered: 2, total_positions: 2, median_mv: 75, mean_mv: 95,
      buckets: [
        { key: 'lt20', label: '<20亿', count: 1, ratio: 0.5 },
        { key: '20_50', label: '20-50亿', count: 0, ratio: 0 },
        { key: '50_100', label: '50-100亿', count: 0, ratio: 0 },
        { key: '100_300', label: '100-300亿', count: 1, ratio: 0.5 },
        { key: 'ge300', label: '≥300亿', count: 0, ratio: 0 },
      ],
      positions: [
        { symbol: 'SH600000', name: '浦发银行', float_mv: 10.5 },
        { symbol: 'SH600001', name: '邯郸钢铁', float_mv: 139.5 },
      ],
    },
  }
  const api = vi.fn(async (url: string, init?: RequestInit) => {
    const data = url.includes('/signal-days') ? ['2026-01-05']
      : init?.method === 'POST' ? { id: 'risk' }
      : url.includes('/risk?') ? detail
      : [detail]
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    await wrapper.get('form input').setValue('月份风控盘')
    const pctInput = wrapper.get<HTMLInputElement>('[data-testid="simulation-reduced-pct"]')
    expect(pctInput.attributes('step')).toBe('1')
    expect(pctInput.element.value).toBe('50')
    expect(pctInput.element.disabled).toBe(true)
    expect(pctInput.element.required).toBe(false)
    const reducedMonth = (month: number) => wrapper.get<HTMLInputElement>(
      `[data-testid="simulation-reduced-months"] input[value="${month}"]`,
    ).element
    const emptyMonth = (month: number) => wrapper.get<HTMLInputElement>(
      `[data-testid="simulation-empty-months"] input[value="${month}"]`,
    ).element
    await wrapper.get('[data-testid="simulation-empty-months"] input[value="4"]').setValue(true)
    await wrapper.get('[data-testid="simulation-empty-months"] input[value="12"]').setValue(true)
    expect(reducedMonth(4).disabled).toBe(true)
    expect(reducedMonth(12).disabled).toBe(true)
    expect(reducedMonth(7).disabled).toBe(false)
    expect(emptyMonth(7).disabled).toBe(false)
    await wrapper.get('[data-testid="simulation-reduced-months"] input[value="7"]').setValue(true)
    expect(emptyMonth(7).disabled).toBe(true)
    expect(emptyMonth(4).disabled).toBe(false)
    expect(pctInput.element.disabled).toBe(false)
    expect(pctInput.element.required).toBe(true)
    await pctInput.setValue(40)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const post = api.mock.calls.find(([, init]) => init?.method === 'POST')
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
      empty_months: [4, 12], reduced_months: [7], reduced_position_pct: 40,
    })
    expect(wrapper.text()).toContain('月份规则：空仓 4、12 月 · 降仓 7 月（仓位 40%）')
    expect(wrapper.text()).toContain('流通市值 · 2026-12-30')
    expect(wrapper.text()).toContain('中位 75.0 亿')
    const styleTable = wrapper.get('[data-testid="simulation-market-cap-style"]')
    expect(styleTable.text()).toContain('SH600000 浦发银行')
    expect(styleTable.text()).toContain('10.5')
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})

it('compares selected accounts in a dialog and caps the selection at six', async () => {
  const original = window.location.href
  window.history.replaceState({}, '', '/strategy-pool/simulations')
  const account = (id: string, name: string, total: number) => ({
    id, name, objective: 'annual_return', ranking: 'default', min_days: 0,
    direction: 'desc', start_date: '2026-11-25', initial_cash: 1000000, paused: false,
    cash: 1000000, value: 1000000 * (1 + total), total_return: total, max_drawdown: 0.1,
    turnover: 1, holding_count: 0, max_positions: 5,
    equity: [
      { date: '2026-11-25', value: 1000000 },
      { date: '2026-11-26', value: 1000000 * (1 + total) },
    ],
    positions: [], trades: [], trades_total: 0,
  })
  const accounts = [
    account('a', '甲盘', 0.1), account('b', '乙盘', 0.2), account('c', '丙盘', 0.05),
    account('d', '丁盘', 0.03), account('e', '戊盘', 0.01), account('f', '己盘', 0.02), account('g', '庚盘', 0.04),
  ]
  const api = vi.fn(async (url: string) => {
    const data = url.includes('/signal-days') ? []
      : url.includes('/compare?') ? (() => {
          const ids = new URL(url, 'http://localhost').searchParams.getAll('ids')
          return accounts.filter(item => ids.includes(item.id))
        })()
      : accounts
    return { ok: true, text: async () => JSON.stringify({ data }) }
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(defineComponent({
    setup: () => () => h(KeepAlive, null, { default: () => h(PoolSimulationsPage) }),
  }))
  try {
    await flushPromises()
    const compareButton = () => wrapper.get('[data-testid="simulation-compare-open"]')
    expect(compareButton().attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="simulation-pick-a"]').setValue(true)
    expect(compareButton().attributes('disabled')).toBeDefined()
    for (const id of ['b', 'c', 'd', 'e', 'f']) {
      await wrapper.get(`[data-testid="simulation-pick-${id}"]`).setValue(true)
    }
    expect(compareButton().attributes('disabled')).toBeUndefined()
    expect(compareButton().text()).toContain('对比这 6 个')
    const seventh = wrapper.get<HTMLInputElement>('[data-testid="simulation-pick-g"]')
    await seventh.setValue(true)
    expect(seventh.element.checked).toBe(false)
    expect(wrapper.get('[data-testid="simulation-compare-hint"]').text()).toBe('一次最多对比 6 个模拟盘')
    await compareButton().trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.attributes('aria-modal')).toBe('true')
    expect(dialog.text()).toContain('模拟盘对比')
    expect(dialog.text()).toContain('夏普比率')
    expect(dialog.text()).toContain('再平衡阈值')
    expect(dialog.text()).toContain('甲盘')
    expect(dialog.text()).toContain('己盘')
    expect(dialog.text()).not.toContain('庚盘')
    expect(dialog.findAll('polyline')).toHaveLength(6)
    const compareCall = api.mock.calls.find(([url]) => url.includes('/compare?'))
    expect(String(compareCall?.[0])).toContain('ids=a&ids=b&ids=c&ids=d&ids=e&ids=f')
    await wrapper.get('[data-testid="simulation-compare-close"]').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
    window.history.replaceState({}, '', original)
  }
})
