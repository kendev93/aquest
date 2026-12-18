import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from './client'
import { fetchSettings, saveSettings } from './settings'

describe('settings API', () => {
  beforeEach(() => vi.restoreAllMocks())

  it('loads setting sections', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
      data: { sections: [{ key: 'market', title: '行情与自动同步', description: '', items: [] }] },
    }), { status: 200 }))

    await expect(fetchSettings()).resolves.toMatchObject([{ key: 'market', title: '行情与自动同步' }])
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/settings')
  })

  it('saves setting values and returns restart requirements', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
      data: { saved: ['auto_sync_enabled'], restart_required: [] },
    }), { status: 200 }))

    await expect(saveSettings({ auto_sync_enabled: false })).resolves.toEqual({
      saved: ['auto_sync_enabled'],
      restart_required: [],
    })
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/v1/settings')
    expect(init?.method).toBe('PUT')
    expect(JSON.parse(String(init?.body))).toEqual({ values: { auto_sync_enabled: false } })
  })

  it('surfaces server-side validation messages', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
      error: { code: 'invalid_settings', message: '自动同步检查间隔不能小于 1分钟' },
    }), { status: 422 }))

    await expect(saveSettings({ auto_sync_enabled: 'bad' })).rejects.toMatchObject({
      name: 'ApiError',
      status: 422,
      message: '自动同步检查间隔不能小于 1分钟',
    } satisfies Partial<ApiError>)
  })
})
