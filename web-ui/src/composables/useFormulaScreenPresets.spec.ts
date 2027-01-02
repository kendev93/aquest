import { beforeEach, describe, expect, it, vi } from 'vitest'
import { computed, ref } from 'vue'

import {
  createScreenPreset,
  deleteScreenPreset,
  fetchScreenPresets,
  getScreenPreset,
  updateScreenPreset,
} from '../api/screenPresets'
import type { ScreenFormState, ScreenPresetSummary } from '../types'
import { useFormulaScreenPresets } from './useFormulaScreenPresets'

vi.mock('../api/screenPresets', () => ({
  createScreenPreset: vi.fn(),
  deleteScreenPreset: vi.fn(),
  fetchScreenPresets: vi.fn(),
  getScreenPreset: vi.fn(),
  updateScreenPreset: vi.fn(),
}))

vi.mock('../utils/screenPresets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../utils/screenPresets')>()
  return {
    ...actual,
    presetToFormState: vi.fn(),
    conditionSetToPayload: vi.fn((set: { name: string }) => ({ from: set.name })),
  }
})

const { presetToFormState } = await import('../utils/screenPresets')

const formState = (over: Partial<ScreenFormState> = {}): ScreenFormState => ({
  mode: 'preset',
  ruleMode: 'signals',
  selectedSignals: [],
  conditions: [],
  combineMode: 'all',
  minimumMatches: null,
  universe: 'all',
  universeFile: '',
  instrumentTypes: [],
  boards: [],
  excludeSt: false,
  workers: 8,
  period: 'daily',
  formulaText: '',
  formulaParameters: {},
  rankingValue: '',
  rankingOrder: 'desc',
  ...over,
})

const presetSummary = (id: string, name = `方案${id}`): ScreenPresetSummary => ({
  preset_id: id,
  name,
  mode: 'preset',
  rule_mode: 'signals',
  updated_at: '2027-01-02T00:00:00+00:00',
}) as unknown as ScreenPresetSummary

function setup() {
  const form = formState()
  const errors = ref<Record<string, string>>({})
  const customMetadata = ref(null)
  const parsedFormulaText = ref('')
  const metadata = ref(null)
  const availableValues = computed(() => [])
  const parseCustomFormula = vi.fn().mockResolvedValue(undefined)
  const showMessage = vi.fn()
  const describeError = vi.fn((error: unknown, context: string) => (
    `${context}: ${error instanceof Error ? error.message : '失败'}`
  ))
  const submit = vi.fn().mockResolvedValue(true)
  const presets = useFormulaScreenPresets({
    form,
    errors,
    customMetadata,
    parsedFormulaText,
    metadata,
    availableValues,
    parseCustomFormula,
    showMessage,
    describeError,
    submit,
  })
  return {
    presets, form, errors, customMetadata, parsedFormulaText, availableValues,
    parseCustomFormula, showMessage, submit,
  }
}

describe('useFormulaScreenPresets', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(fetchScreenPresets).mockResolvedValue([presetSummary('p1')])
    vi.mocked(getScreenPreset).mockResolvedValue({
      preset_id: 'p1',
      name: '方案一',
      payload: {},
    } as never)
    vi.mocked(createScreenPreset).mockResolvedValue({
      preset_id: 'new', name: '新方案',
    } as never)
    vi.mocked(updateScreenPreset).mockResolvedValue({
      preset_id: 'p1', name: '更新方案',
    } as never)
    vi.mocked(deleteScreenPreset).mockResolvedValue({ deleted: true })
    vi.mocked(presetToFormState).mockReturnValue({
      state: formState({ selectedSignals: ['a'] }),
      staleConditions: 0,
      staleSignals: 0,
    })
  })

  it('refreshes the preset list and ignores list failures', async () => {
    const { presets } = setup()

    await presets.refreshScreenPresets()
    expect(presets.screenPresets.value).toHaveLength(1)

    vi.mocked(fetchScreenPresets).mockRejectedValueOnce(new Error('断开'))
    await presets.refreshScreenPresets()
    expect(presets.screenPresets.value).toHaveLength(1)
  })

  it('loads a selected preset into the form and reports stale references', async () => {
    const { presets, form, showMessage, parseCustomFormula } = setup()
    await expect(presets.loadSelectedPreset()).resolves.toBeNull()

    presets.selectedPresetId.value = 'p1'
    vi.mocked(presetToFormState).mockReturnValueOnce({
      state: formState({ conditions: [], mode: 'custom', formulaText: ' CLOSE > OPEN ' }),
      staleConditions: 1,
      staleSignals: 2,
    })

    const outcome = await presets.loadSelectedPreset()

    expect(outcome).toEqual({ name: '方案一', stale: 3 })
    expect(form.formulaText).toBe(' CLOSE > OPEN ')
    expect(form.conditions).toHaveLength(1)
    expect(parseCustomFormula).toHaveBeenCalled()
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('1 条条件引用了当前不存在的指标'))
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('2 个信号已不存在'))
    expect(presets.presetBusy.value).toBe(false)
  })

  it('normalizes conditions for preset mode and reports ranking removal', async () => {
    const { presets, form, customMetadata, parseCustomFormula, showMessage } = setup()
    presets.selectedPresetId.value = 'p1'
    parseCustomFormula.mockImplementationOnce(async () => {
      customMetadata.value = {} as never
    })
    vi.mocked(presetToFormState).mockReturnValueOnce({
      state: formState({ mode: 'custom', formulaText: 'CLOSE > OPEN', rankingValue: 'gone', conditions: [] }),
      staleConditions: 0,
      staleSignals: 0,
    })

    await presets.loadSelectedPreset()

    expect(form.rankingValue).toBe('')
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('排序指标已不可用，已清除'))
  })

  it('reports preset load failures and resets the busy flag', async () => {
    const { presets, showMessage } = setup()
    presets.selectedPresetId.value = 'p1'
    vi.mocked(getScreenPreset).mockRejectedValueOnce(new Error('不存在'))

    await expect(presets.loadSelectedPreset()).resolves.toBeNull()
    expect(showMessage).toHaveBeenCalledWith('方案加载失败: 不存在', true)
    expect(presets.presetBusy.value).toBe(false)
  })

  it('runs quick screen only after a successful load and highlights stale references', async () => {
    const { presets, showMessage, submit } = setup()
    await presets.quickScreen()
    expect(submit).not.toHaveBeenCalled()

    presets.selectedPresetId.value = 'p1'
    await presets.quickScreen()
    expect(submit).toHaveBeenCalledTimes(1)
    expect(showMessage).toHaveBeenCalledWith('已按方案「方案一」扫描完成。')

    vi.mocked(presetToFormState).mockReturnValueOnce({
      state: formState(),
      staleConditions: 1,
      staleSignals: 0,
    })
    await presets.quickScreen()
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('1 项引用了当前不存在的指标'), true)
  })

  it('saves a new preset, reporting validation notes and failures', async () => {
    const { presets, errors, showMessage } = setup()
    await presets.savePresetAsNew()
    expect(errors.value.presetName).toBe('请输入方案名称。')

    presets.presetName.value = ' 新方案 '
    await presets.savePresetAsNew()
    expect(createScreenPreset).toHaveBeenCalledWith(expect.objectContaining({ name: '新方案' }))
    expect(presets.selectedPresetId.value).toBe('new')
    expect(showMessage).toHaveBeenCalledWith('已保存方案「新方案」。', false)

    presets.presetName.value = '带提示'
    vi.mocked(createScreenPreset).mockResolvedValueOnce({
      preset_id: 'n2', name: '带提示', notes: ['已忽略不可用指标'],
    } as never)
    await presets.savePresetAsNew()
    expect(showMessage).toHaveBeenLastCalledWith('已保存方案「带提示」，但内容被调整过：已忽略不可用指标', true)

    vi.mocked(createScreenPreset).mockRejectedValueOnce(new Error('重名'))
    await presets.savePresetAsNew()
    expect(showMessage).toHaveBeenLastCalledWith('方案保存失败: 重名', true)
  })

  it('overwrites, renames and deletes the selected preset', async () => {
    const { presets, errors, showMessage } = setup()
    await presets.overwritePreset()
    expect(updateScreenPreset).not.toHaveBeenCalled()

    presets.selectedPresetId.value = 'p1'
    await presets.overwritePreset()
    expect(updateScreenPreset).toHaveBeenCalledWith('p1', { payload: expect.any(Object) })
    expect(showMessage).toHaveBeenLastCalledWith('已用当前设置覆盖方案「更新方案」。')

    vi.mocked(updateScreenPreset).mockRejectedValueOnce(new Error('覆盖冲突'))
    await presets.overwritePreset()
    expect(showMessage).toHaveBeenLastCalledWith('方案覆盖失败: 覆盖冲突', true)

    presets.presetName.value = ' '
    await presets.renamePreset()
    expect(errors.value.presetName).toBe('请输入新的方案名称。')
    presets.presetName.value = ' 改名 '
    await presets.renamePreset()
    expect(showMessage).toHaveBeenLastCalledWith('方案已重命名为「更新方案」。')
    vi.mocked(updateScreenPreset).mockRejectedValueOnce(new Error('重命名冲突'))
    await presets.renamePreset()
    expect(showMessage).toHaveBeenLastCalledWith('方案重命名失败: 重命名冲突', true)

    presets.selectedPresetId.value = ''
    await presets.deleteSelectedPreset()
    expect(deleteScreenPreset).not.toHaveBeenCalled()
    presets.selectedPresetId.value = 'p1'
    await presets.deleteSelectedPreset()
    expect(deleteScreenPreset).toHaveBeenCalledWith('p1')
    expect(presets.selectedPresetId.value).toBe('')
    expect(showMessage).toHaveBeenLastCalledWith('已删除方案。')
    presets.selectedPresetId.value = 'p1'
    vi.mocked(deleteScreenPreset).mockRejectedValueOnce(new Error('删除失败'))
    await presets.deleteSelectedPreset()
    expect(showMessage).toHaveBeenLastCalledWith('方案删除失败: 删除失败', true)
  })

  it('imports legacy local condition sets and skips failures', async () => {
    localStorage.setItem('aquest.condition-sets.v1', JSON.stringify([
      {
        id: 'c1', name: '旧组合一', ruleMode: 'conditions', selectedSignals: [],
        conditions: [], combineMode: 'all', mode: 'preset', formulaText: '', formulaParameters: {},
      },
      {
        id: 'c2', name: '旧组合二', ruleMode: 'conditions', selectedSignals: [],
        conditions: [], combineMode: 'all', mode: 'preset', formulaText: '', formulaParameters: {},
      },
    ]))
    const { presets, showMessage } = setup()
    expect(presets.legacyConditionSets.value).toHaveLength(2)

    vi.mocked(createScreenPreset)
      .mockRejectedValueOnce(new Error('重名'))
      .mockResolvedValueOnce({ preset_id: 'imported', name: '旧组合二' } as never)
    await presets.importLegacyConditionSets()
    expect(importedCalls()).toEqual([
      { name: '旧组合一', payload: { from: '旧组合一' } },
      { name: '旧组合二', payload: { from: '旧组合二' } },
    ])
    expect(showMessage).toHaveBeenLastCalledWith('已导入 1 个本地指标组合为筛选方案。', false)

    vi.mocked(createScreenPreset).mockRejectedValue(new Error('全部失败'))
    await presets.importLegacyConditionSets()
    expect(showMessage).toHaveBeenLastCalledWith('没有导入任何组合（可能已重名）。', true)
    expect(presets.presetBusy.value).toBe(false)
  })
})

function importedCalls() {
  return vi.mocked(createScreenPreset).mock.calls.map(([payload]) => payload)
}
