import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  addStrategyPoolFocus,
  cancelStrategyPoolJob,
  clearStrategyPoolOverride,
  createFocusGroup,
  createStrategyPoolJob,
  deleteFocusGroup,
  fetchFocusGroups,
  fetchPoolSignalDays,
  fetchResearchSettings,
  fetchStrategyPoolEntries,
  fetchStrategyPoolFocus,
  fetchStrategyPoolJobStats,
  fetchStrategyPoolJobs,
  fetchStrategyPoolResearchEstimate,
  fetchStrategyPoolSignalGap,
  getStrategyPoolJob,
  removeStrategyPoolFocus,
  renameFocusGroup,
  saveResearchSettings,
  saveStrategyPoolOverride,
  setFocusMembership,
} from './strategyPool'
import type { StrategyPoolCandidate } from '../types'

const candidate: StrategyPoolCandidate = {
  candidate_id: 'c1',
  buy_rule: { signals: ['technical.macd'] },
  sell_rule: { signals: ['technical.rsi14'] },
  config: { stop_loss_pct: 0.08 },
}

afterEach(() => vi.unstubAllGlobals())

describe('strategy pool API', () => {
  it('requests entries with the selected optimization objective', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { items: [{ market: 'SH', code: '600000' }] } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const entries = await fetchStrategyPoolEntries('sharpe')

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/entries?objective=sharpe')
    expect(entries[0]?.code).toBe('600000')
  })

  it('submits asynchronous signal scans and returns their durable task id', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { job_id: 'pool-job-1', status: 'queued' } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const job = await createStrategyPoolJob({ mode: 'signals', objective: 'annual_return' })

    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({
      mode: 'signals',
      objective: 'annual_return',
    })
    expect(job.job_id).toBe('pool-job-1')
  })

  it('loads completed job results and applies a mode-specific manual candidate', async () => {
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { job_id: 'j1', status: 'completed', result: { mode: 'single' } } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { code: '600000' } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const job = await getStrategyPoolJob('j1')
    const benchmark = { full_period: { total_return: 0.2 } }
    await saveStrategyPoolOverride('SH', '600000', 'annual_return', candidate, benchmark)

    expect(job.result?.mode).toBe('single')
    expect(fetch.mock.calls[1]?.[0]).toBe('/api/v1/strategy-pool/entries/SH/600000/overrides/annual_return')
    expect(JSON.parse(String(fetch.mock.calls[1]?.[1]?.body))).toEqual({ candidate, benchmark })
  })

  it('lists durable pool job summaries', async () => {
    const items = [{ job_id: 'job-1', mode: 'single', status: 'completed' }]
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { items } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const jobs = await fetchStrategyPoolJobs()

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/jobs')
    expect(jobs).toEqual(items)
  })

  it('reads task duration stats from the separate stats route', async () => {
    // /jobs/stats 必须原样请求：后端把它注册在 /jobs/{job_id} 之前，写成别的路径会 404。
    const stats = { sample_limit: 60, modes: { full: { samples: 3, median_duration_seconds: 2400 } } }
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: stats }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(fetchStrategyPoolJobStats()).resolves.toEqual(stats)

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/jobs/stats')
  })

  it('cancels a pool job by its encoded task id', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { cancelled: true } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const result = await cancelStrategyPoolJob('job/1')

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/jobs/job%2F1/cancel')
    expect(fetch.mock.calls[0]?.[1]?.method).toBe('POST')
    expect(result.cancelled).toBe(true)
  })

  it('clears an override with DELETE', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: {} }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await clearStrategyPoolOverride('SH', '600000', 'sharpe')

    expect(fetch.mock.calls[0]?.[0]).toBe(
      '/api/v1/strategy-pool/entries/SH/600000/overrides/sharpe',
    )
    expect(fetch.mock.calls[0]?.[1]?.method).toBe('DELETE')
  })
})

  it('posts the incremental estimate with the same payload the run button sends', async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ data: { pending_symbols: 112, reusable_symbols: 4305 } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    const estimate = await fetchStrategyPoolResearchEstimate({ mode: 'full', rebuild: false, risk_trials: 3_000 })

    expect(estimate.pending_symbols).toBe(112)
    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/research-estimate')
    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({
      mode: 'full',
      rebuild: false,
      risk_trials: 3000,
    })
  })

  it('loads the signal gap with and without an objective filter', async () => {
    const gap = { days: ['2027-01-02'], latest: '2027-01-05' }
    const fetch = vi.fn().mockImplementation(async () => new Response(JSON.stringify({ data: gap }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(fetchStrategyPoolSignalGap()).resolves.toEqual(gap)
    await expect(fetchStrategyPoolSignalGap('sharpe')).resolves.toEqual(gap)

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/signals/gap')
    expect(fetch.mock.calls[1]?.[0]).toBe('/api/v1/strategy-pool/signals/gap?objective=sharpe')
  })

  it('falls back to an empty list when signal days or focus items are missing', async () => {
    const focusItem = { market: 'SH', code: '600000', name: '浦发银行', groups: [] }
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { items: [{ as_of_date: '2027-01-02', job_id: 'j1' }] } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { items: [focusItem] } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(fetchPoolSignalDays()).resolves.toEqual([])
    await expect(fetchPoolSignalDays()).resolves.toEqual([{ as_of_date: '2027-01-02', job_id: 'j1' }])
    await expect(fetchStrategyPoolFocus()).resolves.toEqual([])
    await expect(fetchStrategyPoolFocus()).resolves.toEqual([focusItem])
    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/signal-days')
    expect(fetch.mock.calls[2]?.[0]).toBe('/api/v1/strategy-pool/focus')
  })

  it('reads and saves research settings', async () => {
    const settings = { boards: ['main', 'chinext'], exclude_st: true }
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: settings }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: settings }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(fetchResearchSettings()).resolves.toEqual(settings)
    await expect(saveResearchSettings({ boards: ['main', 'chinext'], exclude_st: true })).resolves.toEqual(settings)

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/research-settings')
    expect(fetch.mock.calls[1]?.[0]).toBe('/api/v1/strategy-pool/research-settings')
    expect(fetch.mock.calls[1]?.[1]?.method).toBe('PUT')
    expect(JSON.parse(String(fetch.mock.calls[1]?.[1]?.body))).toEqual(settings)
  })

  it('adds and removes focus items, tolerating missing items in the response', async () => {
    const focusItem = { market: 'SH', code: '600000', name: '浦发银行', groups: [] }
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { items: [focusItem] } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { items: [] } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(addStrategyPoolFocus('SH', '600000', '浦发银行')).resolves.toEqual([focusItem])
    await expect(removeStrategyPoolFocus('SH', '600000')).resolves.toEqual([])
    await expect(removeStrategyPoolFocus('SH', '600000')).resolves.toEqual([])

    expect(fetch.mock.calls[0]?.[0]).toBe('/api/v1/strategy-pool/focus')
    expect(fetch.mock.calls[0]?.[1]?.method).toBe('POST')
    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({ market: 'SH', code: '600000', name: '浦发银行' })
    expect(fetch.mock.calls[1]?.[0]).toBe('/api/v1/strategy-pool/focus/SH/600000')
    expect(fetch.mock.calls[1]?.[1]?.method).toBe('DELETE')
  })

  it('manages focus groups with the expected methods, bodies and empty fallback', async () => {
    const groups = [{ id: 'g1', name: '核心', items: [] }]
    const fetch = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: {} }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { groups } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { groups } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { groups } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { groups } }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ data: { groups } }), { status: 200 }))
    vi.stubGlobal('fetch', fetch)

    await expect(fetchFocusGroups()).resolves.toEqual([])
    await expect(createFocusGroup('核心')).resolves.toEqual(groups)
    await expect(renameFocusGroup('g/1', '新名字')).resolves.toEqual(groups)
    await expect(deleteFocusGroup('g/1')).resolves.toEqual(groups)
    const item = { market: 'SH' as const, code: '600000', name: '浦发银行' }
    await expect(setFocusMembership(item, ['g1'])).resolves.toEqual(groups)

    expect(fetch.mock.calls[0]?.[1]?.method).toBe('GET')
    expect(fetch.mock.calls[1]?.[0]).toBe('/api/v1/strategy-pool/focus-groups')
    expect(fetch.mock.calls[1]?.[1]?.method).toBe('POST')
    expect(JSON.parse(String(fetch.mock.calls[1]?.[1]?.body))).toEqual({ name: '核心' })
    expect(fetch.mock.calls[2]?.[0]).toBe('/api/v1/strategy-pool/focus-groups/g%2F1')
    expect(fetch.mock.calls[2]?.[1]?.method).toBe('PUT')
    expect(fetch.mock.calls[3]?.[1]?.method).toBe('DELETE')
    expect(fetch.mock.calls[4]?.[0]).toBe('/api/v1/strategy-pool/focus-groups/membership')
    expect(JSON.parse(String(fetch.mock.calls[4]?.[1]?.body))).toEqual({ ...item, group_ids: ['g1'] })
  })
