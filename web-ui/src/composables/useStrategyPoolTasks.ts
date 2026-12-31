import { ref, type Ref } from 'vue'

import { cancelStrategyPoolJob, createStrategyPoolJob, fetchStrategyPoolSignalGap, getStrategyPoolJob } from '../api/strategyPool'
import type { StrategyPoolJobResult, StrategyPoolJobState, StrategyPoolMode, StrategyPoolObjective } from '../types'
import { isTerminalJobStatus } from '../utils/jobStatus'
import { runSignalBackfill } from '../utils/signalBackfill'

interface StrategyPoolTaskOptions {
  objective: Ref<StrategyPoolObjective | null>
  isBusy: Readonly<Ref<boolean>>
  refreshBothObjectives: Ref<boolean>
  activeJobId: Ref<string>
  activeIntent: Ref<StrategyPoolMode | ''>
  activeJob: Ref<StrategyPoolJobState | null>
  submittingTask: Ref<boolean>
  queuedSingleSymbol: Ref<string>
  errorMessage: Ref<string>
  pollWarning: Ref<string>
  successMessage: Ref<string>
  onRebuild: () => void
  refreshPoolEntries: (canApply: () => boolean) => Promise<boolean>
  loadHistory: () => Promise<void>
  finishJob: (intent: StrategyPoolMode, state: StrategyPoolJobState, result: StrategyPoolJobResult | null) => Promise<void>
  apiMessage: (error: unknown) => string
}

export function useStrategyPoolTasks(options: StrategyPoolTaskOptions) {
  const {
    objective, isBusy, refreshBothObjectives, activeJobId, activeIntent, activeJob,
    submittingTask, queuedSingleSymbol, errorMessage, pollWarning, successMessage,
    onRebuild, refreshPoolEntries, loadHistory, finishJob, apiMessage,
  } = options

  let pollTimer: number | null = null
  let activePollToken = 0
  let backfillPollToken = 0
  const activeSignalTarget = ref<{ market: 'SH' | 'SZ'; code: string } | null>(null)
  const ENTRIES_REFRESH_MIN_MS = 20_000
  let lastEntriesRefreshAt = 0
  let refreshingEntriesLive = false

  async function startSignalScan(target?: { market: 'SH' | 'SZ'; code: string }, automatic = false): Promise<void> {
    if (!objective.value || isBusy.value) return
    if (target || automatic) {
      await startTask({ mode: 'signals', objective: objective.value, ...target, ...(automatic ? { automatic: true } : {}) }, 'signals')
      return
    }
    await startManualSignalScan()
  }

  /** 手动刷新：先查缺口，确认后逐日回放补齐，最后再扫最新交易日。 */
  async function startManualSignalScan(): Promise<void> {
    if (submittingTask.value || !objective.value) return
    let gapDays: string[] = []
    let latest: string | null = null
    try {
      const gap = await fetchStrategyPoolSignalGap(refreshBothObjectives.value ? undefined : objective.value ?? undefined)
      if (Array.isArray(gap.days)) gapDays = gap.days
      latest = gap.latest
    } catch {
      // 缺口读不到就按原来的单日刷新走，不挡主流程。
    }
    if (gapDays.length) {
      const first = gapDays[0]
      const last = gapDays[gapDays.length - 1]
      const missingDates = first === last ? first : `${first} 至 ${last}`
      const latestLabel = latest ? `最新交易日（${latest}）` : '最新交易日'
      const confirmed = window.confirm(
        `本次将刷新${latestLabel}的信号。\n`
        + `另有 ${gapDays.length} 个历史交易日的信号待补齐（${missingDates}）。\n\n`
        + '确定：先逐日补齐历史信号（耗时较长），再刷新最新交易日。\n'
        + '取消：仅刷新最新交易日。',
      )
      if (!confirmed) {
        await startTask({
          mode: 'signals',
          objective: objective.value,
          dual_objectives: refreshBothObjectives.value,
        }, 'signals')
        return
      }
      if (!(await runBackfillChain(gapDays))) return
    }
    await startTask({
      mode: 'signals',
      objective: objective.value,
      dual_objectives: refreshBothObjectives.value,
    }, 'signals')
  }

  async function runBackfillChain(days: string[]): Promise<boolean> {
    if (!objective.value) return false
    submittingTask.value = true
    errorMessage.value = ''
    pollWarning.value = `正在补齐历史信号 0/${days.length}…`
    try {
      const outcome = await runSignalBackfill(days, {
        submit: async (day) => {
          const created = await createStrategyPoolJob({
            mode: 'signals',
            objective: objective.value!,
            as_of_date: day,
            dual_objectives: refreshBothObjectives.value,
          })
          if (created.skipped) throw new Error('历史信号补齐任务被跳过')
          activeJobId.value = created.job_id
          activeIntent.value = 'signals'
          activeJob.value = { job_id: created.job_id, status: created.status, progress: 0 }
          return created.job_id
        },
        poll: (jobId) => pollBackfillJob(jobId),
        onProgress: (done, total) => {
          pollWarning.value = `正在补齐历史信号 ${done}/${total}…`
        },
      })
      if (outcome !== 'completed') {
        errorMessage.value = outcome === 'cancelled'
          ? '历史信号补齐已取消；缺口没补上时模拟盘会继续停在那里。'
          : '历史信号补齐失败，请到任务记录里查看原因后重试。'
        return false
      }
      pollWarning.value = ''
      return true
    } catch (error) {
      errorMessage.value = apiMessage(error)
      return false
    } finally {
      submittingTask.value = false
      activeJobId.value = ''
      activeIntent.value = ''
      activeJob.value = null
    }
  }

  /** 补齐任务只等终态，不把历史信号投影到当天面板。 */
  async function pollBackfillJob(jobId: string): Promise<'completed' | 'failed' | 'cancelled'> {
    // 和 pollJob 同源的竞态守卫：页面卸载或任务被接管后，不能再把旧任务的
    // 进度写进 activeJob（否则新任务的进度条会被旧补齐任务覆盖）。
    const token = ++backfillPollToken
    const canApply = () => token === backfillPollToken && activeJobId.value === jobId
    while (true) {
      if (!canApply()) return 'cancelled'
      const state = await getStrategyPoolJob(jobId)
      if (!canApply()) return 'cancelled'
      activeJob.value = state
      if (isTerminalJobStatus(state.status)) {
        if (state.status === 'completed') return 'completed'
        if (state.status === 'cancelled') return 'cancelled'
        return 'failed'
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1_500))
    }
  }

  async function startTask(
    payload: Parameters<typeof createStrategyPoolJob>[0],
    intent: StrategyPoolMode,
  ): Promise<void> {
    // 提交到后端要写一次任务行：研究正在跑时库被它占着，这一步可能要等十几秒。
    // 这段时间 activeJob 还没回来、进度条也不会出现，不给反馈就像点了没反应。
    if (submittingTask.value) return
    submittingTask.value = true
    errorMessage.value = ''
    pollWarning.value = ''
    successMessage.value = ''
    try {
      activeSignalTarget.value = payload.mode === 'signals' && payload.market && payload.code
        ? { market: payload.market, code: payload.code }
        : null
      const created = await createStrategyPoolJob(payload)
      if (created.skipped) {
        activeSignalTarget.value = null
        await loadHistory()
        return
      }
      if (payload.rebuild) onRebuild()
      activeJobId.value = created.job_id
      activeIntent.value = intent
      activeJob.value = { job_id: created.job_id, status: created.status, progress: 0 }
      void pollJob(created.job_id, intent)
    } catch (error) {
      errorMessage.value = apiMessage(error)
    } finally {
      submittingTask.value = false
    }
  }

  async function pollJob(jobId: string, intent: StrategyPoolMode): Promise<void> {
    const token = ++activePollToken
    const canApply = () => token === activePollToken && activeJobId.value === jobId
    let refreshedFinishedCount = 0
    const poll = async (): Promise<void> => {
      if (!canApply()) return
      let refreshingEntries = false
      try {
        const state = await getStrategyPoolJob(jobId)
        if (!canApply()) return
        pollWarning.value = ''
        activeJob.value = state
        if (intent === 'full' && state.status === 'running') {
          const rawCount = state.metadata?.finished_symbols ?? state.total_scanned ?? 0
          const finishedCount = typeof rawCount === 'number' && Number.isFinite(rawCount)
            ? Math.max(0, Math.floor(rawCount))
            : 0
          // 一次重取是整张表（2026-10-19 实测 4439 行 / 7 MB），4 路并行几乎每几秒就有
          // 一只完成，逐次刷新会让浏览器一直在解析与重排。跑动中最少隔
          // ENTRIES_REFRESH_MIN_MS 再刷；没刷时保留旧的完成数，下一轮照样会补上。
          // 任务到终态、失败或被取消那些分支不受这条限制，仍然立刻刷一次。
          if (
            finishedCount !== refreshedFinishedCount
            && !refreshingEntriesLive
            && Date.now() - lastEntriesRefreshAt >= ENTRIES_REFRESH_MIN_MS
          ) {
            refreshingEntries = true
            // 一次重取要 1.4–3.3 秒，比 1.5 秒的轮询间隔还长，所以「正在刷」和「上次刷成
            // 功是几时」要分开记：前者挡住重叠发请求，后者只在成功时消耗这个窗口——失败
            // 不该赔进去，下一轮就得立刻重试。
            refreshingEntriesLive = true
            let refreshed: boolean
            try {
              refreshed = await refreshPoolEntries(canApply)
            } finally {
              refreshingEntriesLive = false
            }
            if (refreshed) {
              refreshedFinishedCount = finishedCount
              lastEntriesRefreshAt = Date.now()
            }
            if (!canApply()) return
          }
        }
        if (intent === 'full' && ['failed', 'cancelled'].includes(state.status)) {
          refreshingEntries = true
          await refreshPoolEntries(canApply)
          if (!canApply()) return
        }
        if (intent === 'single' && state.status === 'running') queuedSingleSymbol.value = ''
        if (isTerminalJobStatus(state.status)) {
          const result = state.result?.results_by_objective?.[objective.value ?? 'annual_return'] ?? state.result ?? null
          if (intent === 'single') queuedSingleSymbol.value = ''
          activeJobId.value = ''
          activeIntent.value = ''
          if (pollTimer !== null) window.clearTimeout(pollTimer)
          pollTimer = null
          await finishJob(intent, state, result)
          return
        }
      } catch (error) {
        if (!canApply()) return
        pollWarning.value = refreshingEntries
          ? `标的状态刷新暂时失败：${apiMessage(error)} 下一轮轮询会自动重试。`
          : `任务仍在后台运行，状态读取暂时失败：${apiMessage(error)} 正在自动重试。`
      }
      if (canApply()) pollTimer = window.setTimeout(() => void poll(), 1_500)
    }
    await poll()
  }

  async function cancelCurrentJob(): Promise<void> {
    const id = activeJobId.value
    if (!id || activeJob.value?.status === 'cancelling') return
    try {
      const response = await cancelStrategyPoolJob(id)
      if (response.cancelled && activeJobId.value === id && activeJob.value) activeJob.value.status = 'cancelling'
    } catch (error) {
      errorMessage.value = apiMessage(error)
    }
  }

  function stopPolling() {
    activePollToken += 1
    backfillPollToken += 1
    if (pollTimer !== null) window.clearTimeout(pollTimer)
    pollTimer = null
  }

  return { activeSignalTarget, startSignalScan, startTask, pollJob, cancelCurrentJob, stopPolling }
}
