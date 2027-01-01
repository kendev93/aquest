<script setup lang="ts">
import PageIntro from '../components/PageIntro.vue'
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref } from 'vue'

import { ApiError, describeError } from '../api/client'
import { INTERACTIVE_JOB_TIMEOUT_MS, PollFatalError, PollTimeoutError, pollUntil, useBackgroundPoll } from '../composables/usePolling'
import { useMarketDataProgress } from '../composables/useMarketDataProgress'
import {
  cancelMarketDataJob,
  createHealthCheck,
  createHealthRepair,
  createMarketCapBackfill,
  createOnlineRefresh,
  createOnlineSync,
  fetchActiveMarketDataJobs,
  fetchLocalChart,
  fetchLocalInstruments,
  fetchStoreStatus,
  getMarketDataJob,
} from '../api/marketData'
import type {
  DataStoreStatus,
  InstrumentBoard,
  InstrumentType,
  LocalInstrument,
  LocalInstrumentMeta,
  LocalMarketChart,
  LocalMarketScope,
  MarketChartPeriod,
  MarketDataHealthReport,
  MarketHealthJobState,
  MarketHealthRepairOutcome,
  MarketSyncJobState,
} from '../types'
import MarketCandlestickChart from '../components/MarketCandlestickChart.vue'
import TermHint from '../components/TermHint.vue'
import AppTopbar from '../components/AppTopbar.vue'
import { BOARD_OPTIONS, INSTRUMENT_TYPE_OPTIONS } from '../utils/instrumentOptions'
import { formatNumber } from '../utils/format'
import { formatChinaTimestamp } from '../utils/time'

const MA_OPTIONS = [
  { key: 'ma5', label: 'MA5' },
  { key: 'ma10', label: 'MA10' },
  { key: 'ma20', label: 'MA20' },
  { key: 'ma60', label: 'MA60' },
]

// 本系统只研究股票：基金（含 ETF）、指数和 B 股不在同步范围内，不作为可选项出现。
const form = reactive({
  syncUniverse: 'all' as 'all' | 'sh' | 'sz',
  syncInstrumentTypes: ['stock'] as InstrumentType[],
  syncBoards: [] as InstrumentBoard[],
  // 默认不强制：本交易日已经下完时，点一次应该什么都没发生，而不是把 5000 多只重新问一遍。
  syncForce: false,
  market: 'all' as LocalMarketScope,
  keyword: '',
  page: 1,
  pageSize: 50,
  startDate: '',
  endDate: '',
})
const instruments = ref<LocalInstrument[]>([])
const listMeta = ref<LocalInstrumentMeta | null>(null)
const selected = ref<LocalInstrument | null>(null)
// 目录到底读到过没有。挂载时若有任务在跑会跳过首屏加载（见 onMounted），
// 任务结束那次刷新就是唯一的补调时机，否则列表和 K 线会一直空白。
const chart = ref<LocalMarketChart | null>(null)
const maKeys = ref(MA_OPTIONS.map((option) => option.key))
const period = ref<MarketChartPeriod>('daily')
const showRsi = ref(true)
const showMacd = ref(true)
const loading = ref(false)
const chartLoading = ref(false)
const message = ref('')
const storeStatus = ref<DataStoreStatus | null>(null)
const syncLoading = ref(false)
const syncLabel = ref('')
const syncNotice = ref('')
const marketJob = ref<MarketSyncJobState | null>(null)
const activeMarketJobs = ref<MarketSyncJobState[]>([])
const MARKET_JOB_POLL_INTERVAL_MS = 500
const MARKET_STATUS_POLL_INTERVAL_MS = 15000
const ACTIVE_JOB_POLL_INTERVAL_MS = 1000
const IDLE_JOB_POLL_INTERVAL_MS = 5000
const INITIAL_DAILY_CANDLES = 1000
const healthOwnedJobId = ref('')
const {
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
} = useMarketDataProgress({
  marketJob,
  syncLoading,
  syncLabel,
  storeStatus,
})

let trackingMarketJob = false
const listError = ref('')
const chartError = ref('')
const showFullChart = ref(false)
const chartHasMore = computed(() => (
  period.value === 'daily' && !showFullChart.value && !form.startDate && !form.endDate
  && chart.value !== null && chart.value.bars < chart.value.total_daily_bars
))
const selectedTitle = computed(() => (
  selected.value ? `${selected.value.market} ${selected.value.code}` : '请选择品种'
))

const marketCapMetaText = computed(() => {
  const cap = storeStatus.value?.market_cap
  if (!cap?.end) return ''
  const range = cap.start ? `${cap.start} → ${cap.end}` : cap.end
  const lastSync = cap.last_sync
  const failure = lastSync?.status === 'failed' && lastSync.message
    ? ` · 最近同步失败：${lastSync.message}`
    : ''
  return `历史市值覆盖 ${range}${failure}`
})

function apiMessage(error: unknown): string {
  return describeError(error, { fallback: '行情数据读取失败，请检查数据导入状态后重试。' })
}

function hasActiveMarketDataJob(): boolean {
  // 体检和修复一样独占行情库，所以它们进行中时 503 同样是噪声，不该弹错误条。
  const health = healthJob.value
  return syncLoading.value
    || activeMarketJobs.value.some((job) => job.status === 'queued' || job.status === 'running')
    || marketJob.value?.status === 'queued'
    || marketJob.value?.status === 'running'
    || health?.status === 'queued'
    || health?.status === 'running'
}

function isTransientStoreStatusError(error: unknown): boolean {
  return error instanceof ApiError
    && error.status === 503
    && hasActiveMarketDataJob()
}

// 后端说「不用下载」时要讲清三件事：覆盖到哪一天、这个范围有多少只、想硬下该怎么办。
function skippedSyncText(job: {
  session?: string | null
  instruments?: number | null
  synced_at?: string | null
}): string {
  const session = job.session ?? '最新交易日'
  const at = job.synced_at ? `，完成于 ${formatChinaTimestamp(job.synced_at)}` : ''
  return `本地已覆盖 ${session} 收盘${at}，本次没有下载。要重下请勾选「强制重新下载」。`
}

function syncScopePayload(): {
  instrument_types?: InstrumentType[]
  boards?: InstrumentBoard[]
} {
  return {
    ...(form.syncInstrumentTypes.length > 0
      ? { instrument_types: [...form.syncInstrumentTypes] }
      : {}),
    ...(form.syncBoards.length > 0 ? { boards: [...form.syncBoards] } : {}),
  }
}

function toggleInstrumentType(type: InstrumentType): void {
  form.syncInstrumentTypes = form.syncInstrumentTypes.includes(type)
    ? form.syncInstrumentTypes.filter((item) => item !== type)
    : [...form.syncInstrumentTypes, type]
}

function toggleBoard(board: InstrumentBoard): void {
  form.syncBoards = form.syncBoards.includes(board)
    ? form.syncBoards.filter((item) => item !== board)
    : [...form.syncBoards, board]
}

let pageUnmounted = false
const pageActive = ref(true)
onActivated(() => { pageActive.value = true })
onDeactivated(() => { pageActive.value = false })
onUnmounted(() => { pageUnmounted = true })

async function loadStoreStatus(): Promise<void> {
  if (pageUnmounted) return
  try {
    const status = await fetchStoreStatus()
    if (pageUnmounted) return
    storeStatus.value = status
    const pendingJob = status.auto_sync_job_id
      ? { id: status.auto_sync_job_id, label: '正在自动同步最新行情…' }
      : null
    if (pendingJob && marketJob.value?.job_id !== pendingJob.id) {
      syncLoading.value = true
      syncLabel.value = pendingJob.label
      try {
        beginJob(pendingJob.id, 'running')
        await waitForJob(pendingJob.id)
        await loadStoreStatus()
        await loadInstruments()
      } catch (error) {
        message.value = apiMessage(error)
      } finally {
        syncLoading.value = false
        syncLabel.value = ''
      }
    }
  } catch (error) {
    if (isTransientStoreStatusError(error)) return
    message.value = apiMessage(error)
  }
}

function updateActiveMarketJob(state: MarketSyncJobState): void {
  if (state.status === 'completed' || state.status === 'failed' || state.status === 'cancelled') {
    activeMarketJobs.value = activeMarketJobs.value.filter((job) => job.job_id !== state.job_id)
    return
  }
  const current = activeMarketJobs.value.filter((job) => job.job_id !== state.job_id)
  activeMarketJobs.value = [...current, state]
}

async function loadActiveMarketJobs(): Promise<void> {
  try {
    const previous = activeMarketJobs.value
    const running = (await fetchActiveMarketDataJobs()) ?? []
    if (pageUnmounted) return
    running.forEach(noteProgressSample)
    // 体检/修复交给健康检查面板显示；在两个面板各画一条进度条只会让人对不上数。
    const jobs = running.filter((job) => job.job_id !== healthOwnedJobId.value)
    activeMarketJobs.value = jobs
    const activeIds = new Set(jobs.map((job) => job.job_id))
    for (const previousJob of previous) {
      if (activeIds.has(previousJob.job_id)) continue
      try {
        const terminal = await getMarketDataJob(previousJob.job_id)
        if (terminal.status === 'completed' || terminal.status === 'failed' || terminal.status === 'cancelled') {
          if (marketJob.value?.job_id === terminal.job_id) marketJob.value = terminal
          if (terminal.status === 'cancelled') {
            message.value = `行情任务 ${terminal.job_id.slice(0, 8)}… 已取消，已经写入的数据已保留。`
          }
        }
      } catch {
        // The in-memory runner may evict a completed task before this refresh.
      }
    }
    const activeCurrent = marketJob.value && jobs.find((job) => job.job_id === marketJob.value?.job_id)
    if (activeCurrent) {
      marketJob.value = activeCurrent
    } else if (jobs.length > 0) {
      marketJob.value = jobs[0]
    }
    if (jobs.length > 0) {
      syncLoading.value = true
      if (!syncLabel.value) syncLabel.value = activeJobDescription(jobs[0])
    } else {
      const currentStatus = marketJob.value?.status
      const currentFinished = currentStatus === 'completed'
        || currentStatus === 'failed'
        || currentStatus === 'cancelled'
      if (!syncLoading.value || (currentStatus && !currentFinished)) return
      syncLoading.value = false
      syncLabel.value = ''
      if (currentFinished) await loadInstruments()
    }
  } catch {
    // Active-job discovery is informational; the individual task poll remains authoritative.
  }
}

async function waitForJob(jobId: string): Promise<void> {
  trackingMarketJob = true
  let state: MarketSyncJobState
  try {
    state = await pollUntil(
      async () => {
        const current = await getMarketDataJob(jobId)
        marketJob.value = current
        updateActiveMarketJob(current)
        noteProgressSample(current)
        return current
      },
      {
        intervalMs: MARKET_JOB_POLL_INTERVAL_MS,
        shouldContinue: () => pageActive.value,
        retryableError: marketPollRetryDelay,
        until: (current) => {
          if (current.status === 'failed') {
            throw new PollFatalError(current.error ?? '行情同步失败。')
          }
          return current.status === 'completed' || current.status === 'cancelled'
        },
      },
    )
  } catch (error) {
    noteTrackingLost(marketJob.value)
    throw error
  } finally {
    trackingMarketJob = false
  }
  if (state.status === 'completed') {
    if (state.result?.errors) {
      message.value = `同步完成，但有 ${state.result.errors} 个错误。`
    } else {
      message.value = ''
    }
  } else {
    message.value = '行情同步已取消，已经写入的数据已保留。'
  }
}

function beginJob(jobId: string, status: string): void {
  const state: MarketSyncJobState = {
    job_id: jobId,
    status: status as MarketSyncJobState['status'],
    progress: 0,
    total_candidates: 0,
    total_scanned: 0,
    errors: 0,
    error: null,
    result: null,
    metadata: {},
  }
  clearTrackingLost(jobId)
  marketJob.value = state
  updateActiveMarketJob(state)
}

async function cancelActiveMarketJob(jobId: string): Promise<void> {
  try {
    await cancelMarketDataJob(jobId)
    message.value = `已请求取消任务 ${jobId.slice(0, 8)}…，正在等待当前请求结束。`
    await loadActiveMarketJobs()
  } catch (error) {
    message.value = apiMessage(error)
  }
}

async function syncOnlineData(): Promise<void> {
  syncLoading.value = true
  syncLabel.value = '正在同步行情…'
  message.value = ''
  syncNotice.value = ''
  try {
    // 不发 bars：这个字段从请求到配置都无人消费（区间只由 _requested_ranges 决定），
    // 界面上也没有"拉多少根"可调。
    const job = await createOnlineSync({
      universe: form.syncUniverse,
      ...syncScopePayload(),
      force: form.syncForce,
    })
    // 后端判定「这个范围已经下到了本交易日收盘」时不会建任务：没有 job_id 可跟，
    // 直接把结论说给用户，而不是让他盯一条 0/0 的进度条。
    if (job.skipped) {
      syncNotice.value = skippedSyncText(job)
      await loadStoreStatus()
      return
    }
    beginJob(job.job_id ?? '', job.status)
    await waitForJob(job.job_id ?? '')
    await loadStoreStatus()
    await loadInstruments()
  } catch (error) {
    message.value = apiMessage(error)
  } finally {
    syncLoading.value = false
    syncLabel.value = ''
  }
}

async function syncMarketCapHistory(): Promise<void> {
  syncLoading.value = true
  syncLabel.value = '正在回补历史市值…'
  message.value = ''
  syncNotice.value = ''
  try {
    const job = await createMarketCapBackfill()
    beginJob(job.job_id, job.status)
    await waitForJob(job.job_id)
    await loadStoreStatus()
    const result = marketJob.value?.result
    if (result) {
      const fetched = typeof result.dates_fetched === 'number' ? result.dates_fetched : 0
      const skipped = typeof result.dates_skipped === 'number' ? result.dates_skipped : 0
      const failed = typeof result.errors === 'number' ? result.errors : 0
      const rows = typeof result.rows === 'number' ? result.rows : 0
      message.value = failed > 0
        ? `历史市值回补部分完成：写入 ${fetched} 个交易日 / ${rows} 行，跳过 ${skipped} 个已有交易日，失败 ${failed} 个交易日。可再次点「补全历史市值」重试缺失日期。`
        : `历史市值回补完成：写入 ${fetched} 个交易日 / ${rows} 行，跳过 ${skipped} 个已有交易日。`
    }
  } catch (error) {
    message.value = apiMessage(error)
  } finally {
    syncLoading.value = false
    syncLabel.value = ''
  }
}

async function refreshOnlineData(): Promise<void> {
  if (
    !window.confirm(
      '将重新下载所选范围的完整历史，并替换成功下载的已收盘日线。未下载到的历史会保留。确定继续？',
    )
  ) {
    return
  }
  syncLoading.value = true
  syncLabel.value = '正在重下全部历史…'
  message.value = ''
  try {
    const job = await createOnlineRefresh({
      universe: form.syncUniverse,
      ...syncScopePayload(),
      confirm: true,
    })
    beginJob(job.job_id, job.status)
    await waitForJob(job.job_id)
    await loadStoreStatus()
    await loadInstruments()
    const result = marketJob.value?.result
    if (marketJob.value?.status === 'cancelled') {
      message.value = '行情重刷已取消，库中已有行情仍可查看。'
    } else if (result) {
      const errors = result.errors ?? 0
      message.value = `重刷完成，写入 ${result.written_bars ?? 0} 根日线。${errors ? `下载失败 ${errors} 个，未下载到的历史已保留。` : ''}`
    }
  } catch (error) {
    message.value = apiMessage(error)
  } finally {
    syncLoading.value = false
    syncLabel.value = ''
  }
}

const healthReport = ref<MarketDataHealthReport | null>(null)
const healthChecking = ref(false)
const healthRepairing = ref(false)
const healthRepaired = ref<MarketHealthRepairOutcome | null>(null)
const healthJob = ref<MarketHealthJobState | null>(null)
const healthMessage = ref('')
/** 有问题的检查项才能送去重下。不给按钮的三项各有各的理由：零成交重下多半还是同一份数据，
 * 除权漏记嫌疑缺的是事件记录而不是 bar，数据陈旧里混着已退市与长期停牌——先删全史再重下
 * 对它们是把补不回来的历史删掉。判据只由后端 `repairable` 决定，前端不再自己列名单。 */
const healthIssues = computed(() =>
  (healthReport.value?.checks ?? []).filter(
    (check) => check.affected_instruments > 0 && check.repairable,
  ),
)

const healthSummary = computed(() => {
  const checks = healthReport.value?.checks ?? []
  const bad = checks.filter((check) => check.severity !== 'ok')
  if (!checks.length) return null
  return {
    total: checks.length,
    bad: bad.length,
    instruments: healthReport.value?.instrument_count ?? 0,
    days: healthReport.value?.calendar_days ?? 0,
  }
})

const healthJobTitle = computed(() => {
  const description = healthJob.value?.description
  if (description) return healthRepairing.value ? `${description}（先删后下）` : description
  return healthRepairing.value ? '正在准备修复…' : '正在扫描行情库…'
})

/**
 * 删多少、回多少 = 在线源给的就是同一批日线。
 *
 * 这时候缺口不是"没下载下来"，重下改不出任何东西。不点破的话，用户只会反复点
 * 「一键修复」，每轮删上百万行、重下几分钟、把指标缓存整体作废一遍。
 */
function repairNoChangeText(outcome: MarketHealthRepairOutcome | null): string {
  if (!outcome || !outcome.requested_codes) return ''
  const deleted = outcome.deleted_bars ?? 0
  const written = outcome.written_bars ?? 0
  if (!deleted || deleted !== written || (outcome.errors ?? 0) > 0) return ''
  return `删 ${deleted} 根、原样写回 ${written} 根：这批缺口在线源同样没有（多为长期停牌），重下改不出任何东西，别反复点。`
}

function severityText(severity: string): string {
  if (severity === 'error') return '异常'
  if (severity === 'warn') return '提示'
  return '正常'
}

function beginHealthJob(jobId: string, status: string): void {
  healthJob.value = {
    job_id: jobId,
    status: status as MarketHealthJobState['status'],
    progress: 0,
    total_candidates: 0,
    total_scanned: 0,
    errors: 0,
    error: null,
    result: null,
  }
  healthOwnedJobId.value = jobId
  clearTrackingLost(jobId)
  // 页面可能在任务开跑之后才挂上（刷新过），那时上方同步面板已经把这个任务收下了。
  // 健康面板接手后要撤掉上面那一份，否则同一个任务两条进度条，数字还会互相打脸。
  if (marketJob.value?.job_id === jobId) marketJob.value = null
}

/**
 * 等待体检/修复任务结束。
 *
 * 只有体检带预算：它通常几秒到几分钟，卡住就是后端或队列有问题。
 * 一键修复是先删后下全市场，跑几小时属于正常，所以有意不传 timeoutMs。
 * 读状态失败先退避重试而不是直接放弃——中途退出会把进度条冻在最后一次读到的数字上。
 */
async function waitForHealthJob(jobId: string, timeoutMs?: number): Promise<void> {
  let state: MarketHealthJobState
  try {
    state = await pollUntil(
      async () => {
        const current = (await getMarketDataJob(jobId)) as unknown as MarketHealthJobState
        healthJob.value = current
        noteProgressSample(current)
        return current
      },
      {
        intervalMs: MARKET_JOB_POLL_INTERVAL_MS,
        timeoutMs,
        shouldContinue: () => pageActive.value,
        retryableError: marketPollRetryDelay,
        until: (current) => {
          if (current.status === 'failed') {
            throw new PollFatalError(current.error ?? '行情任务失败。')
          }
          return current.status === 'completed' || current.status === 'cancelled'
        },
      },
    )
  } catch (error) {
    noteTrackingLost(healthJob.value)
    throw error
  }
  if (state.status === 'cancelled') healthMessage.value = '行情任务已取消。'
}

/**
 * 体检报告驱动着「一键修复」——那是先删后下，所以残缺负载必须报错，不能当成「一切正常」。
 *
 * 以前这里是一句 `as unknown as`：`checks` 只要是真值（哪怕是空数组）就照单全收，
 * 于是空报告会被渲染成「六项检查都没有命中」，而字段漂移会让 healthIssues 静默变空、
 * 把修复按钮悄悄禁用。后端永远会给出全部检查项，所以非空、且每项带 key / 计数 /
 * repairable 才算一份报告。
 */
function asHealthReport(value: unknown): MarketDataHealthReport | null {
  const report = value as Partial<MarketDataHealthReport> | null
  const checks = Array.isArray(report?.checks) ? report.checks : null
  if (!checks || !checks.length) return null
  const wellFormed = checks.every(
    (check) => typeof check?.key === 'string'
      && typeof check?.repairable === 'boolean'
      && Number.isFinite(Number(check?.affected_instruments)),
  )
  return wellFormed ? (report as MarketDataHealthReport) : null
}

async function runHealthCheck(): Promise<void> {
  healthChecking.value = true
  healthMessage.value = ''
  healthRepaired.value = null
  try {
    const job = await createHealthCheck()
    beginHealthJob(job.job_id, job.status)
    await waitForHealthJob(job.job_id, INTERACTIVE_JOB_TIMEOUT_MS)
    healthReport.value = asHealthReport(healthJob.value?.result)
    if (!healthReport.value) healthMessage.value = '体检没有返回报告，请重试。'
  } catch (error) {
    healthMessage.value = error instanceof PollTimeoutError
      ? '行情体检已等待超过 15 分钟，页面停止等待；任务仍在后台运行，可稍后重新发起体检。'
      : apiMessage(error)
  } finally {
    healthChecking.value = false
  }
}

/**
 * 修复确认框必须把两个代价写在点下去之前。
 *
 * ① 它独占行情库几分钟，这期间提交的全市场研究会因为打不开库而整条失败；
 * ② 缺口大多来自长期停牌，在线源同样没有那几天，重下改不出任何东西——
 * 2026-10-16 实测一批 500 只「删 1,133,865 根、写回 1,133,865 根，体检各项数字一项没变」。
 * 以前这两条都要等用户点完、跑完才看得见，于是"点了没变化"只能靠猜。
 */
function repairConfirmText(offset: number): string {
  const from = offset > 0 ? `本轮从名单第 ${offset + 1} 只开始` : '本轮从名单最前面开始'
  return `将删除命中检查项的标的的全部历史行情，再重新下载覆盖（${from}；一批修不完会在结果里报还剩多少只）。\n\n`
    + '先知道两个代价：修复会独占行情库几分钟，同时在跑的全市场研究会因为打不开库而失败；'
    + '而缺口大多来自长期停牌，在线源同样没有那几天，重下改不出任何东西'
    + '（2026-10-16 实测一批 500 只：删 1,133,865 根、写回 1,133,865 根，体检各项数字一项没变）。\n\n'
    + '在线源已经没有数据的标的（如退市）删了就补不回来，会在结果里单独列出。确定继续？'
}

async function repairHealth(checks: string[], offset = 0): Promise<void> {
  if (!checks.length) return
  if (!window.confirm(repairConfirmText(offset))) {
    return
  }
  healthRepairing.value = true
  healthMessage.value = ''
  try {
    const job = await createHealthRepair({ checks, offset, confirm: true })
    beginHealthJob(job.job_id, job.status)
    await waitForHealthJob(job.job_id)
    healthRepaired.value = healthJob.value?.result ?? null
    await loadStoreStatus()
    await loadInstruments()
    // 修复完原来的报告已经过期：重下之后问题可能还在（在线源同样缺那段）。
    healthReport.value = null
  } catch (error) {
    healthMessage.value = apiMessage(error)
  } finally {
    healthRepairing.value = false
  }
}

function repairAllHealth(): void {
  void repairHealth(healthIssues.value.map((check) => check.key))
}

/** 下一批的起点：本轮起点 + 本轮真正修掉的只数。名单按「市场+代码」排序，所以只能这样往后推。 */
function nextRepairOffset(outcome: MarketHealthRepairOutcome | null): number {
  if (!outcome) return 0
  return (outcome.offset ?? 0) + (outcome.requested_codes ?? 0)
}

function continueHealthRepair(): void {
  const outcome = healthRepaired.value
  const checks = outcome?.checked_keys?.length
    ? outcome.checked_keys
    : healthIssues.value.map((check) => check.key)
  void repairHealth(checks, nextRepairOffset(outcome))
}

async function loadInstruments(): Promise<void> {
  if (pageUnmounted) return
  const requestId = ++instrumentsRequestId
  loading.value = true
  listError.value = ''
  try {
    const response = await fetchLocalInstruments({
      market: form.market,
      keyword: form.keyword.trim() || undefined,
      page: form.page,
      page_size: form.pageSize,
    })
    if (pageUnmounted || requestId !== instrumentsRequestId) return
    if (form.page > Math.max(1, response.meta.pages) && response.items.length === 0) {
      form.page = Math.max(1, response.meta.pages)
      await loadInstruments()
      return
    }
    instruments.value = response.items
    listMeta.value = response.meta
    const current = selected.value && response.items.find(
      (item) => item.market === selected.value?.market && item.code === selected.value?.code,
    )
    const dataBearing = response.items.find((item) => item.bars > 0 && !item.error)
    if (!current) showFullChart.value = false
    selected.value = current && current.bars > 0
      ? current
      : dataBearing ?? current ?? response.items[0] ?? null
    void loadChart(selected.value)
  } catch (error) {
    if (pageUnmounted || requestId !== instrumentsRequestId) return
    instruments.value = []
    listMeta.value = null
    selected.value = null
    void loadChart(null)
    listError.value = apiMessage(error)
  } finally {
    if (requestId === instrumentsRequestId) loading.value = false
  }
}

// 页面级持续刷新：数据仓库每 15 秒，活动任务按空闲和运行状态调整查询间隔。
// 同步进行中（syncLoading）时让路：那段时间 waitForJob 已经在盯任务状态，
// 再并发拉一遍 store 状态只会互相踩。组件卸载时 useBackgroundPoll 自停。
useBackgroundPoll(
  () => (syncLoading.value ? Promise.resolve() : loadStoreStatus()),
  { intervalMs: MARKET_STATUS_POLL_INTERVAL_MS },
)
useBackgroundPoll(() => loadActiveMarketJobs(), {
  intervalMs: () => syncLoading.value ? ACTIVE_JOB_POLL_INTERVAL_MS : IDLE_JOB_POLL_INTERVAL_MS,
  shouldRun: () => !trackingMarketJob,
})

// 图表与目录都按"最后一次请求才生效"应用响应：连点两只票时，先发的请求可能后到，
// 选中的是 A、图上画的却是 B（StrategyPoolPage 的 canApply 是同一个口径）。
let chartRequestId = 0
let instrumentsRequestId = 0

async function loadChart(instrument = selected.value): Promise<void> {
  const requestId = ++chartRequestId
  chartError.value = ''
  chart.value = null
  if (!instrument || instrument.error || !instrument.bars) {
    chartLoading.value = false
    chartError.value = instrument?.error ?? ''
    return
  }
  if (form.startDate && form.endDate && form.startDate > form.endDate) {
    chartLoading.value = false
    chartError.value = '开始日期不能晚于结束日期。'
    return
  }
  chartLoading.value = true
  try {
    const next = await fetchLocalChart({
      market: instrument.market,
      code: instrument.code,
      period: period.value,
      start_date: form.startDate || undefined,
      end_date: form.endDate || undefined,
      ...(period.value === 'daily' && !form.startDate && !form.endDate && !showFullChart.value
        ? { limit: INITIAL_DAILY_CANDLES } : {}),
    })
    if (pageUnmounted || requestId !== chartRequestId) return
    chart.value = next
  } catch (error) {
    if (pageUnmounted || requestId !== chartRequestId) return
    chartError.value = apiMessage(error)
  } finally {
    if (requestId === chartRequestId) chartLoading.value = false
  }
}

async function selectInstrument(instrument: LocalInstrument): Promise<void> {
  if (selected.value?.market !== instrument.market || selected.value.code !== instrument.code) {
    showFullChart.value = false
  }
  selected.value = instrument
  await loadChart(instrument)
}

async function setPeriod(next: MarketChartPeriod): Promise<void> {
  if (period.value === next) return
  showFullChart.value = false
  period.value = next
  await loadChart()
}

function loadFullChart(): void {
  showFullChart.value = true
  void loadChart()
}

function toggleMa(key: string): void {
  maKeys.value = maKeys.value.includes(key)
    ? maKeys.value.filter((current) => current !== key)
    : [...maKeys.value, key]
}

async function changePage(next: number): Promise<void> {
  if (!listMeta.value || next < 1 || next > listMeta.value.pages || next === form.page) return
  form.page = next
  await loadInstruments()
}

function formatPrice(value: number | null): string {
  return formatNumber(value)
}

onMounted(() => {
  void loadInstruments()
  void loadActiveMarketJobs()
  void loadStoreStatus()
})

function instrumentLabel(type: LocalInstrument['instrument_type']): string {
  return { stock: '股票' }[type]
}
</script>

<template>
  <div class="screen-page market-data-page" data-testid="market-data-page">
    <AppTopbar />

    <main class="content-shell">
      <PageIntro
        eyebrow="LOCAL MARKET DATA / POSTGRESQL"
        title="本地行情"
        copy="行情由本机 PostgreSQL 保存，可在本页面一键同步最新日线。"
        note-label="数据边界"
        guide-key="market-data"
      >
        <strong>本地 PostgreSQL</strong>
        <small>同步结果直接写入本机数据库，图表、筛选和回测读取同一份数据</small>
      </PageIntro>

      <div v-if="message" class="notice error" role="alert" data-testid="market-data-message">{{ message }}</div>
      <div v-if="syncNotice" class="notice" data-testid="market-sync-notice">{{ syncNotice }}</div>

      <section class="panel market-store-panel" data-testid="market-store-panel">
        <div class="panel-heading"><div><span class="section-kicker">00 / DATA STORE</span><h2>行情数据仓库</h2></div><span class="required-hint">{{ syncLabel || 'PostgreSQL' }}</span></div>
        <div class="store-status-grid" data-testid="market-store-status">
          <span>标的 {{ storeStatus?.instrument_count ?? 0 }}</span>
          <span>K线 {{ storeStatus?.bar_count ?? 0 }}</span>
          <span>区间 {{ storeStatus?.data_start ?? '—' }} → {{ storeStatus?.data_end ?? '—' }}</span>
        </div>
        <div class="store-meta" data-testid="market-store-meta">
          <span>数据库 {{ storeStatus?.database_path ?? '—' }}</span>
          <span data-testid="market-last-online-sync">最近在线更新 {{ formatChinaTimestamp(storeStatus?.last_online_sync_at) }}</span>
          <span data-testid="market-calendar-meta">最近交易日历 {{ storeStatus?.market_calendar_latest_date ?? '—' }} · {{ storeStatus?.market_calendar_source ?? '未获取' }}<template v-if="storeStatus?.market_calendar_updated_at"> · 表更新于 {{ formatChinaTimestamp(storeStatus.market_calendar_updated_at) }}</template></span>
          <span v-if="calendarBehindBarsText" class="scope-warning" data-testid="market-calendar-behind">{{ calendarBehindBarsText }}</span>
          <span v-if="storeStatus?.last_auto_sync_check_date">自动同步最近判定「不缺数据」 {{ storeStatus.last_auto_sync_check_date }} · 截至交易日 {{ storeStatus.last_auto_sync_check_session ?? '—' }}（真补了数据的日子不更新这里）</span>
          <span v-if="benchmarkMetaText" data-testid="market-benchmark-meta">{{ benchmarkMetaText }}</span>
          <span v-if="benchmarkSyncText" :class="{ 'scope-warning': benchmarkSyncFailed }" data-testid="market-benchmark-sync">{{ benchmarkSyncText }}</span>
          <span v-if="benchmarkBehindText" class="scope-warning" data-testid="market-benchmark-behind">{{ benchmarkBehindText }}</span>
          <span v-if="marketCapMetaText" data-testid="market-cap-meta">{{ marketCapMetaText }}</span>
        </div>
        <div class="market-sync-form">
          <div class="scope-config" data-testid="market-sync-scope">
            <div><label for="market-sync-universe">同步市场</label><select id="market-sync-universe" v-model="form.syncUniverse" data-testid="market-sync-universe"><option value="all">沪深全部</option><option value="sh">仅上海</option><option value="sz">仅深圳</option></select></div>
            <div class="scope-options"><span>证券类型</span><label v-for="option in INSTRUMENT_TYPE_OPTIONS" :key="option.key"><input type="checkbox" :data-testid="`market-sync-type-${option.key}`" :checked="form.syncInstrumentTypes.includes(option.key)" @change="toggleInstrumentType(option.key)">{{ option.label }}</label></div>
            <div class="scope-options"><span>板块</span><label v-for="option in BOARD_OPTIONS" :key="option.key"><input type="checkbox" :data-testid="`market-sync-board-${option.key}`" :checked="form.syncBoards.includes(option.key)" @change="toggleBoard(option.key)">{{ option.label }}</label></div>
            <div class="scope-options" data-testid="market-sync-force-row"><span>重复下载</span><label><input id="market-sync-force" v-model="form.syncForce" data-testid="market-sync-force" type="checkbox" :disabled="syncLoading">强制重新下载本交易日</label></div>
            <small class="scope-helper" data-testid="market-sync-helper">板块未勾选表示不限制；类型和板块同时选择时取交集。在线同步下载不复权日线（raw）；除权跳空由指标计算时按分红送转事件校正，成交价始终是真实价。<b>同步行情</b>按每只标的自己的覆盖决定拉哪段：库里没有这只标的就从 2015-01-01 全量下载；已有行情就补到最新交易日，并把它最近 10 天一起重下用作对照——逐值比过没变就不写库，也不会因此重算指标，只有上游改写了近期数据才会覆盖。已经拉到本交易日收盘的那几只当天不再问一次；同一范围在同一个交易日里第二次点「同步行情」会直接回「本地已覆盖 X 收盘，无需下载」，什么都不下载（要重下就勾「强制重新下载」，怀疑上游改写了近期数据时也用它）。<b>重下全部历史</b>整段下载并替换成功取得的已收盘日线，保留未下载到的历史，可用于修正已有区间。</small>
          </div>
          <div class="market-sync-actions">
            <button class="primary-button" data-testid="market-sync-online" type="button" :disabled="syncLoading" @click="syncOnlineData">同步行情</button>
            <button class="secondary-button" data-testid="market-online-refresh" type="button" :disabled="syncLoading" @click="refreshOnlineData">{{ syncLoading ? '重下中…' : '重下全部历史' }}</button>
            <button class="secondary-button" data-testid="market-cap-backfill" type="button" :disabled="syncLoading" @click="syncMarketCapHistory">补全历史市值</button>
          </div>
          <div v-if="marketJob" class="sync-progress" data-testid="market-data-progress">
          <div class="sync-progress-heading"><span>{{ marketJobTitle }}</span><div class="sync-progress-actions"><button v-if="marketJob.status === 'queued' || marketJob.status === 'running'" class="text-button" data-testid="market-sync-cancel" type="button" :disabled="marketJob.cancel_requested || marketJob.phase === 'cancelling'" @click="cancelActiveMarketJob(marketJob.job_id)">{{ marketJob.cancel_requested || marketJob.phase === 'cancelling' ? '取消中…' : '取消任务' }}</button><strong>{{ Math.round(marketJob.progress * 100) }}%</strong></div></div>
          <div class="progress-track sync-progress-track" :class="{ indeterminate: marketProgressIndeterminate(marketJob) }"><span :style="{ width: `${Math.round(marketJob.progress * 100)}%` }"></span></div>
          <div class="sync-progress-stats"><span>{{ marketProgressSummary(marketJob) }}</span><span>worker <strong>{{ progressWorkerCount(marketJob) }}</strong></span><span :class="{ negative: marketJob.errors > 0 }">错误 <strong>{{ marketJob.errors }}</strong></span></div>
          <p v-if="trackingLostText(marketJob.job_id)" class="scope-warning" data-testid="market-sync-stalled">{{ trackingLostText(marketJob.job_id) }}</p>
          <div v-if="isLiveMarketJob(marketJob)" class="sync-stage-status" data-testid="market-sync-stage"><strong>{{ progressPhaseText(marketJob) || '任务进行中' }}</strong><span>{{ progressStageNote(marketJob) }}</span></div>
          <div v-if="currentSyncDetail(marketJob)" class="sync-current-instrument" data-testid="market-sync-current">
            <div class="sync-current-heading"><span>{{ currentSyncDetailLabel(marketJob) }}</span><strong>{{ currentSyncInstrumentText(marketJob) }}</strong><span>{{ currentSyncStatusText(marketJob) }}</span></div>
            <div class="sync-current-meta"><span>同步区间 <strong>{{ currentSyncRangeText(marketJob) }}</strong></span><span v-if="currentSyncBarCount(marketJob) !== null">{{ currentSyncBarCount(marketJob) }} 根日线</span><span v-if="currentSyncRetry(marketJob) > 0">重试 {{ currentSyncRetry(marketJob) }} 次</span><span v-if="currentSyncWorkerText(marketJob)">{{ currentSyncWorkerText(marketJob) }}</span></div>
          </div>
          <div v-if="marketJob.result" class="sync-result-stats">
            <span v-if="marketJob.result.execution_mode === 'process_pool_staging'">执行模式 {{ marketJob.result.worker_count ?? 0 }} 进程分片</span>
            <span v-if="marketJob.result.staged_rows !== undefined">暂存 {{ marketJob.result.staged_rows }} 根</span>
            <span v-if="marketJob.result.merged_rows !== undefined">合并 {{ marketJob.result.merged_rows }} 根</span>
            <span>证券列表 {{ marketJob.result.listed_instruments ?? marketJob.result.total_candidates ?? marketJob.result.total_targets ?? 0 }}</span><span>新增标的 {{ marketJob.result.new_instruments ?? 0 }}</span><span>更新标的 {{ marketJob.result.updated_files ?? marketJob.result.completed ?? 0 }}</span><span>写入 K 线 {{ marketJob.result.written_bars ?? marketJob.result.rows ?? 0 }}</span><span>无变化 {{ marketJob.result.unchanged_files ?? marketJob.result.skipped ?? 0 }}</span><span v-if="marketJob.result.actual_start || marketJob.result.actual_end">实际覆盖 {{ marketJob.result.actual_start ?? '—' }} → {{ marketJob.result.actual_end ?? '—' }}</span><span v-if="marketJob.result.skipped_current" :title="`本交易日（${marketJob.result.covered_session ?? '—'}）已经有已收盘日线的标的，一只请求都没发`">已覆盖本交易日 {{ marketJob.result.skipped_current }} 只</span>
            <span v-if="catalogCountsText">分类 {{ catalogCountsText }}</span>
            <span :class="{ negative: (marketJob.result.errors ?? 0) > 0 }">失败 {{ marketJob.result.errors ?? 0 }}</span>
          </div>
        </div>
        </div>
      </section>

      <section class="panel market-health-panel" data-testid="market-health-panel">
        <div class="panel-heading">
          <div><span class="section-kicker">01 / HEALTH CHECK</span><h2>行情健康检查</h2></div>
          <span class="required-hint">{{ healthChecking ? '检查中…' : healthSummary ? `${healthSummary.bad} / ${healthSummary.total} 项有问题` : '只读体检' }}</span>
        </div>
        <div class="market-sync-actions">
          <button class="primary-button" data-testid="market-health-check" type="button" :disabled="healthChecking || healthRepairing" @click="runHealthCheck">{{ healthChecking ? '检查中…' : '开始检查' }}</button>
          <button class="secondary-button" data-testid="market-health-repair" type="button" :disabled="healthChecking || healthRepairing || !healthIssues.length" @click="repairAllHealth">{{ healthRepairing ? '修复中…' : healthIssues.length ? `一键修复 ${healthIssues.length} 项` : '一键修复' }}</button>
        </div>
        <small class="scope-helper">检查项：行情缺口、连续缺失段、价格结构错误、异常跳变、零成交日、数据陈旧。只出报告不改数据；「一键修复」是删掉命中标的的全部历史再全量重下覆盖。</small>

        <div v-if="healthSummary" class="store-status-grid" data-testid="market-health-summary">
          <span>标的 {{ healthSummary.instruments }}</span>
          <span>交易日 {{ healthSummary.days }}</span>
          <span>耗时 {{ (healthReport?.duration_seconds ?? 0).toFixed(1) }} 秒</span>
        </div>

        <div v-if="healthChecking || isLiveMarketJob(healthJob)" class="sync-progress" data-testid="market-health-progress">
          <div class="sync-progress-heading"><span>{{ healthJobTitle }}</span><div class="sync-progress-actions"><button class="text-button" data-testid="market-health-cancel" type="button" :disabled="!healthJob || healthJob.cancel_requested" @click="cancelActiveMarketJob(healthJob?.job_id ?? '')">{{ healthJob?.cancel_requested ? '取消中…' : '取消任务' }}</button><strong>本阶段 {{ Math.round((healthJob?.progress ?? 0) * 100) }}%</strong></div></div>
          <div class="progress-track sync-progress-track" :class="{ indeterminate: marketProgressIndeterminate(healthJob) }"><span :style="{ width: `${Math.round((healthJob?.progress ?? 0) * 100)}%` }"></span></div>
          <div v-if="healthJob" class="sync-progress-stats"><span>{{ marketProgressSummary(healthJob) }}</span><span>worker <strong>{{ progressWorkerCount(healthJob) }}</strong></span><span :class="{ negative: healthJob.errors > 0 }">错误 <strong>{{ healthJob.errors }}</strong></span></div>
          <p v-if="trackingLostText(healthJob?.job_id)" class="scope-warning" data-testid="market-health-stalled">{{ trackingLostText(healthJob?.job_id) }}</p>
          <div v-if="healthJob" class="sync-stage-status" data-testid="market-health-stage"><strong>{{ progressPhaseText(healthJob) || '正在扫描行情库（只读，不改数据）…' }}</strong><span>{{ progressStageNote(healthJob) }}</span></div>
          <div v-if="currentSyncDetail(healthJob)" class="sync-current-instrument" data-testid="market-health-current">
            <div class="sync-current-heading"><span>{{ currentSyncDetailLabel(healthJob) }}</span><strong>{{ currentSyncInstrumentText(healthJob) }}</strong><span>{{ currentSyncStatusText(healthJob) }}</span></div>
            <div class="sync-current-meta"><span>同步区间 <strong>{{ currentSyncRangeText(healthJob) }}</strong></span><span v-if="currentSyncWorkerText(healthJob)">{{ currentSyncWorkerText(healthJob) }}</span></div>
          </div>
        </div>

        <div v-if="healthRepaired" class="store-meta" data-testid="market-health-repair-result">
          <span>删除 {{ healthRepaired.deleted_bars ?? 0 }} 根</span>
          <span>重写 {{ healthRepaired.written_bars ?? 0 }} 根</span>
          <span :class="{ negative: (healthRepaired.errors ?? 0) > 0 }">失败 {{ healthRepaired.errors ?? 0 }}</span>
          <span v-if="healthRepaired.remaining" data-testid="market-health-remaining">名单共 {{ healthRepaired.flagged_total ?? 0 }} 只，本轮修的是第 {{ (healthRepaired.offset ?? 0) + 1 }} ~ {{ (healthRepaired.offset ?? 0) + (healthRepaired.requested_codes ?? 0) }} 只，还剩 {{ healthRepaired.remaining }} 只没轮到</span>
          <span v-else-if="healthRepaired.requested_codes">本轮 {{ healthRepaired.requested_codes }} 只都已重下（名单共 {{ healthRepaired.flagged_total ?? healthRepaired.requested_codes }} 只）</span>
          <span v-if="repairNoChangeText(healthRepaired)" class="scope-warning" data-testid="market-health-no-change">{{ repairNoChangeText(healthRepaired) }}</span>
          <span v-if="healthRepaired.message">{{ healthRepaired.message }}</span>
          <span v-if="healthRepaired.empty_after_repair?.length" class="negative" data-testid="market-health-empty-codes">重下后仍无数据 {{ healthRepaired.empty_after_repair.join('、') }}</span>
          <button v-if="healthRepaired.remaining" class="secondary-button" data-testid="market-health-repair-next" type="button" :disabled="healthChecking || healthRepairing" @click="continueHealthRepair">从第 {{ nextRepairOffset(healthRepaired) + 1 }} 只继续修 {{ Math.min(healthRepaired.remaining, healthRepaired.requested_codes ?? 0) }} 只</button>
        </div>

        <div v-if="!healthReport" class="inline-empty" data-testid="market-health-empty">{{ healthChecking ? '正在扫描行情库，全库约 600 万行时需要十秒左右…' : '还没有检查结果，点「开始检查」跑一次只读体检。' }}</div>
        <div v-else class="table-wrap">
          <table data-testid="market-health-table">
            <caption class="sr-only">行情健康检查结果</caption>
            <thead>
              <tr>
                <th>检查项</th>
                <th>状态</th>
                <th>影响标的</th>
                <th>次数</th>
                <th>证据示例</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="check in healthReport.checks" :key="check.key" :data-testid="`market-health-row-${check.key}`">
                <td>{{ check.label }}<TermHint v-if="check.key === 'gap'" term="dataGap" /><TermHint v-else-if="check.key === 'price_jump'" term="priceJump" /><TermHint v-else-if="check.key === 'stale'" term="staleBars" /><TermHint v-else-if="check.key === 'missing_action'" term="missingAction" /></td>
                <td :class="{ negative: check.severity === 'error', positive: check.severity === 'ok' }">{{ severityText(check.severity) }}</td>
                <td>{{ check.affected_instruments }}</td>
                <td>{{ check.occurrences }}</td>
                <td class="health-evidence">
                  <span v-if="!check.examples.length">—</span>
                  <span v-for="example in check.examples.slice(0, 2)" :key="`${example.market}-${example.code}-${example.trade_date}`" class="health-evidence-line">{{ example.code }}<template v-if="example.name"> {{ example.name }}</template> · {{ example.detail }}</span>
                </td>
                <td><button v-if="check.repairable && check.affected_instruments > 0" class="text-button" :data-testid="`market-health-fix-${check.key}`" type="button" :disabled="healthRepairing" @click="repairHealth([check.key])">修复</button><span v-else>—</span></td>
              </tr>
            </tbody>
          </table>
        </div>
        <small v-if="healthReport && !healthIssues.length" class="scope-helper" data-testid="market-health-clean">六项检查都没有命中，行情库当前看不出洞。</small>
        <small v-if="healthMessage" class="scope-warning" data-testid="market-health-message">{{ healthMessage }}</small>
      </section>

      <div class="market-data-grid">
        <section class="panel local-instruments-panel" data-testid="local-instruments">
          <div class="panel-heading"><div><span class="section-kicker">02 / INSTRUMENTS</span><h2>本地品种</h2></div><span class="required-hint">{{ listMeta?.total ?? 0 }} 个标的</span></div>
          <form class="market-filter-form" @submit.prevent="form.page = 1; loadInstruments()">
            <div class="compact-fields">
              <div><label for="market-scope">市场</label><select id="market-scope" v-model="form.market" data-testid="market-scope"><option value="all">沪深全部品种</option><option value="SH">仅上海</option><option value="SZ">仅深圳</option></select></div>
              <div><label for="market-keyword">搜索标的</label><input id="market-keyword" v-model="form.keyword" data-testid="market-keyword" type="search" placeholder="代码或名称"></div>
            </div>
            <button class="secondary-button" data-testid="market-refresh" type="submit" :disabled="loading">{{ loading ? '读取中…' : '刷新本地列表' }}</button>
          </form>

          <div v-if="!instruments.length" class="inline-empty" data-testid="market-instruments-empty">{{ loading ? '正在读取本地行情…' : listError || (form.keyword.trim() || form.market !== 'all' ? '没有符合条件的标的。' : '数据库中暂无行情，请先在上方同步在线数据。') }}</div>
          <div v-else class="local-instrument-list">
            <button v-for="instrument in instruments" :key="`${instrument.market}-${instrument.code}`" class="local-instrument" :class="{ selected: selected?.market === instrument.market && selected?.code === instrument.code }" :data-testid="`instrument-${instrument.market}-${instrument.code}`" type="button" @click="selectInstrument(instrument)">
              <span class="instrument-topline"><span class="instrument-identity"><strong>{{ instrument.code }}</strong><span class="instrument-name">{{ instrument.name || '—' }}</span></span><span class="market-pill" :class="instrument.market.toLowerCase()">{{ instrument.market }}</span></span>
              <span class="instrument-meta"><span>{{ instrumentLabel(instrument.instrument_type) }} · {{ instrument.bars ? `${instrument.bars} 根` : instrument.error ?? '无数据' }}</span><span>{{ instrument.last_close === null ? '—' : `¥${formatPrice(instrument.last_close)}` }}</span></span>
              <span class="instrument-range">{{ instrument.data_start ?? '—' }} → {{ instrument.data_end ?? '—' }}</span>
            </button>
          </div>
          <div v-if="listMeta && listMeta.pages > 1" class="pagination" data-testid="market-pagination"><button type="button" :disabled="form.page <= 1" @click="changePage(form.page - 1)">上一页</button><span>{{ form.page }} / {{ listMeta.pages }}</span><button type="button" :disabled="form.page >= listMeta.pages" @click="changePage(form.page + 1)">下一页</button></div>
        </section>

        <section class="panel market-chart-panel" data-testid="market-chart-panel">
          <div class="panel-heading"><div><span class="section-kicker">03 / CHART</span><h2>{{ selectedTitle }}</h2></div><span v-if="chart" class="required-hint">{{ chart.data_start }} → {{ chart.data_end }}</span></div>
          <template v-if="selected">
            <a class="table-link" :href="`/instrument-lab?market=${selected.market}&code=${encodeURIComponent(selected.code)}`">在标的检验台打开</a>
            <div class="chart-toolbar">
              <div class="period-switch" role="group" aria-label="K线周期"><button v-for="item in [{ key: 'daily', label: '日线' }, { key: 'monthly', label: '月线' }, { key: 'yearly', label: '年线' }]" :key="item.key" :class="{ active: period === item.key }" :data-testid="`chart-period-${item.key}`" type="button" @click="setPeriod(item.key as MarketChartPeriod)">{{ item.label }}</button></div>
              <div class="chart-date-range"><label for="market-chart-start">开始</label><input id="market-chart-start" v-model="form.startDate" data-testid="market-chart-start" type="date"><label for="market-chart-end">结束</label><input id="market-chart-end" v-model="form.endDate" data-testid="market-chart-end" type="date"><button class="secondary-button" data-testid="market-chart-refresh" type="button" :disabled="chartLoading" @click="loadChart()">刷新</button></div>
            </div>
            <div class="indicator-switches"><span>显示：</span><label v-for="option in MA_OPTIONS" :key="option.key"><input :data-testid="`toggle-${option.key}`" type="checkbox" :checked="maKeys.includes(option.key)" @change="toggleMa(option.key)">{{ option.label }}</label><label><input v-model="showRsi" data-testid="toggle-rsi" type="checkbox">RSI14</label><label><input v-model="showMacd" data-testid="toggle-macd" type="checkbox">MACD</label></div>
            <div v-if="chartLoading" class="chart-loading" data-testid="market-chart-loading">正在生成图表…</div>
            <MarketCandlestickChart v-else-if="chart" :candles="chart.candles" :ma-keys="maKeys" :formula-panels="chart.formula_panels ?? []" :period="period" :show-macd="showMacd" :show-rsi="showRsi" />
            <div v-else class="market-chart-empty" data-testid="market-chart-empty">{{ chartError || '暂无该品种在所选区间内的行情数据。' }}</div>
            <button v-if="chartHasMore" type="button" class="text-button" data-testid="market-chart-full-history" @click="loadFullChart">加载全部日线</button>
            <div v-if="chart" class="chart-data-summary" data-testid="market-chart-summary"><span>本地日线 {{ chart.total_daily_bars }} 根</span><span>当前 {{ chart.bars }} 根{{ period === 'daily' ? '日' : period === 'monthly' ? '月' : '年' }}线</span><span>可用区间 {{ chart.available_data_start }} → {{ chart.available_data_end }}</span></div>
          </template>
          <div v-else class="market-chart-empty" data-testid="market-chart-empty">请选择品种生成 K 线图。</div>
        </section>
      </div>
    </main>
  </div>
</template>
