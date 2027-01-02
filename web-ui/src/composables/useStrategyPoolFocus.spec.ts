import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import {
  createFocusGroup,
  deleteFocusGroup,
  fetchFocusGroups,
  renameFocusGroup,
  setFocusMembership,
  type StrategyPoolFocusGroup,
} from '../api/strategyPool'
import type { StrategyPoolEntry, StrategyPoolFocusItem, StrategyPoolSignal } from '../types'
import { symbol } from '../utils/strategyPoolStatus'
import { useStrategyPoolFocus } from './useStrategyPoolFocus'

vi.mock('../api/strategyPool', () => ({
  createFocusGroup: vi.fn(),
  deleteFocusGroup: vi.fn(),
  fetchFocusGroups: vi.fn(),
  renameFocusGroup: vi.fn(),
  setFocusMembership: vi.fn(),
}))

const item = (code: string, name = code): StrategyPoolFocusItem => ({ market: 'SH', code, name })
const group = (id: string, name: string, items: StrategyPoolFocusItem[]): StrategyPoolFocusGroup => ({ id, name, items })
const defaultGroup = () => group('default', '默认分组', [])
const entry = (code: string): StrategyPoolEntry => ({ market: 'SH', code, name: code } as StrategyPoolEntry)

function setup() {
  const errorMessage = ref('')
  const describeError = vi.fn((error: unknown) => (error instanceof Error ? error.message : '加载失败'))
  const focus = useStrategyPoolFocus({
    entries: ref([entry('600000'), entry('600001')]),
    signalStates: ref<StrategyPoolSignal[]>([]),
    heldSymbols: ref(new Set<string>()),
    objective: ref(null),
    errorMessage,
    describeError,
  })
  return { focus, errorMessage, describeError }
}

describe('useStrategyPoolFocus', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(fetchFocusGroups).mockResolvedValue([defaultGroup()])
    vi.mocked(createFocusGroup).mockResolvedValue([defaultGroup(), group('g1', '核心', [item('600000')])])
    vi.mocked(renameFocusGroup).mockResolvedValue([defaultGroup(), group('g1', '新核心', [item('600000')])])
    vi.mocked(deleteFocusGroup).mockResolvedValue([defaultGroup()])
    vi.mocked(setFocusMembership).mockResolvedValue([defaultGroup(), group('g1', '核心', [item('600000')])])
  })

  it('loads focus groups and reports failures without leaving the pending flag stuck', async () => {
    const { focus, errorMessage, describeError } = setup()

    await focus.loadFocus()
    expect(focus.groups.value).toHaveLength(1)
    expect(focus.focusPending.value).toBe(false)
    expect(focus.focusLoadError.value).toBe(false)

    vi.mocked(fetchFocusGroups).mockRejectedValueOnce(new Error('网络断开'))
    await focus.loadFocus()
    expect(focus.focusLoadError.value).toBe(true)
    expect(errorMessage.value).toBe('网络断开')
    expect(focus.focusPending.value).toBe(true)
    expect(describeError).toHaveBeenCalled()

    errorMessage.value = '旧错误'
    vi.mocked(fetchFocusGroups).mockResolvedValueOnce([defaultGroup(), group('g1', '核心', [item('600000')])])
    await focus.loadFocus()
    expect(focus.focusLoadError.value).toBe(false)
    expect(errorMessage.value).toBe('')
  })

  it('exposes custom group tags, active rows and missing focus rows', async () => {
    const { focus } = setup()
    vi.mocked(fetchFocusGroups).mockResolvedValueOnce([
      defaultGroup(),
      group('g1', '核心', [item('600000'), item('600002')]),
      group('g2', '观察', [item('600000')]),
    ])
    await focus.loadFocus()

    expect(focus.groupTagsOf(symbol({ market: 'SH', code: '600000' }))).toEqual(['核心', '观察'])
    expect(focus.groupTagsOf('SH:600001')).toEqual([])
    expect(focus.focusRows.value).toHaveLength(0)
    expect(focus.focusMissingCount.value).toBe(0)

    focus.activeGroupId.value = 'g1'
    expect(focus.focusItems.value.map((row) => row.code)).toEqual(['600000', '600002'])
    expect(focus.focusRows.value.map((row) => row.code)).toEqual(['600000'])
    expect(focus.focusMissingCount.value).toBe(1)
  })

  it('selects focus membership for a row and skips toggling while a request is pending', async () => {
    const { focus } = setup()
    await focus.loadFocus()

    focus.toggleFollow({ market: 'SH', code: '600000', name: '浦发银行' })
    expect(focus.selectedTarget.value).toEqual({ market: 'SH', code: '600000', name: '浦发银行' })
    expect(focus.selectedGroupIds.value).toEqual([])

    focus.focusPending.value = true
    focus.toggleFollow({ market: 'SH', code: '600001', name: '' })
    expect(focus.selectedTarget.value?.code).toBe('600000')
  })

  it('removes focus membership and surfaces action errors', async () => {
    const { focus, errorMessage } = setup()
    await focus.loadFocus()

    await focus.removeFocus({ market: 'SH', code: '600000', name: '浦发银行' })
    expect(setFocusMembership).toHaveBeenCalledWith({ market: 'SH', code: '600000', name: '浦发银行' }, [])
    expect(focus.groups.value).toHaveLength(2)

    vi.mocked(setFocusMembership).mockRejectedValueOnce(new Error('保存失败'))
    await focus.removeFocus({ market: 'SH', code: '600001', name: '' })
    expect(errorMessage.value).toBe('保存失败')
  })

  it('saves membership only when a target is selected and keeps it on failure', async () => {
    const { focus } = setup()
    await focus.loadFocus()
    focus.selectedGroupIds.value = ['g1']

    await focus.saveMembership()
    expect(setFocusMembership).not.toHaveBeenCalled()

    focus.selectedTarget.value = item('600000')
    vi.mocked(setFocusMembership).mockRejectedValueOnce(new Error('保存失败'))
    await focus.saveMembership()
    expect(focus.selectedTarget.value).toEqual(item('600000'))

    await focus.saveMembership()
    expect(focus.selectedTarget.value).toBeNull()
  })

  it('adds groups and auto-selects the created group for the current target', async () => {
    const { focus } = setup()
    await focus.loadFocus()
    focus.selectedTarget.value = item('600001')

    await expect(focus.addGroup('核心')).resolves.toBe(true)
    expect(focus.selectedGroupIds.value).toEqual(['g1'])

    vi.mocked(createFocusGroup).mockRejectedValueOnce(new Error('重名'))
    await expect(focus.addGroup('核心')).resolves.toBe(false)

    focus.selectedTarget.value = null
    await expect(focus.addGroup('观察')).resolves.toBe(true)
  })

  it('renames groups and resets the active group when the active group is removed', async () => {
    const { focus } = setup()
    await focus.loadFocus()
    focus.activeGroupId.value = 'g1'

    await focus.renameGroup('g1', '新核心')
    expect(renameFocusGroup).toHaveBeenCalledWith('g1', '新核心')

    await focus.removeGroup('g1')
    expect(deleteFocusGroup).toHaveBeenCalledWith('g1')
    expect(focus.activeGroupId.value).toBe('default')

    focus.activeGroupId.value = 'g1'
    vi.mocked(deleteFocusGroup).mockRejectedValueOnce(new Error('删除失败'))
    await focus.removeGroup('g1')
    expect(focus.activeGroupId.value).toBe('g1')
  })

  it('prunes missing focus items and reloads groups when the update fails', async () => {
    const { focus, errorMessage } = setup()

    await focus.pruneMissingFocus()
    expect(setFocusMembership).not.toHaveBeenCalled()

    focus.activeGroupId.value = 'g1'
    vi.mocked(fetchFocusGroups).mockResolvedValueOnce([
      defaultGroup(),
      group('g1', '核心', [item('600000'), item('600002')]),
    ])
    await focus.loadFocus()
    vi.mocked(setFocusMembership).mockResolvedValueOnce([defaultGroup(), group('g1', '核心', [item('600000')])])
    await focus.pruneMissingFocus()
    expect(setFocusMembership).toHaveBeenCalledTimes(1)
    expect(focus.focusMissingCount.value).toBe(0)

    focus.activeGroupId.value = 'g1'
    vi.mocked(fetchFocusGroups).mockResolvedValueOnce([defaultGroup(), group('g1', '核心', [item('600002')])])
    await focus.loadFocus()
    vi.mocked(setFocusMembership).mockRejectedValueOnce(new Error('刷新失败'))
    vi.mocked(fetchFocusGroups).mockResolvedValueOnce([defaultGroup()])
    await focus.pruneMissingFocus()
    expect(focus.groups.value).toEqual([defaultGroup()])
    expect(errorMessage.value).toBe('刷新失败')
  })
})
