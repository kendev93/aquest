import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { ConditionResearchCandidate, ConditionResearchReport, ValueDefinition } from '../types'
import ConditionStockDetail from './ConditionStockDetail.vue'

const stock = (code: string, over: Record<string, unknown> = {}) => ({
  market: 'SH',
  code,
  name: `名称${code}`,
  closed_trades: 5,
  win_rate: 0.6,
  baseline_win_rate: 0.5,
  payoff_ratio: 1.5,
  total_return: 0.2,
  sharpe: 1.1,
  max_drawdown: -0.1,
  ...over,
})

const candidate = (
  id: string,
  side: 'buy' | 'sell',
  stocks: { full: ReturnType<typeof stock>[] | null; holdout: ReturnType<typeof stock>[] | null },
): ConditionResearchCandidate => ({
  candidate_id: id,
  side,
  condition: {
    left_value: 'indicator.score',
    operator: 'gt',
    right_value: null,
    right_constant: 1,
  },
  full_period: stocks.full ? { stocks: stocks.full } : null,
  holdout: stocks.holdout ? { stocks: stocks.holdout } : null,
}) as unknown as ConditionResearchCandidate

const report = (over: Partial<ConditionResearchReport> = {}): ConditionResearchReport => ({
  baseline: {
    full_period: { stocks: [stock('600000')] },
    holdout: { stocks: [stock('600001')] },
  },
  candidates: [
    candidate('c-buy', 'buy', { full: [stock('600002')], holdout: [stock('600003')] }),
    candidate('c-sell', 'sell', { full: null, holdout: null }),
  ],
  ...over,
}) as unknown as ConditionResearchReport

const values = [{
  id: 'indicator.score',
  display_name: '评分',
  unit: '',
}] as unknown as ValueDefinition[]

describe('ConditionStockDetail', () => {
  it('shows baseline options and empty states without a report', () => {
    const wrapper = mount(ConditionStockDetail, {
      props: { report: null, values, view: 'baseline:full' },
    })

    expect(wrapper.get('[data-testid="condition-stock-view"]').findAll('option')).toHaveLength(2)
    expect(wrapper.text()).toContain('完整研究区间个股表现')
    expect(wrapper.text()).toContain('基础规则没有可展示的逐股票结果。')
  })

  it('switches between baseline and candidate stock lists and emits view updates', async () => {
    const wrapper = mount(ConditionStockDetail, {
      props: { report: report(), values, view: 'baseline:holdout' },
    })

    expect(wrapper.text()).toContain('最终留出期个股表现')
    expect(wrapper.text()).toContain('600001')
    const options = wrapper.get('[data-testid="condition-stock-view"]').findAll('option')
    expect(options.map((option) => option.text())).toEqual([
      '基础规则 · 全区间',
      '基础规则 · 最终留出',
      '买入过滤 · 全区间 · 评分 > 1.000',
      '买入过滤 · 最终留出 · 评分 > 1.000',
    ])

    await wrapper.get('[data-testid="condition-stock-view"]').setValue('c-buy:full')
    expect(wrapper.emitted('update:view')?.[0]).toEqual(['c-buy:full'])

    await wrapper.setProps({ view: 'c-buy:holdout' })
    expect(wrapper.text()).toContain('600003')

    await wrapper.setProps({ view: 'c-sell:full' })
    expect(wrapper.text()).toContain('此候选未进入对应区间复验列表。')

    await wrapper.setProps({ view: 'baseline:full' })
    expect(wrapper.text()).toContain('600000')
  })

  it('filters, sorts and paginates stock rows while resetting the page on changes', async () => {
    const stocks = Array.from({ length: 60 }, (_, index) => stock(String(index + 1).padStart(6, '0'), {
      market: index % 2 === 0 ? 'SH' : 'SZ',
      win_rate: index / 100,
      payoff_ratio: index % 3 === 0 ? null : index,
      sharpe: index,
    }))
    const wrapper = mount(ConditionStockDetail, {
      props: {
        report: report({
          baseline: { full_period: { stocks }, holdout: { stocks: [] } },
        } as never),
        values,
        view: 'baseline:full',
      },
    })

    expect(wrapper.text()).toContain('筛选出 60 / 60 只股票 · 第 1 / 2 页')
    await wrapper.findAll('button').find((button) => button.text() === '下一页')!.trigger('click')
    expect(wrapper.text()).toContain('第 2 / 2 页')

    await wrapper.get('[data-testid="condition-stock-filter"]').setValue('名称00000')
    expect(wrapper.text()).toContain('筛选出 9 / 60 只股票 · 第 1 / 1 页')

    await wrapper.get('[data-testid="condition-stock-filter"]').setValue('不存在')
    expect(wrapper.text()).toContain('没有符合筛选条件的股票。')

    await wrapper.get('[data-testid="condition-stock-filter"]').setValue('')
    await wrapper.get('[data-testid="condition-stock-sort"]').setValue('payoff_ratio')
    expect(wrapper.text()).toContain('筛选出 60 / 60 只股票')

    await wrapper.get('[data-testid="condition-stock-sort"]').setValue('code')
    expect(wrapper.text()).toContain('筛选出 60 / 60 只股票')
  })
})
