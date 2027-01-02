import { describe, expect, it } from 'vitest'
import { ref } from 'vue'

import type { DataStoreStatus, MarketSyncJobState } from '../types'
import { useMarketDataProgress } from './useMarketDataProgress'

function setup(status: unknown = null) {
  const marketJob = ref<MarketSyncJobState | null>(null)
  const syncLoading = ref(false)
  const syncLabel = ref('')
  const storeStatus = ref<DataStoreStatus | null>(status as DataStoreStatus | null)
  return { ...useMarketDataProgress({ marketJob, syncLoading, syncLabel, storeStatus }), storeStatus, marketJob }
}

describe('useMarketDataProgress benchmark summaries', () => {
  it('formats benchmark coverage metadata for single and multiple series', () => {
    const single = setup({
      data_end: '2027-01-03',
      benchmark: { label: '沪深300', rows: 12, end: '2027-01-02' },
    })
    expect(single.benchmarkMetaText.value).toBe('沪深300：最新 2027-01-02 · 12 根')
    expect(single.benchmarkBehindText.value).toBe('基准最新只到 2027-01-02，落后行情 2027-01-03')

    single.storeStatus.value = {
      data_end: '2027-01-03',
      benchmark: { label: '沪深300', rows: 12 },
    } as unknown as DataStoreStatus
    expect(single.benchmarkMetaText.value).toBe('沪深300：最新 — · 12 根')

    single.storeStatus.value = {
      data_end: '2027-01-03',
      benchmark: {
        label: '基准',
        rows: 20,
        end: '2027-01-03',
        series: [
          { label: '沪深300', rows: 0 },
          { label: '纳指', rows: 10, end: '2027-01-02' },
        ],
      },
    } as unknown as DataStoreStatus
    expect(single.benchmarkMetaText.value).toBe('沪深300：尚未同步；纳指：最新 2027-01-02 · 10 根')
    expect(single.benchmarkBehindText.value).toBe('纳指 基准最新只到 2027-01-02，落后行情 2027-01-03')

    single.storeStatus.value = null
    expect(single.benchmarkMetaText.value).toBe('')
    expect(single.benchmarkBehindText.value).toBe('')
  })

  it('summarises failed, skipped and completed benchmark sync states', () => {
    const { storeStatus, benchmarkSyncFailed, benchmarkSyncText } = setup()

    storeStatus.value = {
      benchmark: {
        last_sync: { status: 'failed', message: '数据源不可用' },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncFailed.value).toBe(true)
    expect(benchmarkSyncText.value).toBe('最近一次基准同步失败：数据源不可用')

    storeStatus.value = {
      benchmark: {
        last_sync: {
          status: 'ok',
          finished_at: '2027-01-02T16:00:00+00:00',
          series: { a: { status: 'failed', label: '纳指', message: '超时' } },
        },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncFailed.value).toBe(true)
    expect(benchmarkSyncText.value).toContain('最近一次基准同步失败')
    expect(benchmarkSyncText.value).toContain('纳指：超时')

    storeStatus.value = {
      benchmark: {
        last_sync: {
          status: 'failed',
          finished_at: '2027-01-02T16:00:00+00:00',
          series: { a: { status: 'failed', label: '纳指' } },
        },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toContain('纳指：原因未记录')

    storeStatus.value = {
      benchmark: {
        last_sync: { status: 'skipped', series: {} },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncFailed.value).toBe(false)
    expect(benchmarkSyncText.value).toBe('最近一次基准同步跳过：当前行情源不支持')

    storeStatus.value = {
      benchmark: {
        last_sync: { status: 'ok', series: { a: { label: '沪深300', bars: 5, symbol: '510300' } } },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toBe('最近一次基准同步：写入 5 根')

    storeStatus.value = {
      benchmark: {
        last_sync: {
          status: 'ok',
          series: {
            a: { label: '沪深300', bars: 5, symbol: '510300' },
            b: { label: '纳指', symbol: '159941' },
          },
        },
      },
    } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toBe('最近一次基准同步：写入 5 根（510300）、已刷新（159941）')

    storeStatus.value = { benchmark: { last_sync: { status: 'ok', bars: 12, series: {} } } } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toBe('最近一次基准同步：写入 12 根')

    storeStatus.value = { benchmark: { last_sync: { status: 'ok', series: {} } } } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toBe('最近一次基准同步：已刷新')

    storeStatus.value = { benchmark: {} } as unknown as DataStoreStatus
    expect(benchmarkSyncText.value).toBe('')
    expect(benchmarkSyncFailed.value).toBe(false)
  })

  it('explains a trading calendar lagging behind the latest quotes', () => {
    const { storeStatus, calendarBehindBarsText } = setup({
      data_end: '2027-01-03',
      market_calendar_latest_date: '2026-12-31',
    })
    expect(calendarBehindBarsText.value).toContain('交易日历停在 2026-12-31')
    expect(calendarBehindBarsText.value).toContain('行情已到 2027-01-03')

    storeStatus.value = {
      data_end: '2027-01-03',
      market_calendar_latest_date: '2027-01-03',
    } as unknown as DataStoreStatus
    expect(calendarBehindBarsText.value).toBe('')
  })
})
