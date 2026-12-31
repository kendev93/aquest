import { computed, ref, type Ref } from 'vue'

import { ApiError } from '../api/client'
import type { DataStoreStatus, MarketSyncJobState } from '../types'
import { formatDuration } from '../utils/format'
import { formatChinaTimestamp } from '../utils/time'
import { PollFatalError } from './usePolling'

interface MarketDataProgressOptions {
  marketJob: Ref<MarketSyncJobState | null>
  syncLoading: Ref<boolean>
  syncLabel: Ref<string>
  storeStatus: Ref<DataStoreStatus | null>
}

export function useMarketDataProgress(options: MarketDataProgressOptions) {
  const { marketJob, syncLoading, syncLabel, storeStatus } = options
  const MARKET_POLL_RETRY_STEP_MS = 2_000
  const MARKET_POLL_RETRY_MAX_MS = 10_000
  /** 连续读状态到这个次数就认输：一直 5xx 说明服务真出问题，无限重试只是把假死藏起来。 */
  const MARKET_POLL_MAX_FAILURES = 10

  /** 按任务记「页面已经不再跟踪」的原因：进度条停在旧数字上时必须同时说明它在停什么。 */
  const trackingLostReason = ref<Record<string, string>>({})

  function trackingLostText(jobId: string | undefined): string {
    return jobId ? trackingLostReason.value[jobId] ?? '' : ''
  }

  function clearTrackingLost(jobId: string): void {
    if (!trackingLostReason.value[jobId]) return
    const rest = { ...trackingLostReason.value }
    delete rest[jobId]
    trackingLostReason.value = rest
  }

  /**
   * 读一次任务状态失败不代表任务死了。
   *
   * 以前一次网络抖动就把 `pollUntil` 打断，而进度条继续显示「正在重新下载… 13%」：
   * 用户既看不出页面已经放弃，也看不出后台还在跑，这正是「不知道好了还是没好」的来路。
   * 任务是终态（`until` 抛的 `PollFatalError`）和状态已被回收（404）不该重试——
   * 前者会把真失败藏成十次重试，后者再怎么等都不会再有状态。
   */
  function marketPollRetryDelay(error: unknown, failures: number): number | null {
    if (error instanceof PollFatalError) return null
    if (error instanceof ApiError && error.status === 404) return null
    if (failures >= MARKET_POLL_MAX_FAILURES) return null
    return Math.min(MARKET_POLL_RETRY_STEP_MS * failures, MARKET_POLL_RETRY_MAX_MS)
  }

  function noteTrackingLost(job: MarketSyncJobState | null): void {
    if (!job || (job.status !== 'queued' && job.status !== 'running')) return
    // 失败原因由提示条负责，这里只负责说一句"下面的数字不再更新了，但任务还活着"。
    trackingLostReason.value = {
      ...trackingLostReason.value,
      [job.job_id]: '页面已停止读取任务状态，后台任务仍在运行；下面的数字停在最后一次读到的状态。',
    }
  }

  /**
   * 任务阶段的人话。`deleting` 是修复独有的第一段：它没有任何可报的中间量，
   * 不点名的话用户看到的就是一条钉在 0% 的进度条，而这段时间命中标的在库里是空的。
   */
  const MARKET_PHASE_TEXT: Record<string, string> = {
    planning: '正在规划同步区间…',
    deleting: '正在删除待修标的的全部历史…',
    fetching: '正在并发下载在线日线…',
    instrument_discovery: '正在刷新证券列表…',
    online_bars: '正在同步在线日线…',
    merging: '正在合并行情分片…',
    cleanup: '正在清理临时分片…',
    precomputing: '正在重算指标缓存…',
    market_caps: '正在回补历史市值…',
  }

  /** 进度条的数字是**按阶段**归一的：合并阶段会从现在的 99% 掉回 60% 左右，所以百分比必须跟着阶段名一起看。 */
  function progressPhaseText(job: MarketSyncJobState | null): string {
    if (!job) return ''
    if (job.status === 'queued') return '排队等待行情任务闸门…'
    return MARKET_PHASE_TEXT[job.phase ?? ''] ?? ''
  }

  const marketJobTitle = computed(() => {
    if (marketJob.value?.status === 'queued' || marketJob.value?.status === 'running') {
      return activeJobDescription(marketJob.value)
    }
    if (syncLoading.value) return syncLabel.value || '后台任务进行中…'
    return '最近一次任务'
  })

  /** 同步与体检/修复共用这套显示函数：同一个任务不该在两个面板各画一套口径。 */
  function isLiveMarketJob(job: MarketSyncJobState | null): boolean {
    return job?.status === 'queued' || job?.status === 'running'
  }

  function progressWorkerCount(job: MarketSyncJobState | null): number {
    const value = job?.metadata?.worker_count
    if (typeof value === 'number' && Number.isFinite(value)) return value
    return job?.worker_count ?? 8
  }

  function currentSyncDetail(job: MarketSyncJobState | null): Record<string, unknown> | null {
    const value = job?.metadata?.current_instrument
    if (!value || typeof value !== 'object' || Array.isArray(value)) return null
    return value as Record<string, unknown>
  }

  function currentSyncInstrumentText(job: MarketSyncJobState | null): string {
    const detail = currentSyncDetail(job)
    if (!detail) return '—'
    const market = typeof detail.market === 'string' ? detail.market : ''
    const code = typeof detail.code === 'string' ? detail.code : ''
    const symbol = typeof detail.symbol === 'string' ? detail.symbol : ''
    const name = typeof detail.name === 'string' && detail.name ? detail.name : ''
    const assetType = typeof detail.asset_type === 'string' ? detail.asset_type : ''
    const identity = [market, code].filter(Boolean).join(' ') || symbol
    return [identity, name, assetType].filter(Boolean).join(' · ') || '—'
  }

  function currentSyncRangeText(job: MarketSyncJobState | null): string {
    const metadata = job?.metadata
    if (!metadata) return '—'
    const start = typeof metadata.range_start === 'string'
      ? metadata.range_start
      : typeof metadata.requested_start === 'string' ? metadata.requested_start : ''
    const end = typeof metadata.range_end === 'string'
      ? metadata.range_end
      : typeof metadata.requested_end === 'string' ? metadata.requested_end : ''
    if (start && end) return `${start} → ${end}`
    return typeof metadata.range_label === 'string' ? metadata.range_label : '正在读取日期范围…'
  }

  function currentSyncStatusText(job: MarketSyncJobState | null): string {
    const status = job?.metadata?.current_status
    return {
      fetching: '正在请求',
      imported: '已导入',
      updated: '已更新',
      unchanged: '无变化',
      error: '失败',
    }[typeof status === 'string' ? status : ''] ?? '处理中'
  }

  /**
   * 并发下载时这只标的只是「某个 worker 最后上报的那一只」。
   *
   * 8 路进程池都往同一个 `current_instrument` 键上写自己那只，谁最后写完谁上屏；
   * 说「当前同步」会让用户以为整条任务只在传这只票，进而误判「下错标的了」。
   */
  function currentSyncDetailLabel(job: MarketSyncJobState | null): string {
    if (job?.status !== 'running') return '最近同步'
    const workers = progressWorkerCount(job)
    return workers > 1 ? `${workers} 路并发下载中，这是最近上报的一只` : '当前同步'
  }

  /** 哪一路 worker 报的，用来解释这条记录为什么会被下一秒换掉。 */
  function currentSyncWorkerText(job: MarketSyncJobState | null): string {
    const value = job?.metadata?.worker_id
    return typeof value === 'number' && Number.isFinite(value) ? `worker ${value} 上报` : ''
  }

  function currentSyncBarCount(job: MarketSyncJobState | null): number | null {
    const value = job?.metadata?.bar_count
    return typeof value === 'number' && Number.isFinite(value) ? value : null
  }

  function currentSyncRetry(job: MarketSyncJobState | null): number {
    const value = job?.metadata?.retry
    return typeof value === 'number' && Number.isFinite(value) ? value : 0
  }

  const catalogCountsText = computed(() => {
    const counts = marketJob.value?.result?.catalog_counts
    if (!counts) return ''
    return Object.entries(counts).map(([label, count]) => `${label} ${count}`).join(' · ')
  })

  /** 模拟盘对比基准的本地覆盖：每只基准最新到哪一天、有多少根。 */
  const benchmarkMetaText = computed(() => {
    const benchmark = storeStatus.value?.benchmark
    if (!benchmark) return ''
    const series = benchmark.series?.length ? benchmark.series : [benchmark]
    return series.map(item => (
      item.rows <= 0
        ? `${item.label}：尚未同步`
        : `${item.label}：最新 ${item.end ?? '—'} · ${item.rows} 根`
    )).join('；')
  })

  const benchmarkSyncFailed = computed(() => {
    const lastSync = storeStatus.value?.benchmark?.last_sync
    if (!lastSync) return false
    return lastSync.status === 'failed'
      || Object.values(lastSync.series ?? {}).some(item => item.status === 'failed')
  })

  /**
   * 最近一次基准同步结果。
   *
   * 基准拉取失败以前只写日志和那条同步任务的结果，下一次同步成功就把它盖掉了，
   * 连续几天取不到（上游断连）在页面上完全看不出来——这里把它常驻显示。
   */
  const benchmarkSyncText = computed(() => {
    const lastSync = storeStatus.value?.benchmark?.last_sync
    if (!lastSync) return ''
    const at = lastSync.finished_at ? ` · ${formatChinaTimestamp(lastSync.finished_at)}` : ''
    const series = Object.values(lastSync.series ?? {})
    const failed = series.filter(item => item.status === 'failed')
    if (lastSync.status === 'failed' || failed.length) {
      const detail = failed.length
        ? failed.map(item => `${item.label}：${item.message ?? '原因未记录'}`).join('；')
        : lastSync.message ?? '原因未记录'
      return `最近一次基准同步失败${at}：${detail}`
    }
    if (lastSync.status === 'skipped') {
      return `最近一次基准同步跳过${at}：${lastSync.message ?? '当前行情源不支持'}`
    }
    if (series.length) {
      const text = series.length === 1
        ? (typeof series[0]!.bars === 'number' ? `写入 ${series[0]!.bars} 根` : '已刷新')
        : series.map(item => `${typeof item.bars === 'number' ? `写入 ${item.bars} 根` : '已刷新'}（${item.symbol}）`).join('、')
      return `最近一次基准同步：${text}${at}`
    }
    const bars = typeof lastSync.bars === 'number' ? `写入 ${lastSync.bars} 根` : '已刷新'
    return `最近一次基准同步：${bars}${at}`
  })

  const benchmarkBehindText = computed(() => {
    const benchmark = storeStatus.value?.benchmark
    const dataEnd = storeStatus.value?.data_end
    if (!benchmark || !dataEnd) return ''
    const series = benchmark.series?.length ? benchmark.series : [benchmark]
    const behind = series.filter(item => item.rows > 0 && item.end && item.end < dataEnd)
    if (!behind.length) return ''
    return behind.map(item => (
      `${series.length > 1 ? `${item.label} ` : ''}基准最新只到 ${item.end}，落后行情 ${dataEnd}`
    )).join('；')
  })

  /**
   * 行情比交易日历新时给一句解释。
   *
   * 日历表只由自动同步在收盘后（18:30 之后）写入，手动同步只补日线、不碰它，所以
   * 只要那晚容器没在线、或日历请求失败回退到自然日，日历就会停在最后一个成功写入的
   * session。面板上三个日期来自两条路径，不点破就会被读成"日期错了"——而停牌判定和
   * 自动同步的目标 session 都以这张表为准，滞后本身是有后果的。
   */
  const calendarBehindBarsText = computed(() => {
    const latest = storeStatus.value?.market_calendar_latest_date
    const dataEnd = storeStatus.value?.data_end
    if (!latest || !dataEnd || latest >= dataEnd) return ''
    return `交易日历停在 ${latest}，行情已到 ${dataEnd}：日历只由自动同步在收盘后写入，手动同步不会更新它`
  })

  /**
   * 按任务记最近 30 秒的轮询采样。
   *
   * 速率只能在这儿算：任务状态里没有一个"开始下载"的时间戳（`created_at` 还含着排队
   * 和删除），而后端各阶段的总数口径又各不相同。更要紧的是页面侧能分辨"跑得慢"和
   * "真卡住"——一条不动的百分比分不出这两种情况。
   */
  interface PaceSample {
    at: number
    scanned: number
  }

  const PACE_WINDOW_MS = 30_000
  const PACE_MIN_SAMPLES_MS = 3_000
  const paceSamples = ref<Record<string, PaceSample[]>>({})

  function noteProgressSample(job: MarketSyncJobState): void {
    if (job.status !== 'running') {
      if (!paceSamples.value[job.job_id]) return
      const rest = { ...paceSamples.value }
      delete rest[job.job_id]
      paceSamples.value = rest
      return
    }
    const now = Date.now()
    const kept = [...(paceSamples.value[job.job_id] ?? []), { at: now, scanned: job.total_scanned }]
      .filter((sample) => now - sample.at <= PACE_WINDOW_MS)
      .slice(-60)
    paceSamples.value = { ...paceSamples.value, [job.job_id]: kept }
  }

  /** 进度条的百分比是按阶段归一的，所以单位也跟着阶段走：合并数的是区间，不是标的。 */
  function progressUnit(job: MarketSyncJobState | null): string {
    // 合并与清理现在是几步就做完的事，用「只/秒」去外推只剩几十毫秒的剩余没有意义。
    if (job?.phase === 'merging' || job?.phase === 'cleanup') return ''
    if (job?.phase === 'market_caps') return '个交易日'
    return '只'
  }

  function progressPaceText(job: MarketSyncJobState | null): string {
    if (!job || job.status !== 'running' || job.total_candidates <= 1) return ''
    const samples = paceSamples.value[job.job_id] ?? []
    if (samples.length < 2) return ''
    const first = samples[0]
    const last = samples[samples.length - 1]
    const elapsedSeconds = (last.at - first.at) / 1000
    if (elapsedSeconds < PACE_MIN_SAMPLES_MS / 1000) return ''
    const advanced = last.scanned - first.scanned
    const unit = progressUnit(job)
    if (!unit) return ''
    if (advanced <= 0) {
      return elapsedSeconds >= 5
        ? `最近 ${Math.round(elapsedSeconds)} 秒没有新增进度（多半卡在等在线源或等库）`
        : ''
    }
    const perSecond = advanced / elapsedSeconds
    const remaining = Math.max(job.total_candidates - job.total_scanned, 0)
    const eta = remaining > 0 ? ` · 本阶段还剩约 ${formatDuration(remaining / perSecond)}` : ' · 本阶段即将结束'
    return `实测 ${perSecond.toFixed(1)} ${unit}/秒${eta}`
  }

  /** 阶段那行只说「这一步跑得多快、还差多久」；已下载多少只由上面的统计行负责，两行不重复。 */
  function progressStageNote(job: MarketSyncJobState | null): string {
    if (!job) return ''
    if (job.phase === 'instrument_discovery' && !currentSyncDetail(job)) return '等待在线证券列表返回…'
    return progressPaceText(job)
  }

  /**
   * 只报 0/1 的任务（体检就是：扫完之前拿不出分母）用动画条而不是 0%：
   * 一条钉在 0% 的实心和「卡住了」长得一模一样，而体检本来就要跑几十秒。
   */
  function marketProgressIndeterminate(job: MarketSyncJobState | null): boolean {
    return Boolean(job?.status === 'running' && job.total_candidates <= 1)
  }

  function marketProgressSummary(job: MarketSyncJobState | null): string {
    if (!job) return '已处理 0 / 0'
    const metadata = job.metadata ?? {}
    if (job.phase === 'deleting') {
      const targets = typeof metadata.delete_targets === 'number' ? metadata.delete_targets : job.total_candidates
      const range = typeof metadata.delete_range === 'string' ? `（${metadata.delete_range}）` : ''
      return `待删除 ${targets} 只标的的全部历史${range}`
    }
    if (job.phase === 'merging') {
      // 所有分片一次合并，没有「第几个分片」可报；给要写入的日线根数，能看出工作量。
      const staged = typeof metadata.staged_rows === 'number' ? metadata.staged_rows : null
      return staged !== null ? `正在合并 ${staged.toLocaleString()} 根日线…` : '正在合并行情分片…'
    }
    if (job.phase === 'precomputing') {
      const done = typeof metadata.precompute_done === 'number' ? metadata.precompute_done : 0
      const total = typeof metadata.precompute_total === 'number' ? metadata.precompute_total : 0
      return total > 0 ? `已重算 ${done} / ${total} 只` : '正在重算指标缓存…'
    }
    if (job.phase === 'market_caps') {
      return `已回补 ${job.total_scanned} / ${job.total_candidates} 个交易日`
    }
    if (job.phase === 'fetching') {
      const downloaded = typeof metadata.downloaded_targets === 'number'
        ? metadata.downloaded_targets
        : typeof metadata.completed === 'number' ? metadata.completed + (typeof metadata.failed === 'number' ? metadata.failed : 0) : job.total_scanned
      const total = typeof metadata.planned_jobs === 'number' ? metadata.planned_jobs : job.total_candidates
      return `已下载 ${downloaded} / ${total}`
    }
    return `已处理 ${job.total_scanned} / ${job.total_candidates}`
  }

  function activeJobDescription(job: MarketSyncJobState): string {
    return job.description || '行情同步'
  }

  return {
    trackingLostText,
    clearTrackingLost,
    marketPollRetryDelay,
    noteTrackingLost,
    progressPhaseText,
    marketJobTitle,
    isLiveMarketJob,
    progressWorkerCount,
    currentSyncDetail,
    currentSyncInstrumentText,
    currentSyncRangeText,
    currentSyncStatusText,
    currentSyncDetailLabel,
    currentSyncWorkerText,
    currentSyncBarCount,
    currentSyncRetry,
    catalogCountsText,
    benchmarkMetaText,
    benchmarkSyncFailed,
    benchmarkSyncText,
    benchmarkBehindText,
    calendarBehindBarsText,
    noteProgressSample,
    progressStageNote,
    marketProgressIndeterminate,
    marketProgressSummary,
    activeJobDescription,
  }
}
