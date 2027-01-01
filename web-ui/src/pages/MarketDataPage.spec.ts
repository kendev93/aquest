import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { LocalMarketChart } from '../types'
import * as marketApi from '../api/marketData'
import MarketDataPage from './MarketDataPage.vue'
import { ApiError } from '../api/client'
import { chart, instruments, setupMarketDataMocks } from './MarketDataPage.testSupport'

vi.mock('../api/marketData', async () => {
  const actual = await vi.importActual<typeof import('../api/marketData')>('../api/marketData')
  return {
    ...actual,
    cancelMarketDataJob: vi.fn(),
    fetchLocalInstruments: vi.fn(),
    fetchLocalChart: vi.fn(),
    fetchStoreStatus: vi.fn(),
    fetchActiveMarketDataJobs: vi.fn(),
    createOnlineSync: vi.fn(),
    createOnlineRefresh: vi.fn(),
    createMarketCapBackfill: vi.fn(),
    createHealthCheck: vi.fn(),
    createHealthRepair: vi.fn(),
    getMarketDataJob: vi.fn(),
  }
})

describe('MarketDataPage', () => {
  let mountedWrappers: ReturnType<typeof mount>[] = []

  function mountPage() {
    const wrapper = mount(MarketDataPage)
    mountedWrappers.push(wrapper)
    return wrapper
  }

  beforeEach(() => {
    mountedWrappers = []
    setupMarketDataMocks()
  })

  afterEach(() => {
    mountedWrappers.forEach((wrapper) => wrapper.unmount())
    mountedWrappers = []
  })

  it('drops a stale chart response when another instrument was picked afterwards', async () => {
    // 连点两只票时，先发的请求可能后到。旧实现拿到响应就无条件写 chart：选中的是
    // SZ 000001，图上画的却是 SH 600000，而且没有任何提示。
    const shChart: LocalMarketChart = { ...chart }
    const szChart: LocalMarketChart = { ...chart, market: 'SZ', code: '000001', total_daily_bars: 280 }
    let releaseStale: ((value: LocalMarketChart) => void) | undefined
    vi.mocked(marketApi.fetchLocalChart).mockImplementation((params) =>
      params.code === '600000'
        ? new Promise<LocalMarketChart>((resolve) => { releaseStale = resolve })
        : Promise.resolve(szChart),
    )

    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="instrument-SH-600000"]').trigger('click')
    await wrapper.get('[data-testid="instrument-SZ-000001"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="market-chart-summary"]').text()).toContain('280 根')

    expect(wrapper.get('a[href^="/instrument-lab"]').attributes('href'))
      .toBe('/instrument-lab?market=SZ&code=000001')

    // 迟到的旧响应必须被丢弃，而不是把图表改回上一只票。
    releaseStale?.(shChart)
    await flushPromises()

    expect(wrapper.get('[data-testid="market-chart-summary"]').text()).toContain('280 根')
    expect(wrapper.get('[data-testid="market-chart-summary"]').text()).not.toContain('300 根')
  })

  it('lists local instruments and loads daily, monthly, and yearly charts', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="local-instruments"]').text()).toContain('600000')
    expect(wrapper.get('[data-testid="local-instruments"]').text()).toContain('浦发银行')
    await wrapper.get('[data-testid="instrument-SH-600000"]').trigger('click')
    await flushPromises()

    expect(marketApi.fetchLocalChart).toHaveBeenCalledWith(expect.objectContaining({ market: 'SH', code: '600000', period: 'daily' }))
    expect(wrapper.get('[data-testid="market-candlestick-chart"]')).toBeTruthy()
    expect(wrapper.get('[data-testid="market-chart-summary"]').text()).toContain('2024-12-31')

    await wrapper.get('[data-testid="chart-period-monthly"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="chart-period-yearly"]').trigger('click')
    await flushPromises()

    expect(marketApi.fetchLocalChart).toHaveBeenLastCalledWith(expect.objectContaining({ period: 'yearly' }))
    expect(wrapper.get('[data-testid="market-chart-panel"]').text()).toContain('MA5')
  })

  it('shows the stored trading calendar and the latest automatic session check', async () => {
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 18,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-09-30',
      last_online_sync_at: '2026-10-02T00:16:41+08:00',
      market_calendar_latest_date: '2026-09-30',
      market_calendar_source: 'eastmoney_sse_composite',
      last_auto_sync_check_date: '2026-10-02',
      last_auto_sync_check_session: '2026-09-30',
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-store-meta"]').text()).toContain(
      '最近交易日历 2026-09-30 · eastmoney_sse_composite',
    )
    expect(wrapper.get('[data-testid="market-store-meta"]').text()).toContain(
      '自动同步最近判定「不缺数据」 2026-10-02 · 截至交易日 2026-09-30',
    )
  })

  it('shows the simulation benchmark coverage and the last sync outcome', async () => {
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 18,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-11-27',
      last_online_sync_at: '2026-11-27T18:20:00+08:00',
      benchmark: {
        symbol: '510300',
        label: '沪深300ETF 510300 · 前复权',
        rows: 2871,
        start: '2015-01-05',
        end: '2026-11-27',
        fetched_at: '2026-11-27T18:20:00+08:00',
        last_sync: {
          status: 'ok',
          bars: 2871,
          finished_at: '2026-11-27T18:20:00+08:00',
        },
      },
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-benchmark-meta"]').text()).toContain(
      '最新 2026-11-27 · 2871 根',
    )
    expect(wrapper.get('[data-testid="market-benchmark-sync"]').text()).toContain(
      '最近一次基准同步：写入 2871 根',
    )
    expect(wrapper.find('[data-testid="market-benchmark-behind"]').exists()).toBe(false)
  })

  it('shows historical market cap coverage and runs the backfill job', async () => {
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 18,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-12-30',
      last_online_sync_at: '2026-12-30T18:20:00+08:00',
      market_cap: {
        start: '2018-01-02',
        end: '2026-12-30',
        last_sync: { status: 'ok', trade_date: '2026-12-30', rows: 5585 },
      },
    })
    vi.mocked(marketApi.createMarketCapBackfill).mockResolvedValue({
      job_id: 'cap-1',
      status: 'queued',
    })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'cap-1',
      description: '历史市值回补',
      status: 'completed',
      progress: 1,
      total_candidates: 3,
      total_scanned: 3,
      errors: 0,
      error: null,
      result: { rows: 5585, dates_fetched: 2, dates_skipped: 1, errors: 0 },
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-cap-meta"]').text()).toContain(
      '历史市值覆盖 2018-01-02 → 2026-12-30',
    )

    await wrapper.get('[data-testid="market-cap-backfill"]').trigger('click')
    await flushPromises()

    expect(marketApi.createMarketCapBackfill).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="market-data-message"]').text()).toContain(
      '历史市值回补完成：写入 2 个交易日 / 5585 行，跳过 1 个已有交易日',
    )
  })

  it('marks a failed benchmark sync and a stale benchmark on the market page', async () => {
    // 上游断连时基准停在旧日期，失败提示必须常驻；只写任务结果的话下一次成功就看不见了。
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 18,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-11-27',
      last_online_sync_at: '2026-11-27T18:20:00+08:00',
      benchmark: {
        symbol: '510300',
        label: '沪深300ETF 510300 · 前复权',
        rows: 2860,
        start: '2015-01-05',
        end: '2026-11-20',
        fetched_at: '2026-11-20T18:20:00+08:00',
        last_sync: {
          status: 'failed',
          message: '基准行情刷新失败，模拟盘曲线暂不显示对比',
          finished_at: '2026-11-27T18:20:00+08:00',
        },
      },
    })

    const wrapper = mountPage()
    await flushPromises()

    const sync = wrapper.get('[data-testid="market-benchmark-sync"]')
    expect(sync.text()).toContain('最近一次基准同步失败')
    expect(sync.text()).toContain('基准行情刷新失败')
    expect(sync.classes()).toContain('scope-warning')
    expect(wrapper.get('[data-testid="market-benchmark-behind"]').text()).toContain(
      '落后行情 2026-11-27',
    )
  })

  it('shows the persisted trading-calendar session used by automatic sync', async () => {
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 1,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-09-30',
      last_online_sync_at: '2026-10-02T00:16:41+08:00',
      market_calendar_latest_date: '2026-09-30',
      market_calendar_source: 'eastmoney_sse_composite',
      last_auto_sync_check_date: '2026-10-02',
      last_auto_sync_check_session: '2026-09-30',
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-store-meta"]').text()).toContain(
      '最近交易日历 2026-09-30 · eastmoney_sse_composite',
    )
    expect(wrapper.get('[data-testid="market-store-meta"]').text()).toContain(
      '自动同步最近判定「不缺数据」 2026-10-02 · 截至交易日 2026-09-30',
    )
    // 日历没落后于行情时不提示，免得制造噪声。
    expect(wrapper.find('[data-testid="market-calendar-behind"]').exists()).toBe(false)
  })

  it('renders the store dates in China time and explains a calendar behind the bars', async () => {
    // 面板上那几个日期来自两条路径、两套钟：在线同步写的是带 +08:00 的时间戳，
    // 日历表的时间列是 UTC-naive（容器时区 UTC），而日历只在自动同步收盘后被写。
    // 不格式化、不解释，看着就是"日期错了"。
    vi.mocked(marketApi.fetchStoreStatus).mockResolvedValueOnce({
      database_path: '/data/market/aquest-primary',
      schema_version: 1,
      instrument_count: 2,
      bar_count: 580,
      data_start: '2020-01-01',
      data_end: '2026-10-13',
      last_online_sync_at: '2026-10-13T22:24:43.660850+08:00',
      market_calendar_latest_date: '2026-10-09',
      market_calendar_source: 'eastmoney_sse_composite',
      market_calendar_updated_at: '2026-10-13 13:46:43.407910',
      last_auto_sync_check_date: '2026-10-10',
      last_auto_sync_check_session: '2026-10-09',
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-last-online-sync"]').text())
      .toBe('最近在线更新 2026-10-13 22:24:43')
    expect(wrapper.get('[data-testid="market-calendar-meta"]').text())
      .toContain('表更新于 2026-10-13 21:46:43')
    expect(wrapper.get('[data-testid="market-calendar-behind"]').text())
      .toContain('交易日历停在 2026-10-09，行情已到 2026-10-13')
  })

  it('selects a data-bearing instrument when the first catalog item has no bars', async () => {
    vi.mocked(marketApi.fetchLocalInstruments).mockResolvedValueOnce({
      items: [
        { market: 'SH', code: '600001', name: '邯郸钢铁', instrument_type: 'stock', bars: 0, data_start: null, data_end: null, last_close: null, error: '没有可用日线数据' },
        instruments[0],
      ],
      meta: { total: 2, page: 1, page_size: 50, pages: 1 },
    })

    const wrapper = mountPage()
    await flushPromises()

    expect(marketApi.fetchLocalChart).toHaveBeenCalledWith(expect.objectContaining({ market: 'SH', code: '600000' }))
    expect(wrapper.get('[data-testid="market-chart-panel"]').text()).toContain('600000')
    expect(wrapper.find('[data-testid="market-data-message"]').exists()).toBe(false)
  })

  it('shows a user-facing error when the local directory cannot be read', async () => {
    vi.mocked(marketApi.fetchLocalInstruments).mockRejectedValueOnce(new ApiError('本地行情数据无效', 422))
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-instruments-empty"]').text()).toContain('本地行情数据无效')
    expect(wrapper.get('[data-testid="market-chart-empty"]').text()).toContain('请选择品种')
  })

  it('says nothing was downloaded when the backend already covered this session', async () => {
    // 后端的回答是「不用下载」：没有 job_id，也就不该有进度面板、不该轮询任务。
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({
      job_id: null,
      status: 'skipped',
      skipped: true,
      session: '2026-10-22',
      synced_at: '2026-10-22T18:40:00+08:00',
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="market-sync-notice"]').text())
      .toContain('本地已覆盖 2026-10-22 收盘')
    expect(wrapper.find('[data-testid="market-data-progress"]').exists()).toBe(false)
    expect(marketApi.getMarketDataJob).not.toHaveBeenCalled()
    // 提示不是错误：不能借用红色告警条，否则"什么都没做"看着像失败了。
    expect(wrapper.find('[data-testid="market-data-message"]').exists()).toBe(false)
  })

  it('only bypasses the already-covered check when the user asks to force it', async () => {
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'sync-force', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'sync-force', status: 'completed', progress: 1, total_candidates: 1,
      total_scanned: 1, errors: 0, error: null, result: { source: 'online', written_bars: 1 },
    })
    const wrapper = mountPage()
    await flushPromises()

    // 默认不强制——同一次点击第二次按下去就该被闸门挡回来。
    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()
    expect(marketApi.createOnlineSync).toHaveBeenLastCalledWith({
      universe: 'all',
      instrument_types: ['stock'],
      force: false,
    })

    await wrapper.get('[data-testid="market-sync-force"]').setValue(true)
    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()
    expect(marketApi.createOnlineSync).toHaveBeenLastCalledWith({
      universe: 'all',
      instrument_types: ['stock'],
      force: true,
    })
  })

  it('uses one-click sync to update online data without importing local files', async () => {
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'sync-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'sync-1', status: 'completed', progress: 1, total_candidates: 1,
      total_scanned: 1, errors: 0, error: null, result: {
        source: 'online',
        updated_files: 1,
        written_bars: 1,
        listed_instruments: 4, filtered_instruments: 2,
        new_instruments: 3, existing_instruments: 1,
      },
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()

    expect(marketApi.createOnlineSync).toHaveBeenCalledWith({
      universe: 'all',
      instrument_types: ['stock'],
      force: false,
    })
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).not.toContain('文件导入')
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('更新标的 1')
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('写入 K 线 1')
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('证券列表 4')
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('新增标的 3')
  })

  it('keeps the upstream data source out of the sync UI', async () => {
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'online-2', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'online-2', status: 'completed', progress: 1, total_candidates: 0,
      total_scanned: 0, errors: 0, error: null, result: { source: 'online', provider: 'eastmoney' },
      metadata: { provider: 'eastmoney', history_source: 'eastmoney' },
    })
    const wrapper = mountPage()
    await flushPromises()

    // 行情源属于内部实现细节，界面不暴露：进度面板和仓储元信息里都不该出现
    // provider / 接口名（"East Money"、"eastmoney" 等）。
    expect(wrapper.text()).not.toContain('East Money')
    expect(wrapper.text()).not.toContain('eastmoney')

    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()

    const progress = wrapper.get('[data-testid="market-data-progress"]').text()
    expect(progress).not.toContain('eastmoney')
    expect(progress).not.toContain('East Money')
    expect(progress).not.toContain('数据源')
    expect(marketApi.createOnlineSync).toHaveBeenCalledWith(
      expect.not.objectContaining({ provider: expect.anything() }),
    )
  })

  it('sends the selected instrument types and boards with the merged sync', async () => {
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'online-3', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'online-3', status: 'completed', progress: 1, total_candidates: 2,
      total_scanned: 2, errors: 0, error: null, result: { source: 'online', provider: 'eastmoney', written_bars: 1200 },
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-sync-board-main"]').setValue(true)
    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()

    // 类型和板块必须一起带上：以前回填硬编码只发股票，勾了 ETF 也补不到。
    // 两个入口合成一个之后，这条约束落在同步上，不能再退回去。
    expect(marketApi.createOnlineSync).toHaveBeenCalledWith({
      universe: 'all',
      instrument_types: ['stock'],
      boards: ['main'],
      force: false,
    })
  })

  it('offers one sync action plus the full-history re-download, and stops claiming an 800-bar window', async () => {
    // 「拉最近 800 根」是从没人消费的 bars 字段脑补出来的描述：区间只由标的自己的覆盖
    // 决定——库里没有就从 2015-01-01 全量下，已有就补到今天并回看 10 天做逐值对照。
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-testid="market-online-backfill"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="market-sync-online"]').text()).toBe('同步行情')
    expect(wrapper.get('[data-testid="market-online-refresh"]').text()).toBe('重下全部历史')
    const helper = wrapper.get('[data-testid="market-sync-helper"]').text()
    expect(helper).not.toContain('800')
    expect(helper).toContain('从 2015-01-01 全量下载')
    expect(helper).toContain('最近 10 天')
  })

  it('refreshes the selected scope from scratch after an explicit confirmation', async () => {
    vi.mocked(marketApi.createOnlineRefresh).mockResolvedValue({ job_id: 'refresh-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'refresh-1', status: 'completed', progress: 1, total_candidates: 2,
      total_scanned: 2, errors: 0, error: null, result: {
        source: 'online', written_bars: 1200, errors: 1,
      },
    })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-sync-board-main"]').setValue(true)
    await wrapper.get('[data-testid="market-online-refresh"]').trigger('click')
    await flushPromises()

    expect(marketApi.createOnlineRefresh).toHaveBeenCalledWith({
      universe: 'all',
      instrument_types: ['stock'],
      boards: ['main'],
      confirm: true,
    })
    const message = wrapper.get('[data-testid="market-data-message"]').text()
    expect(message).toContain('写入 1200 根')
    expect(message).toContain('下载失败 1 个，未下载到的历史已保留')
    confirmSpy.mockRestore()
  })

  it('does not refresh anything when the confirmation is dismissed', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-online-refresh"]').trigger('click')
    await flushPromises()

    expect(marketApi.createOnlineRefresh).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
  })

  it('shows the current synchronized instrument and date range', async () => {
    vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'online-1', status: 'queued' })
    let polls = 0
    vi.mocked(marketApi.getMarketDataJob).mockImplementation(async () => {
      polls += 1
      return {
        job_id: 'online-1', status: polls === 1 ? 'running' : 'completed',
        progress: polls === 1 ? 0.42 : 1, total_candidates: 17525,
        total_scanned: polls === 1 ? 7350 : 17525, errors: 0, error: null,
        metadata: {
          current_instrument: { market: 'SH', code: '600000', name: '浦发银行' },
          current_status: 'fetching',
          range_label: '最新 800 根日线',
        },
        result: polls === 1 ? null : { source: 'online', updated_files: 1, written_bars: 800 },
      }
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="market-sync-current"]').text()).toContain('SH 600000 · 浦发银行')
    expect(wrapper.get('[data-testid="market-sync-current"]').text()).toContain('最新 800 根日线')
  })

  it('restores active market-data jobs and allows cancelling one', async () => {
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValueOnce([{
      job_id: 'active-1',
      description: '历史全量回填',
      status: 'running',
      progress: 0.42,
      total_candidates: 5219,
      total_scanned: 2190,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'online_bars',
      metadata: {
        provider: 'eastmoney',
        current_instrument: { market: 'SZ', code: '000001', name: '平安银行' },
        range_label: '正在读取完整日线…',
      },
      result: null,
    }]).mockResolvedValueOnce([])
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      job_id: 'active-1',
      description: '历史全量回填',
      status: 'cancelled',
      progress: 0.42,
      total_candidates: 5219,
      total_scanned: 2190,
      errors: 0,
      error: '行情同步已取消',
      worker_count: 8,
      phase: 'cancelled',
      cancel_requested: true,
      result: null,
    })
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('42%')
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('SZ 000001 · 平安银行')
    expect(wrapper.find('[data-testid="market-active-jobs"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="market-data-progress"] .progress-track')).toHaveLength(1)

    await wrapper.get('[data-testid="market-sync-cancel"]').trigger('click')
    await flushPromises()

    expect(marketApi.cancelMarketDataJob).toHaveBeenCalledWith('active-1')
    expect(wrapper.get('[data-testid="market-data-message"]').text()).toContain('已取消')
  })

  it('does not show a store-open error while an active sync job is running', async () => {
    vi.mocked(marketApi.fetchStoreStatus).mockRejectedValueOnce(
      new ApiError('行情数据库无法打开，请检查文件权限或数据库完整性', 503),
    )
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValueOnce([{
      job_id: 'active-store-write',
      description: '历史全量回填',
      status: 'running',
      progress: 0.1,
      total_candidates: 10,
      total_scanned: 1,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'online_bars',
      metadata: { provider: 'eastmoney' },
      result: null,
    }])

    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.find('[data-testid="market-data-message"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('10%')
    expect(wrapper.find('[data-testid="market-active-jobs"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('loads the catalog immediately and refreshes it after a restored job completes', async () => {
    // 挂载时有任务在跑，onMounted 的守卫会跳过首屏目录加载；任务结束那一次后台刷新必须
    // 补上，否则品种列表和 K 线一直空白，直到用户手动再点一次同步或刷新浏览器。
    vi.useFakeTimers()
    try {
      vi.mocked(marketApi.fetchActiveMarketDataJobs)
        .mockResolvedValueOnce([{
          job_id: 'active-catalog',
          description: '历史全量回填',
          status: 'running',
          progress: 0.4,
          total_candidates: 10,
          total_scanned: 4,
          errors: 0,
          error: null,
          worker_count: 8,
          phase: 'online_bars',
          metadata: { provider: 'eastmoney' },
          result: null,
        }])
        .mockResolvedValue([])
      vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
        job_id: 'active-catalog',
        status: 'completed',
        progress: 1,
        total_candidates: 10,
        total_scanned: 10,
        errors: 0,
        error: null,
        result: { source: 'online', updated_files: 1, written_bars: 1 },
      })

      mountPage()
      await flushPromises()
      expect(marketApi.fetchLocalInstruments).toHaveBeenCalledTimes(1)

      await vi.advanceTimersByTimeAsync(5000)
      await flushPromises()

      expect(marketApi.fetchLocalInstruments).toHaveBeenCalledTimes(2)
    } finally {
      vi.clearAllTimers()
      vi.useRealTimers()
    }
  })

  it('shows staged download and merge progress in the single progress panel', async () => {
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValueOnce([{
      job_id: 'staged-1',
      description: '行情同步',
      status: 'running',
      progress: 0.75,
      total_candidates: 8,
      total_scanned: 3,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'merging',
      metadata: {
        execution_mode: 'process_pool_staging',
        merged_workers: 0,
        total_workers: 8,
        staged_rows: 52123,
        merged_rows: 0,
      },
      result: null,
    }])

    const wrapper = mountPage()
    await flushPromises()

    const progress = wrapper.get('[data-testid="market-data-progress"]')
    expect(progress.text()).toContain('正在合并 52,123 根日线…')
    expect(progress.findAll('.progress-track')).toHaveLength(1)
    expect(wrapper.find('[data-testid="market-active-jobs"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('names the indicator precompute stage instead of leaving the merge label up', async () => {
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValueOnce([{
      job_id: 'precompute-1',
      description: '行情同步',
      status: 'running',
      progress: 0.25,
      total_candidates: 5227,
      total_scanned: 1200,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'precomputing',
      metadata: {
        execution_mode: 'process_pool_staging',
        precompute_done: 1200,
        precompute_total: 5227,
      },
      result: null,
    }])

    const wrapper = mountPage()
    await flushPromises()

    const progress = wrapper.get('[data-testid="market-data-progress"]')
    expect(progress.text()).toContain('正在重算指标缓存…')
    expect(progress.text()).toContain('已重算 1200 / 5227 只')
    wrapper.unmount()
  })

  it('shows the security-list discovery stage while the sync is waiting', async () => {
    vi.useFakeTimers()
    try {
      vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'waiting-1', status: 'queued' })
      let polls = 0
      vi.mocked(marketApi.getMarketDataJob).mockImplementation(async () => {
        polls += 1
        return {
          job_id: 'waiting-1',
          status: polls === 1 ? 'running' : 'completed',
          progress: polls === 1 ? 0 : 1,
          total_candidates: polls === 1 ? 0 : 17525,
          total_scanned: polls === 1 ? 0 : 17525,
          errors: 0,
          error: null,
          phase: 'instrument_discovery',
          metadata: {
            current_status: 'fetching',
            range_label: '正在刷新沪深完整证券列表…',
          },
          result: polls === 1 ? null : { source: 'online', updated_files: 1, written_bars: 800 },
        }
      })
      const wrapper = mountPage()
      await flushPromises()

      const click = wrapper.get('[data-testid="market-sync-online"]').trigger('click')
      await flushPromises()

      expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('正在刷新证券列表')
      expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('等待在线证券列表返回')

      await vi.advanceTimersByTimeAsync(500)
      await flushPromises()
      await click
    } finally {
      vi.clearAllTimers()
      vi.useRealTimers()
    }
  })

  it('keeps polling a slow market-data job without a fixed attempt timeout', async () => {
    vi.useFakeTimers()
    let cleanup: () => void = () => {}
    try {
      vi.mocked(marketApi.createOnlineSync).mockResolvedValue({ job_id: 'slow-1', status: 'queued' })
      let polls = 0
      vi.mocked(marketApi.getMarketDataJob).mockImplementation(async (jobId) => {
        polls += 1
        return {
          job_id: jobId,
          status: polls <= 601 ? 'running' : 'completed',
          progress: polls <= 601 ? 0.5 : 1,
          total_candidates: 1703,
          total_scanned: 850,
          errors: 0,
          error: null,
          result: polls <= 601 ? null : { source: 'online', updated_files: 1703, written_bars: 1000 },
        }
      })
      const wrapper = mountPage()
      cleanup = () => wrapper.unmount()
      await flushPromises()

      await wrapper.get('[data-testid="market-sync-online"]').trigger('click')
      for (let attempt = 0; attempt < 602; attempt += 1) {
        await vi.advanceTimersByTimeAsync(500)
        await flushPromises()
      }

      expect(polls).toBeGreaterThan(600)
      expect(wrapper.get('[data-testid="market-data-progress"]').text()).not.toContain('行情同步超时')
    } finally {
      cleanup()
      vi.clearAllTimers()
      vi.useRealTimers()
    }
    // 600+ 次 fake timer 迭代在覆盖率插桩下会明显变慢，单独放宽超时。
  }, 20_000)

  it('discovers an automatic sync started after the page has loaded and shows progress', async () => {
    vi.useFakeTimers()
    try {
      vi.mocked(marketApi.fetchStoreStatus)
        .mockResolvedValueOnce({
          database_path: '/data/market/aquest-primary',
          schema_version: 5,
          instrument_count: 2,
          bar_count: 580,
          data_start: '2020-01-01',
          data_end: '2024-12-31',
          last_online_sync_at: null,
          auto_sync_enabled: true,
          auto_sync_job_id: null,
          auto_sync_interval_seconds: 900,
        })
        .mockResolvedValue({
          database_path: '/data/market/aquest-primary',
          schema_version: 5,
          instrument_count: 2,
          bar_count: 580,
          data_start: '2020-01-01',
          data_end: '2024-12-31',
          last_online_sync_at: null,
          auto_sync_enabled: true,
          auto_sync_job_id: 'auto-1',
          auto_sync_interval_seconds: 900,
        })
      let polls = 0
      vi.mocked(marketApi.getMarketDataJob).mockImplementation(async (jobId) => {
        polls += 1
        return {
          job_id: jobId,
          status: polls === 1 ? 'running' : 'completed',
          progress: polls === 1 ? 0.42 : 1,
          total_candidates: 1703,
          total_scanned: polls === 1 ? 716 : 1703,
          errors: 0,
          error: null,
          result: polls === 1 ? null : { source: 'online', updated_files: 100, written_bars: 100 },
        }
      })
      const wrapper = mountPage()
      await flushPromises()

      await vi.advanceTimersByTimeAsync(15000)
      await flushPromises()

      expect(marketApi.getMarketDataJob).toHaveBeenCalledWith('auto-1')
      expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('42%')

      await vi.advanceTimersByTimeAsync(500)
      await flushPromises()

      expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('100%')
      expect(wrapper.get('[data-testid="market-data-progress"]').text()).toContain('最近一次任务')
    } finally {
      vi.clearAllTimers()
      vi.useRealTimers()
    }
  })

  it('does not fetch instruments after an unmounted page finishes loading its status', async () => {
    let release: (value: Awaited<ReturnType<typeof marketApi.fetchStoreStatus>>) => void = () => {}
    vi.mocked(marketApi.fetchStoreStatus).mockImplementationOnce(() => new Promise((resolve) => { release = resolve }))
    const wrapper = mountPage()
    await flushPromises()
    wrapper.unmount()
    release({ database_path: '/data/market/aquest-primary', schema_version: 1, instrument_count: 0, bar_count: 0, data_start: null, data_end: null, last_online_sync_at: null })
    await flushPromises()
    expect(marketApi.fetchLocalInstruments).toHaveBeenCalledTimes(1)
  })

  it('toggles sync scope, MA overlays, and paginates the instrument list', async () => {
    vi.mocked(marketApi.fetchLocalInstruments).mockResolvedValue({
      items: instruments,
      meta: { total: 4, page: 1, page_size: 2, pages: 2 },
    })
    const wrapper = mountPage()
    await flushPromises()

    // 证券类型默认勾选「股票」；可以取消再勾回。
    const syncType = wrapper.get<HTMLInputElement>('[data-testid="market-sync-type-stock"]')
    expect(syncType.element.checked).toBe(true)
    await syncType.setValue(false)
    expect(wrapper.get<HTMLInputElement>('[data-testid="market-sync-type-stock"]').element.checked).toBe(false)
    await syncType.setValue(true)
    expect(wrapper.get<HTMLInputElement>('[data-testid="market-sync-type-stock"]').element.checked).toBe(true)

    const ma5 = wrapper.get<HTMLInputElement>('[data-testid="toggle-ma5"]')
    expect(ma5.element.checked).toBe(true)
    await ma5.setValue(false)
    expect(wrapper.get<HTMLInputElement>('[data-testid="toggle-ma5"]').element.checked).toBe(false)

    const pagination = wrapper.get('[data-testid="market-pagination"]')
    expect(pagination.text()).toContain('1 / 2')
    await pagination.findAll('button')[1].trigger('click')
    await flushPromises()

    expect(marketApi.fetchLocalInstruments).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }))
  })

  it('offers only A-share stocks and boards, with nothing greyed out', async () => {
    const wrapper = mountPage()
    await flushPromises()

    // 只做 A 股：指数/ETF/债券/B股这些选项根本不再渲染，而不是置灰。
    for (const gone of ['index', 'fund', 'bond']) {
      expect(wrapper.find(`[data-testid="market-sync-type-${gone}"]`).exists()).toBe(false)
    }
    expect(wrapper.find('[data-testid="market-sync-board-b_share"]').exists()).toBe(false)
    // 在线同步的范围选项全部可用，没有需要置灰的项。
    expect(wrapper.get<HTMLInputElement>('[data-testid="market-sync-type-stock"]').element.disabled).toBe(false)
    expect(wrapper.get<HTMLInputElement>('[data-testid="market-sync-board-main"]').element.disabled).toBe(false)
  })

  it('filters the catalog and pages through it', async () => {
    vi.mocked(marketApi.fetchLocalInstruments).mockResolvedValue({
      items: instruments,
      meta: { total: 4, page: 1, page_size: 2, pages: 2 },
    })
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-scope"]').setValue('SH')
    await wrapper.get('[data-testid="market-keyword"]').setValue('600')
    await wrapper.get('form.market-filter-form').trigger('submit')
    await flushPromises()

    expect(marketApi.fetchLocalInstruments).toHaveBeenLastCalledWith(expect.objectContaining({
      market: 'SH', keyword: '600', page: 1,
    }))

    const pageButtons = wrapper.findAll('[data-testid="market-pagination"] button')
    expect(pageButtons).toHaveLength(2)
    await pageButtons[1].trigger('click')
    await flushPromises()
    expect(marketApi.fetchLocalInstruments).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }))
    expect(wrapper.get('[data-testid="market-pagination"]').text()).toContain('2 / 2')
  })

  it('keeps the chart empty when a prior request resolves after a search with no matches', async () => {
    const wrapper = mountPage()
    await flushPromises()
    let release: (value: Awaited<ReturnType<typeof marketApi.fetchLocalChart>>) => void = () => {}
    vi.mocked(marketApi.fetchLocalChart).mockImplementationOnce(() => new Promise((resolve) => { release = resolve }))
    await wrapper.get('[data-testid="instrument-SH-600000"]').trigger('click')
    vi.mocked(marketApi.fetchLocalInstruments).mockResolvedValueOnce({
      items: [], meta: { total: 0, page: 1, page_size: 50, pages: 0 },
    })
    await wrapper.get('[data-testid="market-keyword"]').setValue('没有这个标的')
    await wrapper.get('form.market-filter-form').trigger('submit')
    await flushPromises()

    const priorChart = await vi.mocked(marketApi.fetchLocalChart).mock.results[0].value
    release(priorChart)
    await flushPromises()
    expect(wrapper.get('[data-testid="market-instruments-empty"]').text()).toContain('没有符合条件')
    expect(wrapper.find('[data-testid="market-chart-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="market-candlestick-chart"]').exists()).toBe(false)
  })

  it('requests a limited initial chart and opens full history on demand', async () => {
    const initialChart = await marketApi.fetchLocalChart({ market: 'SH', code: '600000' })
    vi.mocked(marketApi.fetchLocalChart).mockClear()
    vi.mocked(marketApi.fetchLocalChart).mockResolvedValueOnce({
      ...initialChart, total_daily_bars: 2000, bars: 1000,
    })
    const wrapper = mountPage()
    await flushPromises()
    expect(marketApi.fetchLocalChart).toHaveBeenLastCalledWith(expect.objectContaining({ limit: 1000 }))
    await wrapper.get('[data-testid="market-chart-full-history"]').trigger('click')
    await flushPromises()
    const last = vi.mocked(marketApi.fetchLocalChart).mock.lastCall?.[0]
    expect(last?.limit).toBeUndefined()
  })

  it('reloads a chart with an explicit date range and indicator switches', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[data-testid="instrument-SH-600000"]').trigger('click')
    await flushPromises()

    vi.mocked(marketApi.fetchLocalChart).mockClear()
    await wrapper.get('[data-testid="market-chart-start"]').setValue('2024-12-01')
    await wrapper.get('[data-testid="market-chart-end"]').setValue('2024-12-31')
    await wrapper.get('[data-testid="market-chart-refresh"]').trigger('click')
    await flushPromises()

    expect(marketApi.fetchLocalChart).toHaveBeenCalledWith(expect.objectContaining({
      start_date: '2024-12-01', end_date: '2024-12-31',
    }))

    await wrapper.get('[data-testid="toggle-ma5"]').setValue(false)
    await wrapper.get('[data-testid="toggle-ma20"]').setValue(true)
    await wrapper.get('[data-testid="toggle-rsi"]').setValue(false)
    await wrapper.get('[data-testid="toggle-macd"]').setValue(false)

    expect(wrapper.get('[data-testid="market-candlestick-chart"]').text()).not.toContain('RSI')
  })
})
