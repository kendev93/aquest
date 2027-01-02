import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import { fetchScreenHistory, getScreenHistory } from '../api/formulaScreen'
import type { JobState, ResultsMeta, ScreenHistorySummary, ScreenResult } from '../types'
import { useFormulaScreenResultDetails } from './useFormulaScreenResultDetails'

vi.mock('../api/formulaScreen', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/formulaScreen')>()
  return { ...actual, fetchScreenHistory: vi.fn(), getScreenHistory: vi.fn() }
})

const result = (code: string, indicators: Record<string, unknown> = { a: 1, b: 2, c: 3, d: 4 }): ScreenResult => ({
  market: 'SH',
  code,
  name: code,
  signal_date: '20270102',
  indicator_values: indicators,
}) as unknown as ScreenResult

const meta = (total = 2): ResultsMeta => ({
  total_candidates: 2,
  total_scanned: 10,
  total_signals: total,
  errors: 0,
  skipped: 0,
}) as unknown as ResultsMeta

const historyItem = (id: string): ScreenHistorySummary => ({
  history_id: id,
  created_at: '2027-01-02T16:00:00+00:00',
  total_candidates: 3,
  total_scanned: 20,
  total_signals: 1,
  errors: 0,
  skipped: 0,
  result_count: 1,
}) as unknown as ScreenHistorySummary

function setup() {
  const job = ref<JobState | null>({ job_id: 'current', status: 'completed' } as JobState)
  const showMessage = vi.fn()
  const apiMessage = vi.fn((error: unknown, context: string) => (
    `${context}: ${error instanceof Error ? error.message : '失败'}`
  ))
  const details = useFormulaScreenResultDetails({ job, showMessage, apiMessage })
  return { details, job, showMessage, apiMessage }
}

describe('useFormulaScreenResultDetails', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(fetchScreenHistory).mockResolvedValue([historyItem('h1')])
    vi.mocked(getScreenHistory).mockResolvedValue({
      history_id: 'h1',
      created_at: '2027-01-02T16:00:00+00:00',
      results: [result('600000')],
      meta: meta(1),
    } as never)
  })

  it('derives keys and keeps up to three unique primary indicators per row', () => {
    const { details } = setup()
    const row = result('600000', { a: 1, b: 2, c: 3, d: 4 })

    expect(details.resultKey(row)).toBe('SH-600000')
    expect(details.indicatorOptions(row)).toEqual(['a', 'b', 'c', 'd'])
    expect(details.selectedIndicatorIds(row)).toEqual(['a', 'b', 'c'])

    details.setPrimaryIndicator(row, 1, 'd')
    expect(details.selectedIndicatorIds(row)).toEqual(['a', 'd', 'c'])

    details.setPrimaryIndicator(row, 2, 'c')
    expect(details.selectedIndicatorIds(row)).toEqual(['a', 'd', 'c'])

    details.setPrimaryIndicator(row, 0, 'b')
    expect(details.selectedIndicatorIds(row)).toEqual(['b', 'd', 'c'])
  })

  it('applies result payloads while clearing previous charts and selections', () => {
    const { details } = setup()
    const row = result('600000')
    details.setPrimaryIndicator(row, 0, 'b')
    details.expandedResultKey.value = 'SH-600000'
    details.resultCharts['SH-600000'] = { code: '600000' } as never
    details.resultChartErrors['SH-600000'] = '旧错误'
    details.resultChartLoading.value = 'SH-600000'

    details.applyResultPayload([row], meta())

    expect(details.results.value).toEqual([row])
    expect(details.resultMeta.value).toEqual(meta())
    expect(details.expandedResultKey.value).toBeNull()
    expect(details.resultChartLoading.value).toBeNull()
    expect(details.resultCharts).toEqual({})
    expect(details.resultChartErrors).toEqual({})
  })

  it('refreshes screen history and degrades to an empty list on failure', async () => {
    const { details } = setup()

    await details.refreshScreenHistory()
    expect(details.historyItems.value).toHaveLength(1)
    expect(details.historyLoading.value).toBe(false)

    vi.mocked(fetchScreenHistory).mockRejectedValueOnce(new Error('历史读取失败'))
    await details.refreshScreenHistory()
    expect(details.historyItems.value).toEqual([])
    expect(details.historyLoading.value).toBe(false)
  })

  it('loads a history record and rebuilds the job state from the matching summary', async () => {
    const { details, job, showMessage } = setup()
    details.historyItems.value = [historyItem('h1')]

    await details.loadScreenHistory('h1')

    expect(details.results.value).toHaveLength(1)
    expect(job.value).toMatchObject({
      job_id: 'h1',
      status: 'completed',
      progress: 1,
      total_candidates: 3,
      total_scanned: 20,
      total_signals: 1,
      errors: 0,
      skipped: 0,
    })
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('已加载历史筛选'))
  })

  it('falls back to record metadata when the history list has no matching item', async () => {
    const { details, job } = setup()
    details.historyItems.value = []
    vi.mocked(getScreenHistory).mockResolvedValueOnce({
      history_id: 'record-1',
      created_at: '2027-01-02T16:00:00+00:00',
      results: [result('600000')],
      meta: meta(2),
    } as never)

    await details.loadScreenHistory('missing')

    expect(job.value).toMatchObject({
      job_id: 'record-1',
      total_candidates: 2,
      total_scanned: 10,
      total_signals: 2,
    })
  })

  it('ignores stale history responses and reports load failures', async () => {
    const { details, job, showMessage, apiMessage } = setup()
    let resolveLoad: (value: Awaited<ReturnType<typeof getScreenHistory>>) => void = () => {}
    vi.mocked(getScreenHistory).mockReturnValueOnce(new Promise<Awaited<ReturnType<typeof getScreenHistory>>>((resolve) => { resolveLoad = resolve }))

    const pending = details.loadScreenHistory('h1')
    job.value = { job_id: 'other', status: 'running' } as JobState
    resolveLoad({
      history_id: 'h1',
      created_at: '2027-01-02T16:00:00+00:00',
      results: [result('600000')],
      meta: meta(1),
    } as never)
    await pending
    expect(details.results.value).toEqual([])

    vi.mocked(getScreenHistory).mockRejectedValueOnce(new Error('记录不存在'))
    await details.loadScreenHistory('gone')
    expect(apiMessage).toHaveBeenCalledWith(expect.any(Error), '历史筛选加载失败')
    expect(showMessage).toHaveBeenCalledWith('历史筛选加载失败: 记录不存在', true)
  })
})
