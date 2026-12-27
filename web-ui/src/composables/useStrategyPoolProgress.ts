import { computed, type Ref } from 'vue'

import type {
  StrategyPoolChanges,
  StrategyPoolJobState,
  StrategyPoolJobStats,
  StrategyPoolJobSummary,
  StrategyPoolMode,
  StrategyPoolObjective,
} from '../types'
import { formatDuration } from '../utils/format'
import { isActiveJobStatus } from '../utils/jobStatus'

interface ActivePoolTickerProgress {
  symbol: string
  name: string
  progress: number
  workDetails?: Record<string, unknown>
  phaseLabel: string
  startedAt: number | null
}

interface StrategyPoolProgressOptions {
  activeJob: Ref<StrategyPoolJobState | null>
  activeJobId: Ref<string>
  activeIntent: Ref<StrategyPoolMode | ''>
  elapsedClock: Ref<number>
  history: Ref<StrategyPoolJobSummary[]>
  historyStats: Ref<StrategyPoolJobStats | null>
}

export function useStrategyPoolProgress(options: StrategyPoolProgressOptions) {
  const { activeJob, activeJobId, activeIntent, elapsedClock, history, historyStats } = options

  function timestampMillis(value: number | string | null | undefined): number {
    if (typeof value === 'number') return value < 1_000_000_000_000 ? value * 1_000 : value
    if (typeof value === 'string') return Date.parse(value) || 0
    return 0
  }

  function researchStartedAt(value: unknown): number | null {
    if (typeof value !== 'number' && typeof value !== 'string') return null
    const timestamp = timestampMillis(value)
    return Number.isFinite(timestamp) && timestamp > 0 ? timestamp : null
  }

  const progress = computed(() => {
    const metadata = activeJob.value?.metadata ?? {}
    const value = metadata.overall_progress
    if (typeof value === 'number') return Math.max(0, Math.min(1, value))
    return Math.max(0, Math.min(1, activeJob.value?.progress ?? 0))
  })
  const progressPercent = computed(() => Math.round(progress.value * 100))
  // 任务在 worker 领取之前一直是 queued：标题不能说「进行中」，否则"排队两分钟"和"真的在跑"
  // 看起来一模一样（2026-10-16 一次认领响应丢失，任务在队列里空转到 120 秒被判死，页面全程
  // 写着「全市场研究进行中 0%」加一排 0 计数）。
  const progressHeading = computed(() => {
    const queued = activeJob.value?.status === 'queued'
    if (activeIntent.value === 'signals') return queued ? '当天信号扫描排队中' : '正在扫描当天信号'
    if (activeIntent.value === 'portfolio') return queued ? '组合回测排队中' : '组合回测任务进行中'
    if (activeIntent.value === 'single') return queued ? '单股重跑排队中' : '正在重跑单只股票'
    return queued ? '全市场研究排队中' : '全市场研究进行中'
  })
  const phaseLabel = computed(() => {
    const metadata = activeJob.value?.metadata ?? {}
    const label = metadata.phase_label ?? metadata.current_symbol ?? activeJob.value?.phase
    return typeof label === 'string' ? label : '任务排队中'
  })
  const currentSymbol = computed(() => {
    const value = activeJob.value?.metadata?.current_symbol
    return typeof value === 'string' ? value : ''
  })
  const activeTickerProgress = computed<ActivePoolTickerProgress[]>(() => {
    if (!['full', 'single'].includes(activeIntent.value)) return []
    const metadata = activeJob.value?.metadata ?? {}
    const raw = metadata.active_symbols
    if (Array.isArray(raw)) {
      const active = raw.flatMap((item): ActivePoolTickerProgress[] => {
        if (!item || typeof item !== 'object') return []
        const progressItem = item as Record<string, unknown>
        if (typeof progressItem.symbol !== 'string') return []
        const progress = typeof progressItem.progress === 'number'
          ? Math.max(0, Math.min(1, progressItem.progress))
          : 0
        return [{
          symbol: progressItem.symbol,
          name: typeof progressItem.name === 'string' ? progressItem.name : '',
          progress,
          phaseLabel: typeof progressItem.phase_label === 'string' ? progressItem.phase_label : '研究中',
          startedAt: researchStartedAt(progressItem.started_at),
          workDetails: progressItem.work_details as Record<string, unknown> | undefined,
        }]
      })
      if (active.length) return active
    }
    const symbol = metadata.current_symbol ?? metadata.symbol
    const fraction = metadata.ticker_progress
    if (typeof symbol === 'string' && typeof fraction === 'number') {
      return [{
        symbol,
        name: typeof metadata.ticker_name === 'string' ? metadata.ticker_name : '',
        progress: Math.max(0, Math.min(1, fraction)),
        phaseLabel: typeof metadata.phase_label === 'string' ? metadata.phase_label : '研究中',
        startedAt: researchStartedAt(metadata.ticker_started_at),
        workDetails: metadata.work_details as Record<string, unknown> | undefined,
      }]
    }
    return []
  })
  const progressCountText = computed(() => {
    if (activeIntent.value !== 'full') return ''
    const metadata = activeJob.value?.metadata ?? {}
    const total = typeof metadata.total_symbols === 'number'
      ? metadata.total_symbols
      : activeJob.value?.total_candidates
    // 后端还没报过标的数时不给「需重算 0 只（已完成 0 · 进行中 0 …）」——那行字看着像
    // 一份算完的计划，实际是任务还在排队。
    if (typeof total !== 'number' || total <= 0) return ''
    const completed = typeof metadata.completed_symbols === 'number' ? metadata.completed_symbols : 0
    // 跳过数 = 预扫描纯复用 + 队列内补算完成，都是「复用旧结论没重新研究」的标的；
    // total_symbols 是预扫描后的真实研究队列，进度行以它为主（2026-10-13 用户决策）。
    const reused = typeof metadata.skipped_symbols === 'number' ? metadata.skipped_symbols : 0
    const failed = typeof metadata.failed_symbols === 'number' ? metadata.failed_symbols : 0
    // 历史样本不足（绝大多数是上市历史不够长）每轮都会排进队列，也每轮都在几毫秒内以"跳过"
    // 结束。不摊开的话，进度条 100% 而「已完成」只有几十，看着就像任务没干活（2026-10-19
    // 用户报告）。摊开之后这一行的几项加起来就是队列长度，读者能自己对上。
    // 注意：历史样本不足的标的本来就在 skipped 里（它们也是"没重新研究"结束的），所以
    // 「已完成」照旧是 completed − skipped，这里只是把 skipped 拆成两半报出来，不能再减一次。
    const insufficient = typeof metadata.insufficient_symbols === 'number'
      ? Math.min(reused, metadata.insufficient_symbols)
      : 0
    const successful = Math.max(0, completed - reused)
    const active = typeof metadata.current_parallelism === 'number'
      ? metadata.current_parallelism
      : activeTickerProgress.value.length
    const parts = [`已完成 ${successful}`]
    if (insufficient > 0) parts.push(`历史样本不足 ${insufficient}`)
    parts.push(`进行中 ${active}`, `复用 ${reused - insufficient}`, `失败 ${failed}`)
    const line = `需重算 ${total} 只（${parts.join(' · ')}）`
    // 排期出去的标的在预扫描就不进队列了，括号里的几项加起来仍然是队列长度；单独说一句
    // 它们哪天回来，免得「需重算 0 只」看着像整池都研究完了。
    const scheduled = typeof metadata.deferred_insufficient_symbols === 'number'
      ? metadata.deferred_insufficient_symbols
      : 0
    return scheduled > 0 ? `${line} · 另排期 ${scheduled} 只` : line
  })
  const progressCountTitle = computed(() => {
    const metadata = activeJob.value?.metadata ?? {}
    const insufficient = typeof metadata.insufficient_symbols === 'number' ? metadata.insufficient_symbols : 0
    const scheduled = typeof metadata.deferred_insufficient_symbols === 'number'
      ? metadata.deferred_insufficient_symbols
      : 0
    const eligible = typeof metadata.next_eligible_date === 'string' ? metadata.next_eligible_date : ''
    const notes: string[] = []
    if (insufficient > 0) {
      notes.push(`本轮有 ${insufficient} 只研究完仍然历史样本不足，不产出策略结果。`)
    }
    if (scheduled > 0) {
      notes.push(`另有 ${scheduled} 只历史样本不足的不进今天的队列：上市历史未满两年的排到`
        + `「上市首日 + 730 天」（自身 268 根预热 + 244 根研究样本），`
        + `其余每 30 天重查一次${eligible ? `，最早 ${eligible} 自动回到增量队列` : ''}，不需要手动重跑。`)
    }
    return notes.length ? notes.join('') : undefined
  })
  const parallelismText = computed(() => {
    const metadata = activeJob.value?.metadata ?? {}
    const active = metadata.current_parallelism
    const maximum = metadata.maximum_parallelism
    const memoryLimit = metadata.memory_worker_limit
    const availableMemory = metadata.available_memory_mb
    const cpuLimit = metadata.cpu_worker_limit
    const cpuLoad = metadata.cpu_load_average_1m
    const visibleCpus = metadata.visible_cpus
    const cpuDetails: string[] = []
    if (typeof visibleCpus === 'number') cpuDetails.push(`${visibleCpus}核`)
    if (typeof cpuLoad === 'number') cpuDetails.push(`系统1分钟负载 ${cpuLoad.toFixed(1)}`)
    const cpuText = typeof cpuLimit === 'number'
      ? `CPU允许 ${cpuLimit} 个标的并发${cpuDetails.length ? `（${cpuDetails.join('，')}）` : ''}`
      : ''
    return typeof active === 'number' && typeof maximum === 'number'
      ? `标的并行 ${active} / 最大 ${maximum}${cpuText ? ` · ${cpuText}` : ''} · 内存动态上限 ${typeof memoryLimit === 'number' ? memoryLimit : maximum}${typeof availableMemory === 'number' ? `（可用约 ${availableMemory} MiB）` : ''}`
      : ''
  })

  // 运行中的这轮跑得是快还是慢，只有百分比看不出来：按已完成的新研究标的数
  // 外推。分母故意用「completed - 复用」，复用标的不花时间，算进去会假装很快。
  //
  // 两个计数器的分母不一样，混着用会把剩余算成负数：`total_symbols` 是**预扫描剔除纯复用
  // 之后**的队列长度（2026-10-08 改的，增量轮里 5224 只哪怕 5100 只可复用也不再显示
  // 「0 / 5224」），而 `completed_symbols` 把复用也计进去了。所以剩下的只数必须拿
  // 「队列长度 − 真正研究完的 − 失败的」，不能直接减 completed。
  const researchPace = computed(() => {
    if (activeIntent.value !== 'full') return null
    const job = activeJob.value
    const metadata = job?.metadata ?? {}
    const total = typeof metadata.total_symbols === 'number' ? metadata.total_symbols : 0
    const completed = typeof metadata.completed_symbols === 'number' ? metadata.completed_symbols : 0
    const reused = typeof metadata.skipped_symbols === 'number' ? metadata.skipped_symbols : 0
    const failed = typeof metadata.failed_symbols === 'number' ? metadata.failed_symbols : 0
    const insufficient = typeof metadata.insufficient_symbols === 'number' ? metadata.insufficient_symbols : 0
    const researched = Math.max(0, completed - reused)
    const started = researchStartedAt(job?.started_at)
    const base = started ?? researchStartedAt(job?.created_at)
    if (base === null || researched < 1 || total <= 0) return null
    const elapsedSeconds = Math.max(1, (elapsedClock.value - base) / 1000)
    return {
      elapsedSeconds,
      excludesQueue: started !== null,
      perSymbolSeconds: elapsedSeconds / researched,
      // 历史样本不足的那些几毫秒就结束，按"每只平均耗时"去外推会凭空多出几十分钟的假剩余。
      remainingSymbols: Math.max(0, total - researched - failed - insufficient),
    }
  })

  const researchPaceText = computed(() => {
    const pace = researchPace.value
    if (!pace) return ''
    const parts = [
      `已运行 ${formatDuration(pace.elapsedSeconds)}${pace.excludesQueue ? '' : '（含排队）'}`,
      `平均每只新研究标的 ${formatDuration(pace.perSymbolSeconds)}`,
    ]
    if (pace.remainingSymbols > 0) {
      parts.push(
        `剩余 ${pace.remainingSymbols} 只预计还需 ${formatDuration(pace.perSymbolSeconds * pace.remainingSymbols)}（队列里剩余的复用标的不会花这么多时间）`,
      )
    }
    return parts.join(' · ')
  })

  const POOL_JOB_STATUS_LABELS: Record<string, string> = {
    queued: '排队中',
    running: '运行中',
    completed: '已完成',
    failed: '失败',
    cancelled: '已取消',
  }

  function poolJobModeLabel(job: StrategyPoolJobSummary): string {
    if (job.mode === 'full') return job.rebuild ? '全市场重选（清空重建）' : '全市场重选'
    if (job.mode === 'single') return `${job.market ?? ''} ${job.code ?? ''} 单股重跑`.trim()
    if (job.mode === 'signals') return '当天信号扫描'
    return '组合回测'
  }

  // 终态任务用后端算好的时长；没跑完的行按页面自己的秒表走，不然列表里正在
  // 研究的那条永远停在「0 分钟」，看不出它到底是卡住了还是刚起步。
  function poolJobDurationText(job: StrategyPoolJobSummary): string {
    if (!isActiveJobStatus(job.status)) {
      if (typeof job.duration_seconds !== 'number') return ''
      return `耗时 ${formatDuration(job.duration_seconds)}${job.duration_includes_queue ? '（含排队）' : ''}`
    }
    return activeJobDurationText(job)
  }

  function activeJobDurationText(job: Pick<StrategyPoolJobState, 'status' | 'started_at' | 'created_at'>): string {
    const started = researchStartedAt(job.started_at)
    const base = started ?? researchStartedAt(job.created_at)
    if (base === null) return ''
    const seconds = Math.max(0, (elapsedClock.value - base) / 1000)
    if (job.status === 'queued') return `已等待 ${formatDuration(seconds)}`
    return `已运行 ${formatDuration(seconds)}${started === null ? '（含排队）' : ''}`
  }

  const signalElapsedText = computed(() => {
    const job = activeJob.value
    return activeIntent.value === 'signals' && job && isActiveJobStatus(job.status)
      ? activeJobDurationText(job)
      : ''
  })

  const signalProgressDetail = computed(() => {
    if (activeIntent.value !== 'signals') return ''
    const metadata = activeJob.value?.metadata ?? {}
    const parts: string[] = []
    if (typeof metadata.scan_session === 'string') parts.push(`交易日 ${metadata.scan_session}`)
    if (typeof metadata.total_symbols === 'number' && metadata.total_symbols > 0) {
      const completed = Number(metadata.completed_symbols ?? 0)
      const skipped = Number(metadata.skipped_symbols ?? 0)
      const failed = Number(metadata.failed_symbols ?? 0)
      parts.push(`已处理 ${completed + skipped + failed} / ${metadata.total_symbols} 项策略`)
      if (typeof metadata.reused_symbols === 'number') parts.push(`复用快照 ${metadata.reused_symbols}`)
      if (failed > 0) parts.push(`失败 ${failed}`)
      if (skipped > 0) parts.push(`跳过 ${skipped}`)
    }
    if (typeof metadata.pending_snapshot_batches === 'number' && metadata.pending_snapshot_batches > 0) {
      parts.push(`待确认保存 ${metadata.pending_snapshot_batches} 批`)
    }
    return parts.join(' · ')
  })

  const improvementObjectives = ['annual_return', 'sharpe'] as const

  function strategyChangesText(changes: StrategyPoolChanges): string {
    return `新增可用 ${changes.new_symbols} 只 · 年化收益改善 ${changes.annual_return.improved_symbols} 只 · 夏普改善 ${changes.sharpe.improved_symbols} 只 · 保留原策略 ${changes.retained_symbols} 只`
  }

  function formatImprovement(value: number | null, objective: StrategyPoolObjective): string {
    if (value == null) return '—'
    return objective === 'annual_return' ? `+${(value * 100).toFixed(2)} 个百分点` : `+${value.toFixed(2)}`
  }

  function poolJobDetailText(job: StrategyPoolJobSummary): string {
    const parts = [POOL_JOB_STATUS_LABELS[job.status] ?? job.status]
    const duration = poolJobDurationText(job)
    if (duration) parts.push(duration)
    const total = job.total_symbols ?? 0
    if (job.mode === 'full') {
      // 完成数包含复用，只有队列内的已处理数能与队列总数直接比较。
      const finished = job.finished_symbols ?? (job.status === 'completed' ? total : null)
      if (total > 0) parts.push(finished === null ? `研究队列 ${total} 只` : `研究队列 ${finished}/${total}`)
      parts.push(`新研究 ${job.newly_researched_symbols ?? 0} · 复用 ${job.skipped_symbols ?? 0}`)
      if (job.failed_symbols) parts.push(`失败 ${job.failed_symbols}`)
    } else if (total > 0) {
      parts.push(`已完成 ${job.completed_symbols ?? 0}/${total}`)
      if (job.failed_symbols) parts.push(`失败 ${job.failed_symbols}`)
    }
    if (job.maximum_parallelism) parts.push(`并行 ${job.maximum_parallelism}`)
    if (job.mode === 'full' || job.mode === 'signals') parts.push(job.automatic ? '自动触发' : '手动触发')
    if (job.dual_objectives) parts.push('两套目标')
    // 正在被本页轮询的那条已经有上方进度面板显示阶段，这里只给其它运行中的任务补。
    if (job.status === 'running' && job.job_id !== activeJobId.value && job.phase_label) {
      parts.push(job.phase_label)
    }
    if (job.error) parts.push(`原因：${job.error}`)
    return parts.join(' · ')
  }

  // 后台跟踪每十分钟写一条信号扫描记录，纯按时间倒序取十条就全是同一句话的扫描，
  // 跑了几小时的全市场研究一条都看不见。分两组各留几条，时间顺序在组内保持。
  const historyGroups = computed(() => {
    const groups = [
      {
        label: '研究与重跑任务（全市场重选 · 单股重跑 · 组合回测）',
        jobs: history.value.filter((job) => job.mode !== 'signals').slice(0, 4),
      },
      {
        label: '当天信号扫描（后台跟踪每十分钟一条）',
        jobs: history.value.filter((job) => job.mode === 'signals').slice(0, 5),
      },
    ]
    return groups.filter((group) => group.jobs.length > 0)
  })

  const historyStatsText = computed(() => {
    const modes = historyStats.value?.modes
    if (!modes) return ''
    const limit = typeof historyStats.value?.sample_limit === 'number' ? historyStats.value.sample_limit : 0
    const lines: string[] = []
    const full = modes.full
    if (full && full.samples > 0) {
      lines.push(
        `全市场重选近 ${full.samples} 次完成耗时：中位 ${formatDuration(full.median_duration_seconds)} · 平均 ${formatDuration(full.avg_duration_seconds)}`,
      )
    }
    if (full && full.samples === 0 && full.throughput_samples > 0 && limit > 0) {
      // 没有一次正常完成的全市场重选时，这一行会整条消失；不点破就被读成「统计坏了」。
      lines.push(`全市场重选最近 ${limit} 次终态里没有一次正常完成（都是失败或取消），给不出平均完成耗时`)
    }
    if (full && full.throughput_samples > 0) {
      lines.push(
        `每只新研究标的中位 ${formatDuration(full.median_seconds_per_symbol)}（${full.throughput_samples} 轮样本，平均并行 ${full.avg_parallelism?.toFixed(1) ?? '—'}）`,
      )
    }
    const signals = modes.signals
    if (signals && signals.samples > 0) {
      lines.push(`信号扫描近 ${signals.samples} 次中位 ${formatDuration(signals.median_duration_seconds)}`)
    }
    const single = modes.single
    if (single && single.samples > 0) {
      lines.push(`单股重跑近 ${single.samples} 次中位 ${formatDuration(single.median_duration_seconds)}`)
    }
    return lines.join('；')
  })

  const historyStatsNote = computed(() => {
    const stats = historyStats.value
    if (!stats || typeof stats.sample_limit !== 'number') return ''
    const full = stats.modes?.full
    const missingStart = full && full.samples > 0 ? full.samples - full.started_at_samples : 0
    return `统计口径：每种任务各取最近 ${stats.sample_limit} 次终态记录；被取消的轮次只计入「每只新研究标的」耗时，不计入完成耗时；失败任务两项都不计。${missingStart > 0 ? `其中 ${missingStart} 次全市场重选没有记录开始时间，时长含排队。` : ''}`
  })

  function formatResearchElapsed(startedAt: number | null): string {
    if (startedAt === null) return '--:--:--'
    const seconds = Math.max(0, Math.floor((elapsedClock.value - startedAt) / 1000))
    return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map((value) => String(value).padStart(2, '0')).join(':')
  }


  return {
    progress,
    progressPercent,
    progressHeading,
    phaseLabel,
    currentSymbol,
    activeTickerProgress,
    progressCountText,
    progressCountTitle,
    parallelismText,
    researchPace,
    researchPaceText,
    poolJobModeLabel,
    poolJobDurationText,
    activeJobDurationText,
    signalElapsedText,
    signalProgressDetail,
    improvementObjectives,
    strategyChangesText,
    formatImprovement,
    poolJobDetailText,
    historyGroups,
    historyStatsText,
    historyStatsNote,
    formatResearchElapsed,
  }
}
