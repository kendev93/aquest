import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../api/client'
import * as settingsApi from '../api/settings'
import type { AppSettingSection } from '../types'
import SettingsPage from './SettingsPage.vue'

vi.mock('../api/settings', async () => {
  const actual = await vi.importActual<typeof import('../api/settings')>('../api/settings')
  return { ...actual, fetchSettings: vi.fn(), saveSettings: vi.fn() }
})

function sections(): AppSettingSection[] {
  return [
    {
      key: 'market',
      title: '行情与自动同步',
      description: '控制收盘后的在线行情同步。',
      items: [
        {
          key: 'auto_sync_enabled',
          label: '自动同步行情',
          description: '启动后及收盘后自动检查并同步最新交易日日线。',
          kind: 'bool',
          value: true,
          source: 'default',
          env_var: 'AQUEST_AUTO_SYNC_ENABLED',
          restart_required: false,
          unit: null,
          minimum: null,
          maximum: null,
        },
        {
          key: 'auto_sync_check_interval_seconds',
          label: '自动同步检查间隔',
          description: '后台多久检查一次是否到了自动同步时间。',
          kind: 'int',
          value: 15,
          source: 'env',
          env_var: 'AQUEST_AUTO_SYNC_CHECK_INTERVAL_SECONDS',
          restart_required: false,
          unit: '分钟',
          minimum: 1,
          maximum: 1440,
        },
      ],
    },
    {
      key: 'research',
      title: '研究与性能',
      description: '控制研究任务的并发与内存预算。',
      items: [
        {
          key: 'discovery_workers',
          label: '策略发现评估进程数',
          description: 'auto 表示按 CPU 与内存自动分配。',
          kind: 'auto_int',
          value: 1,
          source: 'saved',
          env_var: 'AQUEST_DISCOVERY_WORKERS',
          restart_required: false,
          unit: '个',
          minimum: 1,
          maximum: 8,
        },
      ],
    },
  ]
}

describe('SettingsPage', () => {
  let wrappers: ReturnType<typeof mount>[] = []

  function mountPage() {
    const wrapper = mount(SettingsPage)
    wrappers.push(wrapper)
    return wrapper
  }

  beforeEach(() => {
    wrappers = []
    vi.clearAllMocks()
    vi.mocked(settingsApi.fetchSettings).mockResolvedValue(sections())
    vi.mocked(settingsApi.saveSettings).mockResolvedValue({
      saved: ['auto_sync_enabled'],
      restart_required: [],
    })
  })

  afterEach(() => {
    wrappers.forEach((wrapper) => wrapper.unmount())
    wrappers = []
  })

  it('renders Chinese sections, labels, values and source badges', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="settings-section-market"]').text()).toContain('行情与自动同步')
    expect(wrapper.get('[data-testid="setting-row-auto_sync_enabled"]').text()).toContain('自动同步行情')
    expect(wrapper.get('[data-testid="setting-source-auto_sync_enabled"]').text()).toBe('默认值')
    expect(wrapper.get('[data-testid="setting-source-auto_sync_check_interval_seconds"]').text()).toBe('环境变量')
    expect(wrapper.get('[data-testid="setting-env-hint-auto_sync_check_interval_seconds"]').text()).toContain('AQUEST_AUTO_SYNC_CHECK_INTERVAL_SECONDS')
    expect(wrapper.get<HTMLInputElement>('[data-testid="setting-input-auto_sync_check_interval_seconds"]').element.value).toBe('15')
  })

  it('saves only changed settings and reports immediate effect', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="setting-input-auto_sync_enabled"]').setValue(false)
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(settingsApi.saveSettings).toHaveBeenCalledWith({ auto_sync_enabled: false })
    expect(wrapper.get('[data-testid="settings-message"]').text()).toContain('立即生效')
  })

  it('uses the save acknowledgement without requiring a second read', async () => {
    vi.mocked(settingsApi.saveSettings).mockResolvedValueOnce({
      saved: ['auto_sync_enabled'], restart_required: [], scheduler_reload_failed: true,
    })
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[data-testid="setting-input-auto_sync_enabled"]').setValue(false)
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(settingsApi.fetchSettings).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="setting-source-auto_sync_enabled"]').text()).toBe('页面设置')
    expect(wrapper.get('[data-testid="settings-message"]').text()).toContain('后台调度未能刷新')
    expect(wrapper.get<HTMLButtonElement>('[data-testid="settings-save"]').element.disabled).toBe(true)
  })

  it('discards changes without writing the settings', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[data-testid="setting-input-auto_sync_enabled"]').setValue(false)
    await wrapper.get('[data-testid="settings-discard"]').trigger('click')
    expect(wrapper.get<HTMLInputElement>('[data-testid="setting-input-auto_sync_enabled"]').element.checked).toBe(true)
    expect(settingsApi.saveSettings).not.toHaveBeenCalled()
  })

  it('supports auto mode for auto_int settings', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="setting-auto-discovery_workers"]').setValue(true)
    expect(wrapper.get<HTMLInputElement>('[data-testid="setting-input-discovery_workers"]').element.disabled).toBe(true)
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(settingsApi.saveSettings).toHaveBeenCalledWith({ discovery_workers: 'auto' })
  })

  it('validates number ranges before submitting', async () => {
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="setting-input-auto_sync_check_interval_seconds"]').setValue('0')
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(settingsApi.saveSettings).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="settings-error"]').text()).toContain('不能小于 1分钟')
  })

  it('lists settings that require a restart after saving', async () => {
    vi.mocked(settingsApi.saveSettings).mockResolvedValue({
      saved: ['auto_sync_enabled'],
      restart_required: ['auto_sync_enabled'],
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="setting-input-auto_sync_enabled"]').setValue(false)
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="settings-restart-list"]').text()).toContain('自动同步行情')
    expect(wrapper.get('[data-testid="settings-message"]').text()).toContain('需要重启服务后生效')
  })

  it('shows server validation errors', async () => {
    vi.mocked(settingsApi.saveSettings).mockRejectedValue(new ApiError('页面保存失败', 422))
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="setting-input-auto_sync_enabled"]').setValue(false)
    await wrapper.get('[data-testid="settings-save"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="settings-error"]').text()).toContain('页面保存失败')
  })
})
