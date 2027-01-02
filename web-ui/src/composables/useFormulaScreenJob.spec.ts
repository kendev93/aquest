import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import {
  cancelJob,
  createJob,
  createSyncJob,
  getJob,
  getResults,
  getSyncJob,
} from '../api/formulaScreen'
import type { JobState, ResultsMeta, ScreenFormState, ScreenResult } from '../types'
import { useFormulaScreenJob } from './useFormulaScreenJob'

vi.mock('../api/formulaScreen', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/formulaScreen')>()
  return {
    ...actual,
    cancelJob: vi.fn(),
    createJob: vi.fn(),
    createSyncJob: vi.fn(),
    getJob: vi.fn(),
    getResults: vi.fn(),
    getSyncJob: vi.fn(),
  }
})

vi.mock('./useActiveJobResume', () => ({
  adoptActiveJob: vi.fn((active) => active),
  useActiveJobResume: vi.fn(() => ({ resumeActiveJob: vi.fn() })),
}))

const formState = (over: Partial<ScreenFormState> = {}): ScreenFormState => ({
  mode: 'preset',
  ruleMode: 'signals',
  selectedSignals: ['indicator_three.prepare_rally', 'indicator_three.accumulation_zone'],
  conditions: [],
  combineMode: 'at_least',
  minimumMatches: 2,
  universe: 'all',
  universeFile: '',
  instrumentTypes: [],
  boards: [],
  excludeSt: false,
  workers: 8,
  period: 'daily',
  formulaText: '',
  formulaParameters: {},
  ...over,
})

function setup(over: Partial<ScreenFormState> = {}) {
  const form = formState(over)
  const job = ref<JobState | null>(null)
  const errors = ref<Record<string, string>>({})
  const customMetadata = ref(null)
  const results = ref<ScreenResult[]>([])
  const resultMeta = ref<ResultsMeta | null>(null)
  const expandedResultKey = ref<string | null>(null)
  const applyResultPayload = vi.fn((nextResults: ScreenResult[], nextMeta: ResultsMeta) => {
    results.value = nextResults
    resultMeta.value = nextMeta
  })
  const refreshScreenHistory = vi.fn().mockResolvedValue(undefined)
  const showMessage = vi.fn()
  const apiMessage = vi.fn((error: unknown, context: string) => (
    `${context}: ${error instanceof Error ? error.message : '失败'}`
  ))
  const screen = useFormulaScreenJob({
    form,
    job,
    errors,
    customMetadata,
    results,
    resultMeta,
    expandedResultKey,
    applyResultPayload,
    refreshScreenHistory,
    showMessage,
    apiMessage,
  })
  return {
    screen, form, job, errors, results, resultMeta, expandedResultKey,
    applyResultPayload, refreshScreenHistory, showMessage, apiMessage,
  }
}

describe('useFormulaScreenJob market sync', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(cancelJob).mockResolvedValue(false)
    vi.mocked(createJob).mockResolvedValue({ job_id: 'job-1', status: 'queued' } as never)
    vi.mocked(getJob).mockResolvedValue({ job_id: 'job-1', status: 'completed', progress: 1 } as JobState)
    vi.mocked(getResults).mockResolvedValue({
      results: [{ market: 'SH', code: '600000' }] as ScreenResult[],
      meta: { total_candidates: 3, total_scanned: 3, total_signals: 1, errors: 0, skipped: 0 } as ResultsMeta,
    })
    vi.mocked(createSyncJob).mockResolvedValue({ job_id: 'sync-1', status: 'queued' } as never)
    vi.mocked(getSyncJob).mockResolvedValue({
      job_id: 'sync-1',
      status: 'completed',
      result: { written_bars: 5, updated_files: 3 },
    } as never)
  })

  it('short-circuits market sync when the backend skips the job', async () => {
    const { screen, showMessage } = setup({ universe: 'custom', instrumentTypes: ['stock'], boards: ['main'] })
    vi.mocked(createSyncJob).mockResolvedValueOnce({ skipped: true, session: '2027-01-02' } as never)

    await screen.syncMarketData()

    expect(createSyncJob).toHaveBeenCalledWith({ universe: 'all', instrument_types: ['stock'], boards: ['main'] })
    expect(showMessage).toHaveBeenCalledWith('本地已覆盖 2027-01-02 收盘。')
    expect(screen.syncJob.value).toBeNull()
    expect(screen.syncLoading.value).toBe(false)

    vi.mocked(createSyncJob).mockResolvedValueOnce({ status: 'skipped' } as never)
    await screen.syncMarketData()
    expect(showMessage).toHaveBeenLastCalledWith('行情已是最新。')
  })

  it('rejects a sync response without a job id', async () => {
    const { screen, showMessage, apiMessage } = setup()
    vi.mocked(createSyncJob).mockResolvedValueOnce({ status: 'queued' } as never)

    await screen.syncMarketData()

    expect(apiMessage).toHaveBeenCalledWith(expect.any(Error), expect.stringContaining('行情同步失败'))
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('同步接口未返回任务编号'), true)
    expect(screen.syncLoading.value).toBe(false)
  })

  it('polls a sync job to completion and formats result or fallback messages', async () => {
    const { screen, showMessage } = setup()

    await screen.syncMarketData()
    expect(getSyncJob).toHaveBeenCalledWith('sync-1')
    expect(showMessage).toHaveBeenCalledWith('行情同步完成：写入 5 根，更新 3 个标的。')

    vi.mocked(getSyncJob).mockResolvedValueOnce({ job_id: 'sync-1', status: 'completed' } as never)
    await screen.syncMarketData()
    expect(showMessage).toHaveBeenLastCalledWith('行情同步完成。')

    vi.mocked(getSyncJob).mockResolvedValueOnce({ job_id: 'sync-1', status: 'cancelled' } as never)
    await screen.syncMarketData()
    expect(showMessage).toHaveBeenLastCalledWith('行情同步已取消。')
  })

  it('reports failed sync jobs through the error formatter', async () => {
    const { screen, showMessage, apiMessage } = setup()
    vi.mocked(getSyncJob).mockResolvedValueOnce({ job_id: 'sync-1', status: 'failed' } as never)

    await screen.syncMarketData()

    expect(apiMessage).toHaveBeenCalledWith(expect.any(Error), expect.stringContaining('行情同步失败'))
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('行情同步执行失败'), true)
    expect(screen.syncLoading.value).toBe(false)
  })
})

describe('useFormulaScreenJob scan submission and cancellation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(cancelJob).mockResolvedValue(false)
    vi.mocked(createJob).mockResolvedValue({ job_id: 'job-1', status: 'queued' } as never)
    vi.mocked(getJob).mockResolvedValue({ job_id: 'job-1', status: 'completed', progress: 1 } as JobState)
    vi.mocked(getResults).mockResolvedValue({
      results: [{ market: 'SH', code: '600000' }] as ScreenResult[],
      meta: { total_candidates: 3, total_scanned: 3, total_signals: 1, errors: 0, skipped: 0 } as ResultsMeta,
    })
  })

  it('submits a scan, waits for completion and applies the result payload', async () => {
    const { screen, job, applyResultPayload, refreshScreenHistory, showMessage, results } = setup()

    await expect(screen.submit()).resolves.toBe(true)

    expect(createJob).toHaveBeenCalled()
    expect(applyResultPayload).toHaveBeenCalled()
    expect(refreshScreenHistory).toHaveBeenCalled()
    expect(results.value).toHaveLength(1)
    expect(job.value?.job_id).toBe('job-1')
    expect(showMessage).toHaveBeenCalledWith('扫描完成：命中 1 个条件，得到 1 只股票。')
    expect(screen.loading.value).toBe(false)
  })

  it('stops a cancelled scan without loading results', async () => {
    const { screen, showMessage } = setup()
    vi.mocked(getJob).mockResolvedValueOnce({ job_id: 'job-1', status: 'cancelled', progress: 0.5 } as JobState)

    await expect(screen.submit()).resolves.toBe(true)
    expect(getResults).not.toHaveBeenCalled()
    expect(showMessage).toHaveBeenCalledWith('扫描已取消。')
  })

  it('blocks submission when validation fails or another task is running', async () => {
    const { screen, errors } = setup({ selectedSignals: [] })
    await expect(screen.submit()).resolves.toBe(false)
    expect(errors.value.selectedSignals).toBeTruthy()
    expect(createJob).not.toHaveBeenCalled()

    const busy = setup()
    busy.screen.loading.value = true
    await expect(busy.screen.submit()).resolves.toBe(false)

    busy.screen.loading.value = false
    busy.screen.syncLoading.value = true
    await expect(busy.screen.submit()).resolves.toBe(false)
    expect(createJob).not.toHaveBeenCalled()
  })

  it('distinguishes submit failures from polling failures', async () => {
    const { screen, showMessage, apiMessage } = setup()
    vi.mocked(createJob).mockRejectedValueOnce(new Error('提交超时'))
    await expect(screen.submit()).resolves.toBe(false)
    expect(apiMessage).toHaveBeenCalledWith(expect.any(Error), expect.stringContaining('扫描任务提交失败'))
    expect(showMessage).toHaveBeenCalledWith(expect.stringContaining('提交超时'), true)

    vi.mocked(getJob).mockResolvedValueOnce({ job_id: 'job-1', status: 'failed', error: '行情为空' } as JobState)
    await expect(screen.submit()).resolves.toBe(false)
    expect(apiMessage).toHaveBeenLastCalledWith(expect.any(Error), expect.stringContaining('扫描任务执行失败'))
    expect(showMessage).toHaveBeenLastCalledWith(expect.stringContaining('行情为空'), true)
  })

  it('cancels the active scan once and records cancel failures', async () => {
    const { screen, job, showMessage } = setup()
    await screen.cancelScreen()
    expect(cancelJob).not.toHaveBeenCalled()

    job.value = { job_id: 'job-1', status: 'running' } as JobState
    vi.mocked(cancelJob).mockResolvedValueOnce(true)
    await screen.cancelScreen()
    expect(cancelJob).toHaveBeenCalledWith('job-1')
    expect(job.value?.cancel_requested).toBe(true)

    await screen.cancelScreen()
    expect(cancelJob).toHaveBeenCalledTimes(1)

    job.value = { job_id: 'job-2', status: 'running' } as JobState
    vi.mocked(cancelJob).mockRejectedValueOnce(new Error('取消失败'))
    await screen.cancelScreen()
    expect(showMessage).toHaveBeenCalledWith('取消扫描失败: 取消失败', true)
  })
})
