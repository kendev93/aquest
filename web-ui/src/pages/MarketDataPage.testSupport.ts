import { vi } from 'vitest'

import * as marketApi from '../api/marketData'
import type { LocalInstrument, LocalMarketChart } from '../types'

export const instruments: LocalInstrument[] = [
  { market: 'SH', code: '600000', name: '浦发银行', instrument_type: 'stock', bars: 300, data_start: '2020-01-01', data_end: '2024-12-31', last_close: 12.5, error: null },
  { market: 'SZ', code: '000001', name: '平安银行', instrument_type: 'stock', bars: 280, data_start: '2020-01-01', data_end: '2024-12-31', last_close: 10.2, error: null },
]

export const chart: LocalMarketChart = {
  market: 'SH', code: '600000', period: 'daily', total_daily_bars: 300, bars: 3,
  available_data_start: '2020-01-01', available_data_end: '2024-12-31', data_start: '2024-12-27', data_end: '2024-12-31',
  candles: [
    { date: '2024-12-27', open: 10, high: 12, low: 9, close: 11, volume: 100, amount: 1100, ma: { ma5: null, ma10: null, ma20: null, ma60: null }, rsi14: null, macd: null, macd_signal: null, macd_histogram: null },
    { date: '2024-12-30', open: 11, high: 13, low: 10, close: 12, volume: 120, amount: 1440, ma: { ma5: null, ma10: null, ma20: null, ma60: null }, rsi14: null, macd: null, macd_signal: null, macd_histogram: null },
    { date: '2024-12-31', open: 12, high: 14, low: 11, close: 13, volume: 140, amount: 1820, ma: { ma5: 11.5, ma10: null, ma20: null, ma60: null }, rsi14: 68, macd: 0.5, macd_signal: 0.4, macd_histogram: 0.1 },
  ],
}

/** 页面挂载前的默认接口桩：每个测试文件在 beforeEach 中调用。 */
export function setupMarketDataMocks(): void {
  vi.clearAllMocks()
  vi.mocked(marketApi.fetchLocalInstruments).mockResolvedValue({
    items: instruments,
    meta: { total: 2, page: 1, page_size: 50, pages: 1 },
  })
  vi.mocked(marketApi.fetchLocalChart).mockResolvedValue(chart)
  vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([])
  vi.mocked(marketApi.cancelMarketDataJob).mockResolvedValue({
    job_id: 'active-1',
    status: 'cancelling',
    cancel_requested: true,
  })
  vi.mocked(marketApi.fetchStoreStatus).mockResolvedValue({
    database_path: '/data/market/aquest-primary',
    schema_version: 1,
    instrument_count: 2,
    bar_count: 580,
    data_start: '2020-01-01',
    data_end: '2024-12-31',
    last_online_sync_at: null,
  })
}

export function healthReport(): Record<string, unknown> {
  return {
    generated_at: '2024-03-01T00:00:00',
    instrument_count: 2,
    bar_count: 157,
    calendar_days: 60,
    data_start: '2024-01-01',
    data_end: '2024-02-29',
    duration_seconds: 9.8,
    checks: [
      {
        key: 'gap',
        label: '行情缺口',
        description: '标的在自己首末日期之间本该有日线却没有的交易日。',
        severity: 'error',
        affected_instruments: 1,
        occurrences: 3,
        repairable: true,
        examples: [
          {
            market: 'SZ',
            code: '000001',
            name: '平安银行',
            trade_date: '2024-01-10',
            detail: '共缺 3 个交易日，分 2 段（最早缺失 2024-01-10）',
          },
        ],
      },
      {
        key: 'ohlc',
        label: '价格结构错误',
        description: '最高价低于最低价或价格不为正数。',
        severity: 'ok',
        affected_instruments: 0,
        occurrences: 0,
        repairable: true,
        examples: [],
      },
    ],
  }
}

export function healthJobState(result: Record<string, unknown>) {
  return {
    job_id: 'health-1',
    status: 'completed' as const,
    progress: 1,
    total_candidates: 1,
    total_scanned: 1,
    errors: 0,
    error: null,
    result,
  }
}
