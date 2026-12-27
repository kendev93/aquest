import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as marketApi from '../api/marketData'
import MarketDataPage from './MarketDataPage.vue'
import { ApiError } from '../api/client'
import { INTERACTIVE_JOB_TIMEOUT_MS } from '../composables/usePolling'
import {
  healthJobState,
  healthReport,
  setupMarketDataMocks,
} from './MarketDataPage.testSupport'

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
    createHealthCheck: vi.fn(),
    createHealthRepair: vi.fn(),
    getMarketDataJob: vi.fn(),
  }
})

describe('MarketDataPage 体检与任务进度', () => {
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

  it('runs the read-only health check and lists the flagged instruments', async () => {
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(healthJobState(healthReport()))
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()

    expect(marketApi.createHealthCheck).toHaveBeenCalled()
    expect(wrapper.get('[data-testid="market-health-table"]').text()).toContain('行情缺口')
    expect(wrapper.get('[data-testid="market-health-row-gap"]').text()).toContain('异常')
    expect(wrapper.get('[data-testid="market-health-row-gap"]').text()).toContain('缺 3 个交易日')
    expect(wrapper.get('[data-testid="market-health-row-gap"]').text()).toContain('000001')
    // 干净的一项必须显示正常，否则用户没法分辨"没查"和"查了没问题"。
    expect(wrapper.get('[data-testid="market-health-row-ohlc"]').text()).toContain('正常')
  })

  it('refuses to read an empty or malformed health payload as a clean store', async () => {
    // 体检的价值在于"它说安全时真的安全"。以前这里是一句 `as unknown as`：`checks` 只要
    // 是真值就照单全收，空数组因此被渲染成「六项检查都没有命中」，而字段漂移会让
    // healthIssues 静默变空、把"一键修复"（先删后下）悄悄禁用。
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })

    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(
      healthJobState({ ...healthReport(), checks: [] }),
    )
    const empty = mountPage()
    await flushPromises()
    await empty.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()

    expect(empty.find('[data-testid="market-health-clean"]').exists()).toBe(false)
    expect(empty.get('[data-testid="market-health-message"]').text()).toContain('体检没有返回报告')

    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(
      healthJobState({ ...healthReport(), checks: [{ label: '行情缺口' }] }),
    )
    const malformed = mountPage()
    await flushPromises()
    await malformed.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()

    expect(malformed.find('[data-testid="market-health-clean"]').exists()).toBe(false)
    expect(malformed.get('[data-testid="market-health-message"]').text()).toContain('体检没有返回报告')
  })

  it('stops waiting on a stuck health check after the interactive budget', async () => {
    // 体检正常是十秒级：卡住就停止等待，别把面板锁在「检查中」。
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      ...healthJobState({}),
      status: 'running',
      progress: 0.4,
      result: null,
    })
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    vi.setSystemTime(Date.now() + INTERACTIVE_JOB_TIMEOUT_MS)
    await vi.advanceTimersByTimeAsync(2_000)

    expect(wrapper.get('[data-testid="market-health-message"]').text()).toContain('任务仍在后台运行')
    expect(wrapper.get('[data-testid="market-health-check"]').attributes('disabled')).toBeUndefined()
    vi.useRealTimers()
  })

  it('animates the bar while a read-only check has no denominator yet', async () => {
    // 体检在扫完之前给不出分母，只能报 0/1。画成 0% 的实心条和「卡住了」长得一模一样。
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      ...healthJobState({}),
      description: '行情健康检查',
      status: 'running',
      progress: 0,
      total_candidates: 1,
      total_scanned: 0,
      result: null,
    })
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(10)

    const progress = wrapper.get('[data-testid="market-health-progress"]')
    expect(progress.find('.progress-track.indeterminate').exists()).toBe(true)
    expect(progress.text()).toContain('正在扫描行情库（只读，不改数据）')
    vi.useRealTimers()
  })

  it('repairs only the flagged check after an explicit confirmation', async () => {
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(healthJobState(healthReport()))
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(
      healthJobState({
        requested_codes: 1,
        deleted_bars: 77,
        written_bars: 60,
        errors: 0,
        empty_after_repair: ['000001'],
      }),
    )
    await wrapper.get('[data-testid="market-health-fix-gap"]').trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(marketApi.createHealthRepair).toHaveBeenCalledWith({ checks: ['gap'], offset: 0, confirm: true })
    const result = wrapper.get('[data-testid="market-health-repair-result"]').text()
    expect(result).toContain('删除 77 根')
    expect(result).toContain('重写 60 根')
    // 删了没补回来的标的必须点名，否则"修复"会静默变成删库。
    expect(wrapper.get('[data-testid="market-health-empty-codes"]').text()).toContain('000001')
    confirmSpy.mockRestore()
  })

  it('offers no delete-and-redownload path for a check the backend marks unrepairable', async () => {
    // 数据陈旧里混着已退市与长期停牌的标的，而一键修复要先删掉该标的全部历史再重下——
    // 那种票删了就补不回来。后端把 repairable 设成 false 之后，前端既不给单行修复按钮，
    // 也不能把它算进「一键修复 N 项」，提交出去的名单里更不能出现 stale。
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    const report = healthReport()
    ;(report.checks as Record<string, unknown>[]).push({
      key: 'stale',
      label: '数据陈旧',
      description: '最后一条日线落后全市场最新交易日 5 个交易日以上。',
      severity: 'warn',
      affected_instruments: 7,
      occurrences: 7,
      repairable: false,
      examples: [],
    })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(healthJobState(report))
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="market-health-fix-stale"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="market-health-repair"]').text()).toContain('一键修复 1 项')

    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await flushPromises()
    expect(marketApi.createHealthRepair).toHaveBeenCalledWith({ checks: ['gap'], offset: 0, confirm: true })
    confirmSpy.mockRestore()
  })

  it('keeps waiting on a repair that legitimately runs for hours', async () => {
    // 先删后下的全市场修复不是「卡住」：给它套交互预算会把正常任务误报成超时，
    // 所以 waitForHealthJob 只有体检传预算。
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(healthJobState(healthReport()))
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)

    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue({
      ...healthJobState({}),
      status: 'running',
      progress: 0.1,
      result: null,
    })
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await vi.advanceTimersByTimeAsync(INTERACTIVE_JOB_TIMEOUT_MS + 1_000)

    expect(wrapper.get('[data-testid="market-health-repair"]').text()).toContain('修复中')
    expect(wrapper.find('[data-testid="market-health-message"]').exists()).toBe(false)
    confirmSpy.mockRestore()
    vi.useRealTimers()
  })

  it('labels a parallel download as one symbol of many, not as the only one in flight', async () => {
    // 进程池 8 路并发时，8 个 worker 都往同一个 current_instrument 上写自己那只，
    // 谁最后写完谁上屏。说「当前同步」会让用户把正常的换行读成「下错标的了」。
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([{
      job_id: 'parallel-1',
      description: '行情修复',
      status: 'running',
      progress: 0.232,
      total_candidates: 500,
      total_scanned: 115,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'fetching',
      metadata: {
        worker_count: 8,
        worker_id: 6,
        downloaded_targets: 115,
        current_status: 'fetching',
        current_instrument: { market: 'SH', code: '601231', name: '环旭电子' },
      },
      result: null,
    }])
    const wrapper = mountPage()
    await flushPromises()

    const current = wrapper.get('[data-testid="market-sync-current"]').text()
    expect(current).toContain('8 路并发下载中')
    expect(current).toContain('worker 6 上报')
    expect(current).toContain('SH 601231 · 环旭电子')
    expect(current).not.toContain('当前同步')
  })

  it('still says 当前同步 when only one worker is pulling', async () => {
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([{
      job_id: 'single-1',
      description: '行情同步',
      status: 'running',
      progress: 0.4,
      total_candidates: 5,
      total_scanned: 2,
      errors: 0,
      error: null,
      worker_count: 1,
      phase: 'fetching',
      metadata: {
        worker_count: 1,
        current_status: 'fetching',
        current_instrument: { market: 'SH', code: '600000', name: '浦发银行' },
      },
      result: null,
    }])
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-sync-current"]').text()).toContain('当前同步')
  })

  it('names the delete stage of a repair instead of leaving a bar parked at zero', async () => {
    // 先删后下的删除段没有任何可报的中间量，而这段时间命中标的在库里是空的：
    // 不点名就只剩一条钉在 0% 的进度条，谁也不知道它是在跑还是卡住。
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([{
      job_id: 'delete-1',
      description: '行情修复',
      status: 'running',
      progress: 0,
      total_candidates: 500,
      total_scanned: 0,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'deleting',
      metadata: { worker_count: 8, delete_targets: 500, delete_range: '第 1 ~ 500 只' },
      result: null,
    }])
    const wrapper = mountPage()
    await flushPromises()

    const progress = wrapper.get('[data-testid="market-data-progress"]').text()
    expect(progress).toContain('正在删除待修标的的全部历史')
    expect(progress).toContain('待删除 500 只标的的全部历史（第 1 ~ 500 只）')
  })

  it('measures the pace off the poll stream so a slow download is not read as stuck', async () => {
    vi.useFakeTimers()
    let ticks = 0
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockImplementation(async () => {
      ticks += 1
      const scanned = ticks * 8
      return [{
        job_id: 'pace-1',
        description: '行情修复',
        status: 'running',
        progress: scanned / 500,
        total_candidates: 500,
        total_scanned: scanned,
        errors: 0,
        error: null,
        worker_count: 8,
        phase: 'fetching',
        metadata: { worker_count: 8, downloaded_targets: scanned },
        result: null,
      }]
    })
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(5_000)

    const block = wrapper.get('[data-testid="market-data-progress"]').text()
    expect(block).toContain('已下载 48 / 500')
    const stage = wrapper.get('[data-testid="market-sync-stage"]').text()
    expect(stage).toContain('实测 8.0 只/秒')
    expect(stage).toContain('本阶段还剩约 56.5 秒')
    vi.useRealTimers()
  })

  it('says outright when nothing advanced for several seconds', async () => {
    vi.useFakeTimers()
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([{
      job_id: 'stall-1',
      description: '行情修复',
      status: 'running',
      progress: 0.99,
      total_candidates: 500,
      total_scanned: 495,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'fetching',
      metadata: { worker_count: 8, downloaded_targets: 495 },
      result: null,
    }])
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(7_000)

    expect(wrapper.get('[data-testid="market-sync-stage"]').text())
      .toContain('秒没有新增进度（多半卡在等在线源或等库）')
    vi.useRealTimers()
  })

  it('rides out one transient status-read failure instead of freezing the bar', async () => {
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob)
      .mockResolvedValueOnce(healthJobState(healthReport()))
      .mockRejectedValueOnce(new ApiError('行情数据库暂不可用', 503))
      .mockResolvedValue(healthJobState({
        checked_keys: ['gap'],
        requested_codes: 2,
        deleted_bars: 10,
        written_bars: 10,
        errors: 0,
      }))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await vi.advanceTimersByTimeAsync(5_000)

    // 一次 503 就放弃轮询的话，进度条会永远停在最后一次读到的数字上。
    expect(wrapper.find('[data-testid="market-health-stalled"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="market-health-repair-result"]').text()).toContain('删除 10 根')
    vi.useRealTimers()
  })

  it('does not mistake a failed task for a transient read error', async () => {
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    let polls = 0
    vi.mocked(marketApi.getMarketDataJob).mockImplementation(async () => {
      polls += 1
      if (polls === 1) return healthJobState(healthReport())
      return {
        ...healthJobState({}),
        description: '行情修复',
        status: 'failed',
        progress: 0.13,
        total_candidates: 500,
        total_scanned: 65,
        error: '行情数据库当前被其它进程占用或存在瞬态 I/O 错误，请稍后重试',
        result: null,
      }
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await vi.advanceTimersByTimeAsync(60_000)

    // 任务自己是终态就必须立刻报出来，不能被「读状态失败重试」退避成十次。
    expect(polls).toBe(2)
    expect(wrapper.get('[data-testid="market-health-message"]').text()).toContain('被其它进程占用')
    vi.useRealTimers()
  })

  it('tells the user the page stopped tracking while the task keeps running', async () => {
    vi.useFakeTimers()
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    // /jobs/active 也认得这个任务：健康面板接手之后上方同步面板必须不再收它，
    // 否则同一个任务两条进度条，用户更分不清哪条作数。
    vi.mocked(marketApi.fetchActiveMarketDataJobs).mockResolvedValue([{
      job_id: 'repair-1',
      description: '行情修复',
      status: 'running',
      progress: 0.13,
      total_candidates: 500,
      total_scanned: 65,
      errors: 0,
      error: null,
      worker_count: 8,
      phase: 'fetching',
      metadata: { worker_count: 8, downloaded_targets: 65 },
      result: null,
    }])
    vi.mocked(marketApi.getMarketDataJob)
      .mockResolvedValueOnce(healthJobState(healthReport()))
      .mockResolvedValueOnce({
        ...healthJobState({}),
        description: '行情修复',
        status: 'running',
        progress: 0.13,
        total_candidates: 500,
        total_scanned: 65,
        result: null,
      })
      .mockRejectedValue(new ApiError('行情数据库暂不可用', 503))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await vi.advanceTimersByTimeAsync(120_000)

    const progress = wrapper.get('[data-testid="market-health-progress"]')
    expect(progress.text()).toContain('本阶段 13%')
    expect(wrapper.get('[data-testid="market-health-stalled"]').text()).toContain('页面已停止读取任务状态')
    // 同一个任务不再在上方同步面板画第二条进度条，否则两处数字对不上更难判断。
    expect(wrapper.find('[data-testid="market-data-progress"]').exists()).toBe(false)
    vi.useRealTimers()
  })

  it('reports the tail that never got a turn and continues from the next symbol', async () => {
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.createHealthRepair).mockResolvedValue({ job_id: 'repair-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob)
      .mockResolvedValueOnce(healthJobState(healthReport()))
      .mockResolvedValue(healthJobState({
        checked_keys: ['gap'],
        requested_codes: 500,
        offset: 0,
        flagged_total: 2272,
        remaining: 1772,
        truncated: true,
        deleted_bars: 1_133_865,
        written_bars: 1_133_865,
        errors: 0,
      }))
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="market-health-remaining"]').text())
      .toContain('还剩 1772 只没轮到')
    // 删多少回多少 = 在线源给的就是同一批日线，不点破用户只会反复点这个破坏性按钮。
    expect(wrapper.get('[data-testid="market-health-no-change"]').text()).toContain('原样写回 1133865 根')
    const warning = String(confirmSpy.mock.calls[0]?.[0])
    expect(warning).toContain('全市场研究会因为打不开库而失败')
    expect(warning).toContain('重下改不出任何东西')

    await wrapper.get('[data-testid="market-health-repair-next"]').trigger('click')
    await flushPromises()
    // 下一批必须从第 501 只开始，否则永远重复修名单最前面那 500 只。
    expect(marketApi.createHealthRepair).toHaveBeenLastCalledWith({ checks: ['gap'], offset: 500, confirm: true })
  })

  it('does not call the repair endpoint when the user cancels the confirmation', async () => {
    vi.mocked(marketApi.createHealthCheck).mockResolvedValue({ job_id: 'health-1', status: 'queued' })
    vi.mocked(marketApi.getMarketDataJob).mockResolvedValue(healthJobState(healthReport()))
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const wrapper = mountPage()
    await flushPromises()

    await wrapper.get('[data-testid="market-health-check"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="market-health-repair"]').trigger('click')
    await flushPromises()

    expect(marketApi.createHealthRepair).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
  })

  it('keeps the health panel empty until a check has run', async () => {
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.get('[data-testid="market-health-empty"]').text()).toContain('还没有检查结果')
    expect(wrapper.find('[data-testid="market-health-table"]').exists()).toBe(false)
  })
})
