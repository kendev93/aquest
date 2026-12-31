import { computed, onActivated, onDeactivated, onUnmounted, ref, type Ref } from 'vue'

import { ApiError } from '../api/client'
import { cancelJob, createJob, createSyncJob, getJob, getResults, getSyncJob } from '../api/formulaScreen'
import type {
  CustomFormulaMetadata,
  JobState,
  MarketSyncJobState,
  ResultsMeta,
  ScreenFormState,
  ScreenResult,
} from '../types'
import { buildScanPayload, validateScreenForm } from '../utils/formulaScreen'
import { adoptActiveJob, useActiveJobResume } from './useActiveJobResume'
import { INTERACTIVE_JOB_TIMEOUT_MS, PollTimeoutError, pollUntil } from './usePolling'

interface FormulaScreenJobOptions {
  form: ScreenFormState
  job: Ref<JobState | null>
  errors: Ref<Record<string, string>>
  customMetadata: Ref<CustomFormulaMetadata | null>
  results: Ref<ScreenResult[]>
  resultMeta: Ref<ResultsMeta | null>
  expandedResultKey: Ref<string | null>
  applyResultPayload: (results: ScreenResult[], meta: ResultsMeta) => void
  refreshScreenHistory: () => Promise<void>
  showMessage: (text: string, isError?: boolean) => void
  apiMessage: (error: unknown, context: string) => string
}

export function useFormulaScreenJob(options: FormulaScreenJobOptions) {
  const {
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
  } = options
  const loading = ref(false)
  const syncLoading = ref(false)
  const syncJob = ref<MarketSyncJobState | null>(null)
  const progressPercent = computed(() => Math.round((job.value?.progress ?? 0) * 100))
  const syncProgressPercent = computed(() => Math.round((syncJob.value?.progress ?? 0) * 100))
  const syncRemaining = computed(() => Math.max(
    (syncJob.value?.total_candidates ?? 0) - (syncJob.value?.total_scanned ?? 0),
    0,
  ))
  const pageActive = ref(true)
  const pollingLifetime = new AbortController()
  let scanTimedOut = false
  onActivated(() => {
    pageActive.value = true
    if (scanTimedOut && !loading.value) void resumeActiveScreenJob()
  })
  onDeactivated(() => { pageActive.value = false })
  onUnmounted(() => { pollingLifetime.abort() })

  async function pollUntilFinished(jobId: string): Promise<void> {
    scanTimedOut = false
    try {
      const terminal = await pollUntil(
        async () => {
          const current = await getJob(jobId)
          job.value = current
          return current
        },
        {
          intervalMs: 500,
          timeoutMs: INTERACTIVE_JOB_TIMEOUT_MS,
          signal: pollingLifetime.signal,
          shouldContinue: () => pageActive.value,
          until: (current) => {
            if (current.status === 'failed') {
              throw new ApiError(current.error ?? '扫描任务执行失败。', 500)
            }
            return current.status === 'completed' || current.status === 'cancelled'
          },
        },
      )
      if (terminal.status === 'cancelled') {
        showMessage('扫描已取消。')
        return
      }
    } catch (error) {
      if (pollingLifetime.signal.aborted) return
      if (error instanceof PollTimeoutError) {
        scanTimedOut = true
        showMessage('扫描已等待超过 15 分钟，页面停止等待；任务仍在后台运行，可重新进入页面跟踪，或在任务完成后查看历史。')
        return
      }
      throw error
    }
    const payload = await getResults(jobId)
    if (pollingLifetime.signal.aborted) return
    applyResultPayload(payload.results, payload.meta)
    await refreshScreenHistory()
    showMessage(`扫描完成：命中 ${payload.meta.total_signals} 个条件，得到 ${payload.results.length} 只股票。`)
  }

  const { resumeActiveJob: resumeActiveScreenJob } = useActiveJobResume({
    candidates: [{
      descriptions: ['公式选股'],
      adopt: (active) => { job.value = adoptActiveJob<JobState>(active) },
      poll: (active) => pollUntilFinished(active.job_id),
      setLoading: (value) => { loading.value = value },
    }],
    reportError: (error) =>
      showMessage(apiMessage(error, '扫描任务恢复失败，请检查后端服务和本地行情'), true),
  })

  async function syncMarketData(): Promise<void> {
    syncLoading.value = true
    showMessage('')
    try {
      const universe = form.universe === 'custom' ? 'all' : form.universe
      const created = await createSyncJob({
        universe,
        ...(form.instrumentTypes.length > 0 ? { instrument_types: [...form.instrumentTypes] } : {}),
        ...(form.boards.length > 0 ? { boards: [...form.boards] } : {}),
      })
      if (created.skipped || created.status === 'skipped') {
        syncJob.value = null
        showMessage(created.session ? `本地已覆盖 ${created.session} 收盘。` : '行情已是最新。')
        return
      }
      if (!created.job_id) throw new Error('同步接口未返回任务编号。')
      const jobId = created.job_id
      syncJob.value = {
        job_id: jobId,
        status: 'queued',
        progress: 0,
        total_candidates: 0,
        total_scanned: 0,
        errors: 0,
        error: null,
        result: null,
      }
      const state = await pollUntil(
        async () => {
          const current = await getSyncJob(jobId)
          syncJob.value = current
          return current
        },
        {
          intervalMs: 1000,
          signal: pollingLifetime.signal,
          shouldContinue: () => pageActive.value,
          until: (current) => {
            if (current.status === 'failed') {
              throw new ApiError(current.error ?? '行情同步执行失败。', 500)
            }
            return current.status === 'completed' || current.status === 'cancelled'
          },
        },
      )
      if (state.status === 'cancelled') {
        showMessage('行情同步已取消。')
        return
      }
      const result = state.result
      showMessage(
        result
          ? `行情同步完成：写入 ${result.written_bars} 根，更新 ${result.updated_files} 个标的。`
          : '行情同步完成。',
      )
    } catch (error) {
      if (pollingLifetime.signal.aborted) return
      showMessage(apiMessage(error, '行情同步失败，请检查网络和 PostgreSQL 数据状态后重试'), true)
    } finally {
      syncLoading.value = false
    }
  }

  async function cancelScreen(): Promise<void> {
    const current = job.value
    if (!current || current.cancel_requested) return
    try {
      if (await cancelJob(current.job_id) && job.value?.job_id === current.job_id) {
        job.value = { ...job.value, cancel_requested: true }
      }
    } catch (error) {
      showMessage(apiMessage(error, '取消扫描失败'), true)
    }
  }

  async function submit(): Promise<boolean> {
    if (loading.value || syncLoading.value) return false
    errors.value = validateScreenForm(form, customMetadata.value)
    showMessage('')
    if (Object.values(errors.value).some(Boolean)) return false

    loading.value = true
    results.value = []
    resultMeta.value = null
    expandedResultKey.value = null
    let jobCreated = false
    try {
      const created = await createJob(buildScanPayload(form))
      jobCreated = true
      job.value = {
        job_id: created.job_id,
        status: 'queued',
        progress: 0,
        total_candidates: 0,
        total_scanned: 0,
        total_signals: 0,
        errors: 0,
        skipped: 0,
        error: null,
      }
      await pollUntilFinished(created.job_id)
    } catch (error) {
      showMessage(
        apiMessage(
          error,
          jobCreated
            ? '扫描任务执行失败，请检查后端服务、数据目录和配置后重试'
            : '扫描任务提交失败，请检查后端服务、数据目录和配置后重试',
        ),
        true,
      )
      return false
    } finally {
      loading.value = false
    }
    return true
  }

  return {
    loading,
    syncLoading,
    syncJob,
    progressPercent,
    syncProgressPercent,
    syncRemaining,
    resumeActiveScreenJob,
    syncMarketData,
    cancelScreen,
    submit,
  }
}
