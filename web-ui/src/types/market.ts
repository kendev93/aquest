/** market 相关的前端类型。 */

import type { InstrumentBoard, InstrumentType, MarketChartPeriod, JobStatus } from './common'


export interface JobState {
  job_id: string
  status: JobStatus
  phase?: string | null
  cancel_requested?: boolean
  progress: number
  total_candidates: number
  total_scanned: number
  total_signals: number
  errors: number
  skipped: number
  error: string | null
  worker_count?: number | null
}


export interface ActiveJobState {
  job_id: string
  description: string
  status: 'queued' | 'running'
  progress: number
  total_candidates: number
  total_scanned: number
  total_signals?: number
  errors: number
  skipped?: number
  error: string | null
  result?: unknown | null
  worker_count?: number | null
  phase?: string | null
  metadata?: Record<string, unknown>
  cancel_requested?: boolean
  operation?: 'discovery' | 'refinement' | 'replay'
}


export interface MarketSyncResult {
  /** 日线来源：在线同步 online/online_discovery（历史行可能仍带 local 标记）。 */
  source?: 'online' | 'online_discovery' | 'local'
  /** 后端返回的字符串；历史记录里可能是已移除的 'tdx'。 */
  provider?: string
  status?: 'skipped'
  reason?: string
  updated_files?: number
  unchanged_files?: number
  total_candidates?: number
  processed?: number
  listed_instruments?: number
  filtered_instruments?: number
  new_instruments?: number
  existing_instruments?: number
  target_source?: string
  written_bars?: number
  errors?: number
  failure_reasons?: Record<string, number>
  history_sources?: Record<string, number>
  execution_mode?: string
  worker_count?: number
  staged_rows?: number
  merged_rows?: number
  /** 这一轮按哪个交易日裁剪下载计划；判不出今天是不是交易日时为 null。 */
  covered_session?: string | null
  /** 因为「本交易日已经有已收盘日线」而一只请求都没发的标的数。 */
  skipped_current?: number
  stage_files?: string[]
  download_seconds?: number
  merge_seconds?: number
  cleanup_seconds?: number
  rate_limit_events?: number
  rate_limit_backoffs?: number
  operation?: string
  success?: boolean
  range_preset?: string
  requested_start?: string | null
  requested_end?: string | null
  actual_start?: string | null
  actual_end?: string | null
  total_targets?: number
  planned_jobs?: number
  completed?: number
  skipped?: number
  failed?: number
  rows?: number
  catalog_counts?: Record<string, number>
  /** 以下是「删除并重下全部历史」专用的键：先删后下，同步/补齐都不会返回。 */
  deleted_bars?: number
  refreshed_instruments?: number
  /** 删除后重新下载却拿不到数据的标的（退市等），后端最多回传 20 个。 */
  empty_after_refresh?: string[]
  range_start?: string | null
  range_end?: string | null
  /** 历史市值回补结果：抓取/跳过的交易日数与失败日期。 */
  dates_total?: number
  dates_skipped?: number
  dates_fetched?: number
  failed_dates?: string[]
}


export interface MarketSyncJobState {
  job_id: string
  description?: string
  status: JobStatus
  progress: number
  total_candidates: number
  total_scanned: number
  errors: number
  error: string | null
  worker_count?: number | null
  phase?: string | null
  metadata?: Record<string, unknown>
  cancel_requested?: boolean
  result: MarketSyncResult | null
}


/** 模拟盘对比基准（510300 / 159941 前复权）单只标的的同步结果。 */
export interface MarketBenchmarkSeriesSyncResult {
  symbol: string
  label: string
  status: 'ok' | 'failed' | 'skipped'
  bars?: number
  message?: string
}


/** 模拟盘对比基准的最近一次同步结果。 */
export interface MarketBenchmarkSyncResult {
  status: 'ok' | 'failed' | 'skipped'
  message?: string
  bars?: number
  finished_at?: string
  series?: Record<string, MarketBenchmarkSeriesSyncResult>
}


/** 单只模拟盘对比基准在本地行情库里的覆盖。 */
export interface MarketBenchmarkSeriesStatus {
  symbol: string
  label: string
  rows: number
  start: string | null
  end: string | null
  fetched_at: string | null
}


/** 基准在本地行情库里的覆盖与最近一次同步结果。 */
export interface MarketBenchmarkStatus {
  symbol: string
  label: string
  rows: number
  start: string | null
  end: string | null
  fetched_at: string | null
  last_sync: MarketBenchmarkSyncResult | null
  /** 全部基准的逐项覆盖；旧响应没有该字段时退回顶层主基准字段。 */
  series?: MarketBenchmarkSeriesStatus[]
}


/** 按日历史市值表的覆盖范围与最近一次同步结果。 */
export interface MarketCapStatus {
  start: string | null
  end: string | null
  last_sync?: {
    status?: string
    trade_date?: string | null
    rows?: number
    message?: string
    updated_at?: string
  } | null
}


export interface DataStoreStatus {
  database_path: string
  schema_version: number
  instrument_count: number
  bar_count: number
  data_start: string | null
  data_end: string | null
  last_online_sync_at: string | null
  last_online_provider?: string | null
  last_online_provider_version?: string | null
  market_calendar_latest_date?: string | null
  market_calendar_source?: string | null
  market_calendar_updated_at?: string | null
  last_auto_sync_check_date?: string | null
  last_auto_sync_check_session?: string | null
  auto_sync_job_id?: string | null
  auto_sync_enabled?: boolean
  auto_sync_interval_seconds?: number | null
  market_data_source?: 'aquest' | string
  market_data_read_only?: boolean
  market_data_write_target?: 'aquest' | string
  market_sync_lock?: Record<string, unknown> | null
  /** 模拟盘对比基准：最新日期与最近一次同步结果，失败时页面上要能看见。 */
  benchmark?: MarketBenchmarkStatus | null
  /** 按日历史市值：覆盖起止日期与最近一次同步结果。 */
  market_cap?: MarketCapStatus | null
}


export type LocalMarketScope = 'all' | 'SH' | 'SZ'


export interface LocalInstrument {
  market: 'SH' | 'SZ'
  code: string
  name?: string | null
  instrument_type: InstrumentType
  board?: InstrumentBoard
  provider?: string | null
  bars: number
  data_start: string | null
  data_end: string | null
  last_close: number | null
  error: string | null
}


export interface LocalInstrumentMeta {
  total: number
  page: number
  page_size: number
  pages: number
}


/** 画在 K 线上的买卖点（回测成交）。 */
export interface ChartMarker {
  date: string
  side: 'buy' | 'sell'
}


export interface MarketCandle {
  date: string
  open: number | null
  high: number | null
  low: number | null
  close: number | null
  volume: number | null
  amount: number | null
  ma: Record<string, number | null>
  rsi14: number | null
  macd: number | null
  macd_signal: number | null
  macd_histogram: number | null
}


export interface MarketFormulaPanelValue {
  id: string
  display_name: string
  values: Array<number | null>
  latest: number | null
}


export interface MarketFormulaPanel {
  id: string
  display_name: string
  dates: string[]
  values: MarketFormulaPanelValue[]
}


export interface LocalMarketChart {
  market: 'SH' | 'SZ'
  code: string
  period: MarketChartPeriod
  total_daily_bars: number
  bars: number
  available_data_start: string
  available_data_end: string
  data_start: string
  data_end: string
  candles: MarketCandle[]
  formula_panels?: MarketFormulaPanel[]
}


/** 一项健康检查的汇总：有多少标的命中、一共多少次、以及可以点开核对的示例。 */
export interface MarketHealthCheck {
  key: string
  label: string
  description: string
  severity: 'ok' | 'warn' | 'error'
  affected_instruments: number
  occurrences: number
  repairable: boolean
  examples: MarketHealthExample[]
}


export interface MarketHealthExample {
  market: string
  code: string
  name: string | null
  trade_date: string | null
  detail: string
}


/** 体检报告。所有下游结论都建立在「行情没洞」上，这份报告就是把那个前提显式化。 */
export interface MarketDataHealthReport {
  generated_at: string
  instrument_count: number
  bar_count: number
  calendar_days: number
  data_start: string | null
  data_end: string | null
  duration_seconds: number
  checks: MarketHealthCheck[]
}


/** 修复结果。修复是「先删后下」，所以必须把删了没补回来的标的点出来。 */
export interface MarketHealthRepairOutcome {
  checked_keys?: string[]
  requested_codes?: number
  truncated?: boolean
  /** 本轮从名单第几只开始（0 起）与名单总数，用来讲清「还有多少只没轮到」。 */
  offset?: number
  flagged_total?: number
  remaining?: number
  deleted_bars?: number
  written_bars?: number
  errors?: number
  failure_reasons?: Record<string, number>
  empty_after_repair?: string[]
  message?: string
}


export interface MarketHealthJobState extends Omit<MarketSyncJobState, 'result'> {
  result:
    | (MarketSyncResult & Partial<MarketDataHealthReport> & MarketHealthRepairOutcome)
    | null
}
