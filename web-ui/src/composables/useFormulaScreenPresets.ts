import { ref, type ComputedRef, type Ref } from 'vue'

import {
  createScreenPreset,
  deleteScreenPreset,
  fetchScreenPresets,
  getScreenPreset,
  updateScreenPreset,
} from '../api/screenPresets'
import type {
  CustomFormulaMetadata,
  FormulaScreenMetadata,
  SavedConditionSet,
  ScreenFormState,
  ScreenPresetSummary,
  ValueDefinition,
} from '../types'
import {
  emptyCondition,
  loadSavedConditionSets,
  normalizeConditionsToAvailableValues,
  normalizeRankingToAvailableValues,
} from '../utils/formulaScreen'
import {
  buildPresetPayload,
  conditionSetToPayload,
  presetLoadMessage,
  presetToFormState,
} from '../utils/screenPresets'

interface FormulaScreenPresetsOptions {
  form: ScreenFormState
  errors: Ref<Record<string, string>>
  customMetadata: Ref<CustomFormulaMetadata | null>
  parsedFormulaText: Ref<string>
  metadata: Ref<FormulaScreenMetadata | null>
  availableValues: ComputedRef<ValueDefinition[]>
  parseCustomFormula: () => Promise<void>
  showMessage: (text: string, isError?: boolean) => void
  describeError: (error: unknown, context: string) => string
  submit: () => Promise<boolean>
}

/** 加载结果。stale 是「引用了当前不存在的指标 / 信号」的项数，必须往上传。 */
export interface PresetLoadOutcome {
  name: string
  stale: number
}

/** 公式选股筛选方案的列表、加载、保存、覆盖、重命名、删除与旧数据导入。 */
export function useFormulaScreenPresets(options: FormulaScreenPresetsOptions) {
  const {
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
  } = options

  const screenPresets = ref<ScreenPresetSummary[]>([])
  const selectedPresetId = ref('')
  const presetName = ref('')
  const presetBusy = ref(false)
  // 旧的「指标组合」存在浏览器本地、只存条件。页面不再提供保存入口，但读出来
  // 让用户一键转成方案——数据不能凭空丢掉。
  const legacyConditionSets = ref<SavedConditionSet[]>(loadSavedConditionSets())

  function apiMessage(error: unknown, context: string): string {
    return describeError(error, context)
  }

  async function refreshScreenPresets(): Promise<void> {
    try {
      screenPresets.value = await fetchScreenPresets()
    } catch {
      // 列表拉不到不影响扫描，只在方案区留空即可。
    }
  }

  async function loadSelectedPreset(): Promise<PresetLoadOutcome | null> {
    const presetId = selectedPresetId.value
    if (!presetId) return null
    presetBusy.value = true
    try {
      const preset = await getScreenPreset(presetId)
      const result = presetToFormState(preset.payload, {
        valueIds: availableValues.value.map((value) => value.id),
        signalIds: metadata.value?.indicators.flatMap(
          (indicator) => (indicator.signals ?? []).map((signal) => signal.id),
        ) ?? [],
      })
      const state = result.state
      form.mode = state.mode
      form.ruleMode = state.ruleMode
      form.selectedSignals = [...state.selectedSignals]
      form.conditions = state.conditions.length > 0 ? state.conditions : [emptyCondition()]
      form.combineMode = state.combineMode
      form.minimumMatches = state.minimumMatches
      form.universe = state.universe
      form.universeFile = state.universeFile
      form.instrumentTypes = [...state.instrumentTypes]
      form.boards = [...state.boards]
      form.excludeSt = state.excludeSt
      form.workers = state.workers
      form.period = state.period
      form.formulaText = state.formulaText
      form.formulaParameters = { ...state.formulaParameters }
      form.rankingValue = state.rankingValue ?? ''
      form.rankingOrder = state.rankingOrder ?? 'desc'
      const requestedRankingValue = form.rankingValue
      customMetadata.value = null
      parsedFormulaText.value = ''
      errors.value = {}
      if (form.mode === 'custom' && form.formulaText.trim()) await parseCustomFormula()
      else normalizeConditionsToAvailableValues(form, availableValues.value)
      normalizeRankingToAvailableValues(
        form,
        availableValues.value.filter((value) => value.rankable === true),
        metadata.value,
        customMetadata.value,
      )
      const rankingUnavailable = Boolean(requestedRankingValue && !form.rankingValue)
      presetName.value = preset.name
      showMessage(
        presetLoadMessage(preset.name, result)
        + (rankingUnavailable ? ' 排序指标已不可用，已清除。' : ''),
      )
      return { name: preset.name, stale: result.staleConditions + result.staleSignals }
    } catch (error) {
      showMessage(apiMessage(error, '方案加载失败'), true)
      return null
    } finally {
      presetBusy.value = false
    }
  }

  /** 一键选股：加载方案后立刻扫描，省掉「加载 → 滚到底部点扫描」两步。 */
  async function quickScreen(): Promise<void> {
    const loaded = await loadSelectedPreset()
    if (!loaded) return
    const scanned = await submit()
    if (loaded.stale > 0) {
      // 失效引用比「扫描完成」重要：结果里的条件已经被悄悄换过，不能只报喜。
      showMessage(`已按方案「${loaded.name}」扫描，但有 ${loaded.stale} 项引用了当前不存在的指标或信号、已被替换，请先核对条件。`, true)
    } else if (scanned) {
      showMessage(`已按方案「${loaded.name}」扫描完成。`)
    }
  }

  async function savePresetAsNew(): Promise<void> {
    const name = presetName.value.trim()
    if (!name) {
      errors.value = { ...errors.value, presetName: '请输入方案名称。' }
      return
    }
    errors.value = { ...errors.value, presetName: '' }
    presetBusy.value = true
    try {
      const created = await createScreenPreset({ name, payload: buildPresetPayload(form) })
      await refreshScreenPresets()
      selectedPresetId.value = created.preset_id
      showMessage(
        created.notes?.length
          ? `已保存方案「${created.name}」，但内容被调整过：${created.notes.join('；')}`
          : `已保存方案「${created.name}」。`,
        Boolean(created.notes?.length),
      )
    } catch (error) {
      showMessage(apiMessage(error, '方案保存失败'), true)
    } finally {
      presetBusy.value = false
    }
  }

  async function overwritePreset(): Promise<void> {
    const presetId = selectedPresetId.value
    if (!presetId) return
    presetBusy.value = true
    try {
      const updated = await updateScreenPreset(presetId, { payload: buildPresetPayload(form) })
      await refreshScreenPresets()
      showMessage(`已用当前设置覆盖方案「${updated.name}」。`)
    } catch (error) {
      showMessage(apiMessage(error, '方案覆盖失败'), true)
    } finally {
      presetBusy.value = false
    }
  }

  async function renamePreset(): Promise<void> {
    const presetId = selectedPresetId.value
    const name = presetName.value.trim()
    if (!presetId) return
    if (!name) {
      errors.value = { ...errors.value, presetName: '请输入新的方案名称。' }
      return
    }
    presetBusy.value = true
    try {
      const updated = await updateScreenPreset(presetId, { name })
      await refreshScreenPresets()
      showMessage(`方案已重命名为「${updated.name}」。`)
    } catch (error) {
      showMessage(apiMessage(error, '方案重命名失败'), true)
    } finally {
      presetBusy.value = false
    }
  }

  async function deleteSelectedPreset(): Promise<void> {
    const presetId = selectedPresetId.value
    if (!presetId) return
    presetBusy.value = true
    try {
      await deleteScreenPreset(presetId)
      selectedPresetId.value = ''
      presetName.value = ''
      await refreshScreenPresets()
      showMessage('已删除方案。')
    } catch (error) {
      showMessage(apiMessage(error, '方案删除失败'), true)
    } finally {
      presetBusy.value = false
    }
  }

  async function importLegacyConditionSets(): Promise<void> {
    presetBusy.value = true
    let imported = 0
    try {
      for (const set of legacyConditionSets.value) {
        try {
          await createScreenPreset({
            name: set.name.slice(0, 60),
            payload: conditionSetToPayload(set),
          })
          imported += 1
        } catch {
          // 重名或名字非法就跳过这一个，不中断其余的导入。
        }
      }
      await refreshScreenPresets()
      showMessage(
        imported > 0
          ? `已导入 ${imported} 个本地指标组合为筛选方案。`
          : '没有导入任何组合（可能已重名）。',
        imported === 0,
      )
    } finally {
      presetBusy.value = false
    }
  }

  return {
    screenPresets,
    selectedPresetId,
    presetName,
    presetBusy,
    legacyConditionSets,
    refreshScreenPresets,
    loadSelectedPreset,
    quickScreen,
    savePresetAsNew,
    overwritePreset,
    renamePreset,
    deleteSelectedPreset,
    importLegacyConditionSets,
  }
}
