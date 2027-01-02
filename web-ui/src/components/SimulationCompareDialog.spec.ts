import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'

import SimulationCompareDialog from './SimulationCompareDialog.vue'

const account = (id: string, name: string, values: number[]) => ({
  id, name, objective: 'annual_return', ranking: 'default', min_days: 0,
  direction: 'desc', start_date: '2026-11-25', initial_cash: 1000000, paused: false,
  cash: 1000000, value: values[values.length - 1], total_return: values[values.length - 1]! / 1000000 - 1,
  max_drawdown: 0.1, day_return: 0.02, turnover: 2.5, holding_count: 1, max_positions: 5,
  rebalance_band_pct: 5, empty_months: [4], reduced_months: [7], reduced_position_pct: 40,
  equity: values.map((value, index) => ({ date: `2026-11-${25 + index}`, value })),
  excess_benchmark: 0.03, excess_smallcap: null, excess_nasdaq: null, excess_holdings: null,
  metrics: {
    trading: { closed: 4, win_rate: 0.5, payoff_ratio: 1.5, profit_factor: 2, avg_holding_days: 12 },
    risk: {
      max_drawdown: 0.1, annual_return: 0.25, volatility: 0.18, sharpe: 1.25,
      sortino: 1.4, calmar: 2.5, daily_win_rate: 0.6, sample_days: 2,
    },
    relative: { beta: 0.9, correlation: 0.8, information_ratio: null },
  },
})

it('draws selected equity curves and compares metrics and entry parameters', async () => {
  const api = vi.fn(async (url: string) => ({
    ok: true,
    text: async () => JSON.stringify({ data: [account('a', '甲盘', [1000000, 1050000, 1100000]), account('b', '乙盘', [1000000, 980000])] }),
  }))
  vi.stubGlobal('fetch', api)
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'b'] } })
  try {
    await flushPromises()
    expect(String(api.mock.calls[0]?.[0])).toContain('/api/v1/strategy-pool/simulations/compare?ids=a&ids=b')
    expect(wrapper.get('[role="dialog"]').attributes('aria-modal')).toBe('true')
    expect(wrapper.findAll('polyline')).toHaveLength(2)
    expect(wrapper.text()).toContain('甲盘')
    expect(wrapper.text()).toContain('乙盘')
    // 指标来自同一份 detail_metrics：有值按口径格式化，取不到显示 —。
    expect(wrapper.text()).toContain('10.00%')
    expect(wrapper.text()).toContain('1.25')
    expect(wrapper.text()).toContain('50.00%')
    expect(wrapper.text()).toContain('空仓 4 月 · 降仓 7 月（仓位 40%）')
    expect(wrapper.text()).toContain('5.0 百分点')
    expect(wrapper.get('[data-testid="simulation-compare-table"]').text()).toContain('—')
    await wrapper.get('[data-testid="simulation-compare-close"]').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})

it('shows the backend error when the compare request fails', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: false, status: 404, text: async () => JSON.stringify({ detail: '模拟盘不存在' }),
  })))
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'missing'] } })
  try {
    await flushPromises()
    expect(wrapper.get('[data-testid="simulation-compare-error"]').text()).toBe('模拟盘不存在')
    expect(wrapper.find('[data-testid="simulation-compare-table"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})

it('ignores a stale response when the selected accounts change mid-request', async () => {
  const response = (data: unknown) => ({ ok: true, text: async () => JSON.stringify({ data }) })
  let resolveFirst: ((value: unknown) => void) | null = null
  const api = vi.fn(async (url: string) => {
    if (url.includes('ids=a')) return new Promise(resolve => { resolveFirst = resolve })
    return response([account('c', '丙盘', [1000000, 1020000]), account('b', '乙盘', [1000000, 980000])])
  })
  vi.stubGlobal('fetch', api)
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'b'] } })
  try {
    await flushPromises()
    await wrapper.setProps({ ids: ['b', 'c'] })
    await flushPromises()
    expect(wrapper.text()).toContain('丙盘')
    resolveFirst!(response([account('a', '甲盘', [1000000, 1050000]), account('b', '乙盘', [1000000, 980000])]))
    await flushPromises()
    expect(wrapper.text()).not.toContain('甲盘')
    expect(wrapper.text()).toContain('丙盘')
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})

it('closes on Escape', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true, text: async () => JSON.stringify({ data: [account('a', '甲盘', [1000000, 1050000])] }),
  })))
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'b'] }, attachTo: document.body })
  try {
    await flushPromises()
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    expect(wrapper.emitted('close')).toHaveLength(1)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})

it('shows aligned hover values and marks missing net values with a dash', async () => {
  const api = vi.fn(async () => ({
    ok: true,
    text: async () => JSON.stringify({
      data: [
        account('a', '甲盘', [1000000, 1050000, 1100000]),
        account('b', '乙盘', [1000000, 980000]),
      ],
    }),
  }))
  vi.stubGlobal('fetch', api)
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'b'] } })
  try {
    await flushPromises()
    const chart = wrapper.get('[data-testid="simulation-compare-chart"]')
    const svg = chart.element as SVGSVGElement
    const identity = { a: 1, d: 1 } as DOMMatrix
    Object.assign(svg, {
      getScreenCTM: () => ({ inverse: () => identity }),
      createSVGPoint: () => {
        const point = {
          x: 0,
          y: 0,
          matrixTransform: () => ({ x: point.x, y: point.y }),
        }
        return point
      },
    })

    const movePointer = async (clientX: number, clientY: number) => {
      const event = new Event('pointermove', { bubbles: true })
      Object.defineProperty(event, 'clientX', { value: clientX })
      Object.defineProperty(event, 'clientY', { value: clientY })
      svg.dispatchEvent(event)
      await flushPromises()
    }

    await movePointer(800, 100)
    const tooltip = wrapper.get('[data-testid="simulation-compare-tooltip"]')
    expect(tooltip.text()).toContain('2026-11-27')
    expect(tooltip.text()).toContain('—')
    expect(tooltip.classes()).toContain('simulation-compare-tooltip-left')
    expect(wrapper.find('.curve-hover-guide').exists()).toBe(true)

    await movePointer(400, 100)
    expect(wrapper.get('[data-testid="simulation-compare-tooltip"]').text()).toContain('5.00%')
    expect(wrapper.get('[data-testid="simulation-compare-tooltip"]').text()).toContain('-2.00%')

    await chart.trigger('pointerleave')
    expect(wrapper.find('[data-testid="simulation-compare-tooltip"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})

it('explains when the selected accounts have fewer than two trading days', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true,
    text: async () => JSON.stringify({ data: [account('a', '甲盘', [1000000])] }),
  })))
  const wrapper = mount(SimulationCompareDialog, { props: { ids: ['a', 'b'] } })
  try {
    await flushPromises()
    expect(wrapper.get('[data-testid="simulation-compare-empty-chart"]').text()).toContain('至少需要两个交易日')
    expect(wrapper.find('[data-testid="simulation-compare-chart"]').exists()).toBe(false)
  } finally {
    wrapper.unmount()
    vi.unstubAllGlobals()
  }
})
