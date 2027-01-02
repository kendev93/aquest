import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'

import {
  cancelStrategyPoolJob,
  createStrategyPoolJob,
  fetchStrategyPoolSignalGap,
  getStrategyPoolJob,
} from '../api/strategyPool'
import type { StrategyPoolJobState, StrategyPoolMode, StrategyPoolObjective } from '../types'
import { runSignalBackfill } from '../utils/signalBackfill'
import { useStrategyPoolTasks } from './useStrategyPoolTasks'

vi.mock('../api/strategyPool', () => ({
  cancelStrategyPoolJob: vi.fn(),
  createStrategyPoolJob: vi.fn(),
  fetchStrategyPoolSignalGap: vi.fn(),
  getStrategyPoolJob: vi.fn(),
}))

vi.mock('../utils/signalBackfill', () => ({ runSignalBackfill: vi.fn() }))

function state(over: Partial<StrategyPoolJobState> = {}): StrategyPoolJobState {
  return {
    job_id: 'job-1',
    status: 'completed',
    progress: 1,
    result: null,
    ...over,
  } as StrategyPoolJobState
}

function setup() {
  const objective = ref<StrategyPoolObjective | null>('annual_return')
  const isBusy = ref(false)
  const refreshBothObjectives = ref(false)
  const activeJobId = ref('')
  const activeIntent = ref<StrategyPoolMode | ''>('')
  const activeJob = ref<StrategyPoolJobState | null>(null)
  const submittingTask = ref(false)
  const queuedSingleSymbol = ref('SH:600000')
  const errorMessage = ref('')
  const pollWarning = ref('')
  const successMessage = ref('')
  const apiMessage = vi.fn((error: unknown) => (error instanceof Error ? error.message : '请求失败'))
  const deps = {
    objective,
    isBusy,
    refreshBothObjectives,
    activeJobId,
    activeIntent,
    activeJob,
    submittingTask,
    queuedSingleSymbol,
    errorMessage,
    pollWarning,
    successMessage,
    onRebuild: vi.fn(),
    refreshPoolEntries: vi.fn().mockResolvedValue(true),
    loadHistory: vi.fn().mockResolvedValue(undefined),
    finishJob: vi.fn().mockResolvedValue(undefined),
    apiMessage,
  }
  const tasks = useStrategyPoolTasks(deps)
  return { tasks, deps, apiMessage }
}

describe('useStrategyPoolTasks', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(createStrategyPoolJob).mockResolvedValue({ job_id: 'job-1', status: 'queued' })
    vi.mocked(getStrategyPoolJob).mockResolvedValue(state())
    vi.mocked(fetchStrategyPoolSignalGap).mockResolvedValue({ days: [], latest: '2027-01-02' })
    vi.mocked(runSignalBackfill).mockResolvedValue('completed')
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('starts a targeted signal scan and polls it to completion', async () => {
    const { tasks, deps } = setup()

    await tasks.startSignalScan({ market: 'SH', code: '600000' })

    expect(createStrategyPoolJob).toHaveBeenCalledWith({
      mode: 'signals',
      objective: 'annual_return',
      market: 'SH',
      code: '600000',
    })
    expect(tasks.activeSignalTarget.value).toEqual({ market: 'SH', code: '600000' })
    expect(deps.finishJob).toHaveBeenCalledWith('signals', state(), null)
    expect(deps.activeJobId.value).toBe('')
  })

  it('skips starting when there is no objective or another task is busy', async () => {
    const { tasks, deps } = setup()
    deps.isBusy.value = true
    await tasks.startSignalScan({ market: 'SH', code: '600000' })
    expect(createStrategyPoolJob).not.toHaveBeenCalled()

    deps.isBusy.value = false
    deps.objective.value = null
    await tasks.startSignalScan({ market: 'SH', code: '600000' })
    expect(createStrategyPoolJob).not.toHaveBeenCalled()
  })

  it('marks automatic scans and refreshes history when the backend skips a job', async () => {
    const { tasks, deps } = setup()
    vi.mocked(createStrategyPoolJob).mockResolvedValueOnce({ job_id: '', status: 'completed', skipped: true })

    await tasks.startSignalScan(undefined, true)

    expect(createStrategyPoolJob).toHaveBeenCalledWith({
      mode: 'signals',
      objective: 'annual_return',
      automatic: true,
    })
    expect(tasks.activeSignalTarget.value).toBeNull()
    expect(deps.loadHistory).toHaveBeenCalled()
    expect(deps.activeJob.value).toBeNull()
  })

  it('runs a rebuild task and calls the rebuild callback', async () => {
    const { tasks, deps } = setup()
    await tasks.startTask({ mode: 'full', objective: 'annual_return', rebuild: true }, 'full')

    expect(deps.onRebuild).toHaveBeenCalled()
    expect(deps.activeJob.value?.job_id).toBe('job-1')
    expect(deps.finishJob).toHaveBeenCalled()
  })

  it('reports submit failures without leaving the submitting flag set', async () => {
    const { tasks, deps } = setup()
    vi.mocked(createStrategyPoolJob).mockRejectedValueOnce(new Error('队列已满'))

    await tasks.startTask({ mode: 'signals', objective: 'annual_return' }, 'signals')

    expect(deps.errorMessage.value).toBe('队列已满')
    expect(deps.submittingTask.value).toBe(false)
  })

  it('falls back to a single latest-day scan when the gap lookup fails', async () => {
    const { tasks } = setup()
    vi.mocked(fetchStrategyPoolSignalGap).mockRejectedValueOnce(new Error('网络断开'))

    await tasks.startSignalScan()

    expect(fetchStrategyPoolSignalGap).toHaveBeenCalledWith('annual_return')
    expect(createStrategyPoolJob).toHaveBeenCalledWith({
      mode: 'signals',
      objective: 'annual_return',
      dual_objectives: false,
    })
  })

  it('only refreshes the latest day when the backfill confirmation is cancelled', async () => {
    const { tasks } = setup()
    vi.mocked(fetchStrategyPoolSignalGap).mockResolvedValueOnce({
      days: ['2027-01-02', '2027-01-03'],
      latest: '2027-01-05',
    })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)

    await tasks.startSignalScan()

    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('2027-01-02 至 2027-01-03'))
    expect(runSignalBackfill).not.toHaveBeenCalled()
    expect(createStrategyPoolJob).toHaveBeenCalledTimes(1)
    confirm.mockRestore()
  })

  it('backfills gap days before scanning the latest day and reports progress', async () => {
    const { tasks, deps } = setup()
    deps.refreshBothObjectives.value = true
    vi.mocked(fetchStrategyPoolSignalGap).mockResolvedValueOnce({
      days: ['2027-01-02'],
      latest: '2027-01-05',
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(runSignalBackfill).mockImplementationOnce(async (_days, options) => {
      const day = _days[0]
      await options.submit(day)
      await options.poll('job-1')
      options.onProgress?.(1, _days.length)
      return 'completed'
    })

    await tasks.startSignalScan()

    expect(fetchStrategyPoolSignalGap).toHaveBeenCalledWith(undefined)
    expect(runSignalBackfill).toHaveBeenCalledWith(['2027-01-02'], expect.any(Object))
    expect(createStrategyPoolJob).toHaveBeenNthCalledWith(1, {
      mode: 'signals',
      objective: 'annual_return',
      as_of_date: '2027-01-02',
      dual_objectives: true,
    })
    expect(createStrategyPoolJob).toHaveBeenNthCalledWith(2, {
      mode: 'signals',
      objective: 'annual_return',
      dual_objectives: true,
    })
    expect(deps.pollWarning.value).toBe('')
  })

  it('records cancelled, failed and thrown backfill outcomes', async () => {
    const { tasks, deps } = setup()
    vi.mocked(fetchStrategyPoolSignalGap).mockResolvedValue({ days: ['2027-01-02'], latest: '2027-01-05' })
    vi.spyOn(window, 'confirm').mockReturnValue(true)

    vi.mocked(runSignalBackfill).mockResolvedValueOnce('cancelled')
    await tasks.startSignalScan()
    expect(deps.errorMessage.value).toContain('历史信号补齐已取消')
    expect(createStrategyPoolJob).not.toHaveBeenCalled()

    vi.mocked(runSignalBackfill).mockResolvedValueOnce('failed')
    await tasks.startSignalScan()
    expect(deps.errorMessage.value).toContain('历史信号补齐失败')

    vi.mocked(runSignalBackfill).mockRejectedValueOnce(new Error('补齐异常'))
    await tasks.startSignalScan()
    expect(deps.errorMessage.value).toBe('补齐异常')
    expect(deps.submittingTask.value).toBe(false)
  })

  it('treats a skipped backfill submission as a backfill error', async () => {
    const { tasks } = setup()
    vi.mocked(fetchStrategyPoolSignalGap).mockResolvedValueOnce({ days: ['2027-01-02'], latest: null })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    vi.mocked(createStrategyPoolJob).mockResolvedValueOnce({ job_id: '', status: 'completed', skipped: true })
    vi.mocked(runSignalBackfill).mockImplementationOnce(async (_days, options) => {
      await options.submit('2027-01-02')
      return 'completed'
    })

    await tasks.startSignalScan()

    expect(createStrategyPoolJob).toHaveBeenCalledTimes(1)
  })

  it('polls a running full job, refreshes entries when symbols finish and handles retries', async () => {
    vi.useFakeTimers()
    const { tasks, deps } = setup()
    vi.mocked(getStrategyPoolJob)
      .mockRejectedValueOnce(new Error('读取失败'))
      .mockResolvedValueOnce(state({ status: 'running', total_scanned: 5, metadata: { finished_symbols: 2 } as never }))
      .mockResolvedValueOnce(state({ status: 'failed' }))
    deps.activeJobId.value = 'job-1'
    const poll = tasks.pollJob('job-1', 'full')

    await vi.advanceTimersByTimeAsync(0)
    expect(deps.pollWarning.value).toContain('状态读取暂时失败')
    await vi.advanceTimersByTimeAsync(1_500)
    await vi.advanceTimersByTimeAsync(1_500)
    await poll

    expect(deps.refreshPoolEntries).toHaveBeenCalled()
    expect(deps.finishJob).toHaveBeenCalledWith('full', expect.objectContaining({ status: 'failed' }), null)
  })

  it('stops polling when the job id changes and retries failed entry refreshes', async () => {
    vi.useFakeTimers()
    const { tasks, deps } = setup()
    vi.mocked(getStrategyPoolJob).mockResolvedValueOnce(
      state({ status: 'running', metadata: { finished_symbols: 1 } as never }),
    )
    deps.refreshPoolEntries.mockResolvedValueOnce(false)
    deps.activeJobId.value = 'job-1'
    const poll = tasks.pollJob('job-1', 'full')

    await vi.advanceTimersByTimeAsync(0)
    expect(deps.refreshPoolEntries).toHaveBeenCalledTimes(1)
    deps.activeJobId.value = 'other-job'
    await vi.advanceTimersByTimeAsync(1_500)
    await poll
    expect(deps.finishJob).not.toHaveBeenCalled()
  })

  it('cancels the active job only once and reports cancellation errors', async () => {
    const { tasks, deps } = setup()
    await tasks.cancelCurrentJob()
    expect(cancelStrategyPoolJob).not.toHaveBeenCalled()

    deps.activeJobId.value = 'job-1'
    deps.activeJob.value = state({ status: 'cancelling' })
    await tasks.cancelCurrentJob()
    expect(cancelStrategyPoolJob).not.toHaveBeenCalled()

    deps.activeJob.value = state({ status: 'running' })
    vi.mocked(cancelStrategyPoolJob).mockResolvedValueOnce({ cancelled: true })
    await tasks.cancelCurrentJob()
    expect(deps.activeJob.value?.status).toBe('cancelling')

    vi.mocked(cancelStrategyPoolJob).mockRejectedValueOnce(new Error('取消失败'))
    deps.activeJob.value = state({ status: 'running' })
    await tasks.cancelCurrentJob()
    expect(deps.errorMessage.value).toBe('取消失败')
  })

  it('invalidates in-flight polls when polling is stopped', async () => {
    vi.useFakeTimers()
    const { tasks, deps } = setup()
    vi.mocked(getStrategyPoolJob).mockResolvedValue(state({ status: 'running' }))
    deps.activeJobId.value = 'job-1'
    const poll = tasks.pollJob('job-1', 'single')
    await vi.advanceTimersByTimeAsync(0)
    tasks.stopPolling()
    await vi.advanceTimersByTimeAsync(1_500)
    await poll
    expect(deps.finishJob).not.toHaveBeenCalled()
  })
})
