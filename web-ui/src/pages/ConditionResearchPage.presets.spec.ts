import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import ConditionResearchPage from './ConditionResearchPage.vue'

import * as researchApi from '../api/conditionResearch'
import * as formulaApi from '../api/formulaScreen'
import * as presetApi from '../api/researchPresets'
import { ApiError } from '../api/client'
import { setupConditionResearchMocks } from './ConditionResearchPage.testSupport'

vi.mock('../api/formulaScreen', async () => {
  const actual = await vi.importActual<typeof import('../api/formulaScreen')>('../api/formulaScreen')
  return { ...actual, fetchMetadata: vi.fn(), parseFormula: vi.fn() }
})

vi.mock('../api/conditionResearch', async () => {
  const actual = await vi.importActual<typeof import('../api/conditionResearch')>('../api/conditionResearch')
  return {
    ...actual,
    createConditionResearch: vi.fn(),
    getConditionResearch: vi.fn(),
    cancelConditionResearch: vi.fn(),
    getConditionResearchResults: vi.fn(),
    fetchConditionResearchHistory: vi.fn(),
    getConditionResearchHistory: vi.fn(),
    deleteConditionResearchHistory: vi.fn(),
  }
})

vi.mock('../api/jobs', async () => {
  const actual = await vi.importActual<typeof import('../api/jobs')>('../api/jobs')
  return { ...actual, fetchActiveJobs: vi.fn() }
})

vi.mock('../api/researchPresets', async () => {
  const actual = await vi.importActual<typeof import('../api/researchPresets')>(
    '../api/researchPresets',
  )
  return {
    ...actual,
    fetchResearchPresets: vi.fn(),
    getResearchPreset: vi.fn(),
    createResearchPreset: vi.fn(),
    updateResearchPreset: vi.fn(),
    deleteResearchPreset: vi.fn(),
  }
})

vi.mock('../api/candidateLibrary', async () => {
  const actual = await vi.importActual<typeof import('../api/candidateLibrary')>(
    '../api/candidateLibrary',
  )
  return { ...actual, importCandidates: vi.fn() }
})

describe('ConditionResearchPage', () => {
  beforeEach(() => {
    setupConditionResearchMocks()
  })

  it('keeps the research preset panel in the first screen', async () => {
    const wrapper = mount(ConditionResearchPage)
    await flushPromises()

    expect(wrapper.find('[data-testid="research-preset"]').exists()).toBe(true)
  })

  it('saves the whole configuration as a named research preset', async () => {
    vi.mocked(presetApi.createResearchPreset).mockResolvedValue({
      preset_id: 'preset-1',
      name: '主板低位进场',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
      payload: {} as never,
    })
    vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([{
      preset_id: 'preset-1',
      name: '主板低位进场',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
    }])

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    // 勾上「持有到期末」：卖出侧留空是这套方案的一部分，必须原样存下来。
    await wrapper.get('[data-testid="condition-hold-to-end"]').setValue(true)
    await wrapper.get('[data-testid="research-preset-name"]').setValue('主板低位进场')
    await wrapper.get('[data-testid="save-research-preset"]').trigger('click')
    await flushPromises()

    expect(presetApi.createResearchPreset).toHaveBeenCalledWith(
      expect.objectContaining({ name: '主板低位进场' }),
    )
    // 存的是整套输入，卖出侧留空（持有到期末）也要原样存下来。
    const saved = vi.mocked(presetApi.createResearchPreset).mock.calls[0][0]
    expect(saved.payload.sell_rule).toBeNull()
    expect(wrapper.get('[data-testid="condition-research-message"]').text())
      .toContain('已保存研究方案')
  })

  it('runs the selected preset immediately and reports the load first', async () => {
    vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([{
      preset_id: 'preset-1',
      name: '只做深圳',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
    }])
    vi.mocked(presetApi.getResearchPreset).mockResolvedValue({
      preset_id: 'preset-1',
      name: '只做深圳',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
      payload: {
        universe: 'sz',
        instrument_types: ['stock'],
        buy_rule: {
          signals: ['indicator.buy'],
          conditions: [{
            left_value: 'indicator.score',
            operator: 'gt',
            right_value: null,
            right_constant: 0.5,
          }],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        sell_rule: null,
        date_mode: 'custom',
        start_date: '2020-01-01',
        end_date: '2024-12-31',
      },
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="research-preset-select"]').setValue('preset-1')
    await flushPromises()
    await wrapper.get('[data-testid="run-research-preset"]').trigger('click')
    await flushPromises()

    expect(presetApi.getResearchPreset).toHaveBeenCalledWith('preset-1')
    expect(researchApi.createConditionResearch).toHaveBeenCalledWith(
      expect.objectContaining({ universe: 'sz', start_date: '2020-01-01' }),
    )
  })

  it('says so when a preset references values that no longer exist', async () => {
    vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([{
      preset_id: 'preset-1',
      name: '引用已失效',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
    }])
    vi.mocked(presetApi.getResearchPreset).mockResolvedValue({
      preset_id: 'preset-1',
      name: '引用已失效',
      note: '',
      created_at: '2026-09-23T00:00:00Z',
      updated_at: '2026-09-23T00:00:00Z',
      payload: {
        universe: 'all',
        buy_rule: {
          signals: [],
          conditions: [{
            left_value: 'indicator.gone',
            operator: 'gt',
            right_value: null,
            right_constant: 1,
          }],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        sell_rule: null,
        date_mode: 'custom',
        start_date: '2020-01-01',
        end_date: '2024-12-31',
      },
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="research-preset-select"]').setValue('preset-1')
    await flushPromises()
    await wrapper.get('[data-testid="load-research-preset"]').trigger('click')
    await flushPromises()

    // 失效引用会被静默换成别的指标，不讲出来用户会以为加载的还是原来那套条件。
    expect(wrapper.get('[data-testid="condition-research-message"]').text())
      .toContain('1 项引用了当前不存在的指标')
  })

  it('does not call a custom formula preset stale just because preset metadata lacks its outputs', async () => {
    vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([{
      preset_id: 'preset-1', name: '自定义公式方案', note: '',
      created_at: '2026-09-23T00:00:00Z', updated_at: '2026-09-23T00:00:00Z',
    }])
    vi.mocked(presetApi.getResearchPreset).mockResolvedValue({
      preset_id: 'preset-1', name: '自定义公式方案', note: '',
      created_at: '2026-09-23T00:00:00Z', updated_at: '2026-09-23T00:00:00Z',
      payload: {
        universe: 'all',
        // 研究请求里没有 mode 字段：带不带公式由 formula_text 决定。
        formula_text: '强度:C/MA(C,20);',
        buy_rule: {
          signals: ['custom.buy'],
          conditions: [{ left_value: 'custom.score', operator: 'gt', right_value: null, right_constant: 1 }],
          required_conditions: [],
          combine_mode: 'all',
          minimum_matches: null,
        },
        sell_rule: null,
        date_mode: 'custom',
        start_date: '2020-01-01',
        end_date: '2024-12-31',
      },
    })
    vi.mocked(formulaApi.parseFormula).mockResolvedValue({
      parameters: [],
      signals: [{ id: 'custom.buy', display_name: '买入', description: '自定义买入' }],
      values: [{ id: 'custom.score', display_name: '强度', description: '自定义数值', bidirectional: true }],
      minimum_bars: 20,
      warnings: [],
    })

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="research-preset-select"]').setValue('preset-1')
    await flushPromises()
    await wrapper.get('[data-testid="load-research-preset"]').trigger('click')
    await flushPromises()

    // 自定义公式的输出不在预置元数据里，但它是解析出来的、确实存在。按解析前
    // 的那份清单去判，这个方案的每一项都会被误报成「已被替换」。
    expect(wrapper.get('[data-testid="condition-research-message"]').text())
      .toBe('已载入研究方案「自定义公式方案」，请确认后重新运行。')
  })

  it('keeps the backend reason when one-click research is rejected', async () => {
    vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([{
      preset_id: 'preset-1', name: '只做深圳', note: '',
      created_at: '2026-09-23T00:00:00Z', updated_at: '2026-09-23T00:00:00Z',
    }])
    vi.mocked(presetApi.getResearchPreset).mockResolvedValue({
      preset_id: 'preset-1', name: '只做深圳', note: '',
      created_at: '2026-09-23T00:00:00Z', updated_at: '2026-09-23T00:00:00Z',
      payload: {
        universe: 'sz',
        buy_rule: { signals: [], conditions: [], required_conditions: [], combine_mode: 'all', minimum_matches: null },
        sell_rule: null,
        date_mode: 'custom',
        start_date: '2020-01-01',
        end_date: '2024-12-31',
      },
    })
    vi.mocked(researchApi.createConditionResearch).mockRejectedValueOnce(
      new ApiError('研究服务正忙，请稍后再试', 503),
    )

    const wrapper = mount(ConditionResearchPage)
    await flushPromises()
    await wrapper.get('[data-testid="research-preset-select"]').setValue('preset-1')
    await flushPromises()
    await wrapper.get('[data-testid="run-research-preset"]').trigger('click')
    await flushPromises()

    // 「没能通过校验」是本地校验的说法，后端拒绝的原因不能由它盖掉。
    expect(wrapper.get('[data-testid="condition-research-message"]').text())
      .toContain('研究服务正忙，请稍后再试')
    expect(wrapper.get('[data-testid="condition-research-message"]').text())
      .not.toContain('没能通过校验')
  })
})
