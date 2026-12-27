import { computed, ref, type Ref } from 'vue'

import {
  fetchPoolSignalDays,
  getStrategyPoolJob,
} from '../api/strategyPool'
import type {
  StrategyPoolJobResult,
  StrategyPoolJobSummary,
  StrategyPoolObjective,
  StrategyPoolSignalDay,
} from '../types'
import { mergeSignalResult } from '../utils/strategyPoolMerge'

interface StrategyPoolSignalHistoryOptions {
  objective: Ref<StrategyPoolObjective | null>
  history: Ref<StrategyPoolJobSummary[]>
  errorMessage: Ref<string>
  describeError: (error: unknown) => string
}

/** 策略池信号结果还原、交易日列表与历史日期切换。 */
export function useStrategyPoolSignalHistory(options: StrategyPoolSignalHistoryOptions) {
  const { objective, history, errorMessage, describeError } = options

  // 显示哪一天的信号由 signalDate 决定：默认是最新行情那天（live 路径，全市场扫描结果
  // 再合并之后逐股重跑的增量）；选到更早的交易日就读那一天的扫描结果，两者形状一样。
  const liveSignalResult = ref<StrategyPoolJobResult | null>(null)
  const pinnedSignalResult = ref<StrategyPoolJobResult | null>(null)
  const signalDays = ref<StrategyPoolSignalDay[]>([])
  const signalDaysUnavailable = ref(false)
  const signalDate = ref('')
  const latestSignalDay = computed(() => signalDays.value[0]?.as_of_date ?? '')
  const signalIsPinned = computed(() => !!signalDate.value
    && !!latestSignalDay.value
    && signalDate.value !== latestSignalDay.value)
  const signalResult = computed<StrategyPoolJobResult | null>(() => {
    if (!signalIsPinned.value) return liveSignalResult.value
    const raw = pinnedSignalResult.value
    if (!raw) return null
    return raw.results_by_objective?.[objective.value ?? 'annual_return'] ?? raw
  })

  function timestampMillis(value: number | string | null | undefined): number {
    if (typeof value === 'number') return value < 1_000_000_000_000 ? value * 1_000 : value
    if (typeof value === 'string') return Date.parse(value) || 0
    return 0
  }

  async function readCompletedSignalResult(
    job: StrategyPoolJobSummary,
  ): Promise<StrategyPoolJobResult | null> {
    try {
      const state = await getStrategyPoolJob(job.job_id)
      const result = state.result?.results_by_objective?.[objective.value ?? 'annual_return'] ?? state.result
      return state.status === 'completed'
        && result?.mode === 'signals'
        && result.objective === objective.value
        ? result
        : null
    } catch {
      // Older task results may have been pruned.
      return null
    }
  }

  async function restoreLatestSignalResult(jobs: StrategyPoolJobSummary[]): Promise<void> {
    const rebuild = jobs.find((job) => job.mode === 'full' && job.rebuild)
    const cutoff = rebuild ? timestampMillis(rebuild.created_at) : 0
    const signalJobs = jobs.filter((job) =>
      (!cutoff || timestampMillis(job.created_at) > cutoff)
      && job.mode === 'signals'
      && job.status === 'completed'
      && (!job.objective || job.objective === objective.value || job.dual_objectives),
    )
    const baselineIndex = signalJobs.findIndex((job) => !job.market || !job.code)
    if (baselineIndex < 0) {
      if (cutoff) {
        liveSignalResult.value = null
      }
      return
    }

    const baseline = await readCompletedSignalResult(signalJobs[baselineIndex]!)
    if (!baseline) return
    let restored = baseline
    const incrementalJobs = signalJobs
      .slice(0, baselineIndex)
      .filter((job) => job.market && job.code)
      .reverse()
    for (const job of incrementalJobs) {
      const update = await readCompletedSignalResult(job)
      if (!update) continue
      restored = mergeSignalResult(restored, update, {
        market: job.market as 'SH' | 'SZ',
        code: job.code ?? '',
      }, objective.value ?? 'annual_return')
    }
    liveSignalResult.value = restored
    if (!signalDate.value) signalDate.value = restored.as_of_date ?? latestSignalDay.value
  }

  // 可回看的交易日：后端每个交易日只留最后一次全市场扫描，最多 10 天。读不到就当没有
  // 历史可看，页面照常显示最新那天，不打断初始化。
  async function loadSignalDays(): Promise<void> {
    try {
      const days = (await fetchPoolSignalDays()) ?? []
      // 更新日期列表前判断是否跟随最新，避免把原来的最新日期误判为历史选择。
      const followsLatest = !signalDate.value || !signalIsPinned.value
      signalDays.value = days
      if (followsLatest) signalDate.value = latestSignalDay.value
      signalDaysUnavailable.value = false
    } catch {
      // 读不到和「还没有历史」要分开说：一个空下拉框看不出是哪一种。
      signalDays.value = []
      signalDaysUnavailable.value = true
      return
    }
  }

  async function selectSignalDay(value: string): Promise<void> {
    if (value === latestSignalDay.value) {
      signalDate.value = value
      pinnedSignalResult.value = null
      await restoreLatestSignalResult(history.value)
      return
    }
    const day = signalDays.value.find((item) => item.as_of_date === value)
    if (!day) return
    signalDate.value = value
    try {
      const state = await getStrategyPoolJob(day.job_id)
      pinnedSignalResult.value = state.result ?? null
      if (!state.result) {
        errorMessage.value = `${value} 那天已经没有可看的信号结果了。`
      }
    } catch (error) {
      pinnedSignalResult.value = null
      errorMessage.value = describeError(error)
    }
  }

  return {
    liveSignalResult,
    pinnedSignalResult,
    signalDays,
    signalDaysUnavailable,
    signalDate,
    latestSignalDay,
    signalIsPinned,
    signalResult,
    restoreLatestSignalResult,
    loadSignalDays,
    selectSignalDay,
  }
}
