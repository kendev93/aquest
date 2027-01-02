import { describe, expect, it } from 'vitest'

import {
  buildPresetPayload,
  formatScreenConditionText,
  presetLoadMessage,
  rollingNote,
  rollingWindowBaseline,
  stalePresetReferences,
  summaryConditionText,
} from './conditionResearch'
import type { ValueDefinition } from '../types'

const availability = {
  valueIds: ['indicator.score'],
  signalIds: ['indicator.buy'],
}

describe('stalePresetReferences', () => {
  it('counts conditions and signals that no longer exist', () => {
    const payload = {
      buy_rule: {
        signals: ['indicator.buy', 'indicator.gone'],
        conditions: [{ left_value: 'indicator.score', operator: 'gt', right_constant: 1 }],
        required_conditions: [
          { left_value: 'indicator.gone', operator: 'lt', right_constant: 0 },
        ],
      },
      sell_rule: null,
    }

    expect(stalePresetReferences(payload, availability)).toBe(2)
  })

  it('stays silent while metadata has not arrived yet', () => {
    const payload = {
      buy_rule: {
        signals: ['indicator.buy'],
        conditions: [{ left_value: 'indicator.score', operator: 'gt', right_constant: 1 }],
      },
    }

    // 没有依据的时候宁可什么都不说，也不要把整套条件报成失效。
    expect(stalePresetReferences(payload, { valueIds: [], signalIds: [] })).toBe(0)
  })

  it('treats a null sell rule as an explicit choice, not a broken reference', () => {
    const payload = { buy_rule: { signals: ['indicator.buy'] }, sell_rule: null }

    expect(stalePresetReferences(payload, availability)).toBe(0)
  })

  it('ignores anything that is not an object', () => {
    expect(stalePresetReferences(null, availability)).toBe(0)
    expect(stalePresetReferences('nope', availability)).toBe(0)
  })
})

describe('presetLoadMessage', () => {
  it('reports stale references ahead of the plain success message', () => {
    expect(presetLoadMessage('甲', 3)).toContain('3 项引用了当前不存在的指标')
    expect(presetLoadMessage('甲', 0)).toContain('请确认后重新运行')
  })
})

describe('condition research display helpers', () => {
  const values = [
    { id: 'indicator.score', display_name: '评分', unit: '' },
    { id: 'indicator.other', display_name: '其他', unit: '%' },
  ] as unknown as ValueDefinition[]

  it('formats screen conditions with known and fallback labels', () => {
    expect(formatScreenConditionText(values, {
      left_value: 'indicator.score',
      operator: 'gt',
      right_value: 'indicator.other',
      right_constant: null,
    })).toContain('评分')
    expect(formatScreenConditionText(values, {
      left_value: 'missing',
      operator: 'weird' as never,
      right_value: null,
      right_constant: 1.5,
    })).toContain('missing weird 1.5')
  })

  it('returns rolling baseline values and describes consistency notes', () => {
    expect(rollingWindowBaseline([{ index: 1, win_rate: 0.62 }], 1)).toBe(0.62)
    expect(rollingWindowBaseline([{ index: 1, win_rate: null }], 2)).toBeNull()
    expect(rollingNote({} as never)).toBe('')
    expect(rollingNote({
      consistency: { better_than_baseline: 3, evaluated: 4, skipped: 1 },
    } as never)).toBe('3/4 个窗口优于基线；1 个窗口成交数不足，未计入')
    expect(rollingNote({
      consistency: { better_than_baseline: 4, evaluated: 4, skipped: 0 },
    } as never)).toBe('4/4 个窗口优于基线')
  })

  it('formats stored summary conditions and tolerates partial metadata', () => {
    expect(summaryConditionText(values, { summary: {} } as never)).toBe('—')
    expect(summaryConditionText(values, {
      summary: {
        top_condition: {
          left_value: 'indicator.score',
          operator: 'gt',
          right_value: 'indicator.other',
        },
      },
    } as never)).toBe('评分 > 其他')
    expect(summaryConditionText(values, {
      summary: {
        top_condition: {
          left_value: 'technical.unknown',
          operator: 'lt',
          right_value: null,
          right_constant: 3,
        },
      },
    } as never)).toBe('unknown < 3.000')
  })

  it('deep-clones preset payloads so editing the draft does not mutate the source', () => {
    const payload = {
      universe: 'all',
      buy_rule: { signals: ['indicator.buy'], conditions: [] },
    } as never
    const copy = buildPresetPayload(payload)
    expect(copy).toEqual(payload)
    expect(copy).not.toBe(payload)
  })
})
