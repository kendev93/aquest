import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../api/client'
import {
  cancelStrategyDiscovery,
  fetchRiskOptimizationHistory,
  getRiskOptimizationHistory,
  getStrategyDiscovery,
  getStrategyDiscoveryResults,
} from '../api/strategyDiscovery'
import { usePortfolioRiskOptimization } from './usePortfolioRiskOptimization'
import type { PortfolioRiskOptimizationDeps } from './usePortfolioRiskOptimization'
import type { StrategyDiscoveryResult } from '../types'

vi.mock('../api/strategyDiscovery', () => ({
  cancelStrategyDiscovery: vi.fn(),
  createPortfolioRiskOptimization: vi.fn(),
  fetchRiskOptimizationHistory: vi.fn(),
  getRiskOptimizationHistory: vi.fn(),
  getStrategyDiscovery: vi.fn(),
  getStrategyDiscoveryResults: vi.fn(),
}))

vi.mock('../api/jobs', () => ({ fetchActiveJobs: vi.fn() }))

function makeSavedResult(): StrategyDiscoveryResult {
  return {
    mode: 'risk_optimization',
    request: { base_config: { universe: 'all', max_positions: 5 } },
    results_by_sharpe: [],
    results_by_return: [],
    search_metadata: {},
    validation_metadata: {},
    data_fingerprint: 'portfolio-fingerprint',
    configuration_fingerprint: 'risk-base-fingerprint',
  }
}

function makeDeps() {
  // 结果区锚点由页面注入并绑定到模板：这里必须是同一个 ref，
  // 否则「载入候选」的滚动会落到一个从未绑定的元素上。
  const scrollIntoView = vi.fn()
  const resultsSection = { value: { scrollIntoView } as unknown as HTMLElement }
  const deps = {
    validate: () => ({}),
    errors: { value: {} as Record<string, string> },
    buildPayload: () => ({ universe: 'all' }),
    message: { value: '' },
    describeError: (error: unknown) => (error instanceof Error ? error.message : '未知错误'),
    form: { dateMode: 'recent5', startDate: '', endDate: '', excludeSt: true, atrPeriod: 14 },
    applyStoredCandidate: vi.fn(),
    onCandidateApplied: vi.fn(),
    applyHistoryRequest: vi.fn().mockResolvedValue(undefined),
    resultsSection,
  } as unknown as PortfolioRiskOptimizationDeps
  return { deps, scrollIntoView }
}

describe('usePortfolioRiskOptimization：历史候选载入', () => {
  let deps: PortfolioRiskOptimizationDeps
  let scrollIntoView: ReturnType<typeof vi.fn>

  beforeEach(() => {
    vi.clearAllMocks()
    const made = makeDeps()
    deps = made.deps
    scrollIntoView = made.scrollIntoView
    vi.mocked(getRiskOptimizationHistory).mockResolvedValue(makeSavedResult())
  })

  it('scrolls to the results anchor the page injected', async () => {
    const optimization = usePortfolioRiskOptimization(deps)
    await optimization.loadRiskOptimizationHistoryDetail('risk-1')

    expect(deps.applyHistoryRequest).toHaveBeenCalledTimes(1)
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: 'smooth', block: 'start' })
    expect(deps.onCandidateApplied).toHaveBeenCalledWith(null)
  })

  it('keeps the panel closed and reports why when the history has no base config', async () => {
    vi.mocked(getRiskOptimizationHistory).mockResolvedValue({
      ...makeSavedResult(),
      request: {},
    })
    const optimization = usePortfolioRiskOptimization(deps)
    await optimization.loadRiskOptimizationHistoryDetail('risk-2')

    expect(deps.applyHistoryRequest).not.toHaveBeenCalled()
    expect(deps.message.value).toContain('缺少寻优时的基础配置')
    expect(scrollIntoView).not.toHaveBeenCalled()
  })

  it('opens, collapses and closes history detail panels', async () => {
    const optimization = usePortfolioRiskOptimization(deps)

    await optimization.toggleRiskOptimizationHistoryDetail('risk-1')
    expect(optimization.riskOptimizationHistoryDetailId.value).toBe('risk-1')
    expect(optimization.riskOptimizationHistoryDetail.value).toEqual(makeSavedResult())
    expect(optimization.riskOptimizationHistoryDetailLoadingId.value).toBeNull()

    await optimization.toggleRiskOptimizationHistoryDetail('risk-1')
    expect(optimization.riskOptimizationHistoryDetailId.value).toBeNull()
    expect(optimization.riskOptimizationHistoryDetail.value).toBeNull()

    vi.mocked(getRiskOptimizationHistory).mockRejectedValueOnce(new Error('历史损坏'))
    await optimization.toggleRiskOptimizationHistoryDetail('risk-2')
    expect(optimization.riskOptimizationHistoryDetailError.value).toBe('历史损坏')
    expect(optimization.riskOptimizationHistoryDetailId.value).toBeNull()
    expect(optimization.riskOptimizationHistoryDetailLoadingId.value).toBeNull()

    optimization.closeRiskOptimizationHistoryDetail()
    expect(optimization.riskOptimizationHistoryDetailError.value).toBe('')
  })
})

describe('usePortfolioRiskOptimization：轮询与取消', () => {
  let deps: PortfolioRiskOptimizationDeps

  beforeEach(() => {
    vi.clearAllMocks()
    deps = makeDeps().deps
    vi.mocked(fetchRiskOptimizationHistory).mockResolvedValue({ items: [], total: 0 } as never)
    vi.mocked(getStrategyDiscoveryResults).mockResolvedValue(makeSavedResult())
    vi.mocked(getStrategyDiscovery).mockResolvedValue({
      job_id: 'job-1', status: 'completed', progress: 1,
    } as never)
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('reports failed and cancelled optimization jobs', async () => {
    const optimization = usePortfolioRiskOptimization(deps)

    vi.mocked(getStrategyDiscovery).mockResolvedValueOnce({
      job_id: 'job-1', status: 'failed', error: null,
    } as never)
    await optimization.pollRiskOptimization('job-1')
    expect(deps.message.value).toBe('风险参数寻优失败。')

    vi.mocked(getStrategyDiscovery).mockResolvedValueOnce({
      job_id: 'job-1', status: 'cancelled', error: null,
    } as never)
    await optimization.pollRiskOptimization('job-1')
    expect(deps.message.value).toBe('风险参数寻优已取消。')
  })

  it('retries transient status failures and completes the optimization', async () => {
    vi.useFakeTimers()
    const optimization = usePortfolioRiskOptimization(deps)
    vi.mocked(getStrategyDiscovery)
      .mockRejectedValueOnce(new ApiError('服务暂时不可用', 503))
      .mockResolvedValueOnce({ job_id: 'job-1', status: 'completed', progress: 1 } as never)

    const polling = optimization.pollRiskOptimization('job-1')
    await vi.advanceTimersByTimeAsync(0)
    expect(deps.message.value).toContain('寻优仍在后台运行，进度读取暂时失败，1 秒后重试（1/5）')
    await vi.advanceTimersByTimeAsync(250)
    await polling

    expect(getStrategyDiscoveryResults).toHaveBeenCalledWith('job-1')
    expect(optimization.riskOptimizationResult.value).toEqual(makeSavedResult())
    expect(optimization.riskOptimizationResultsVisible.value).toBe(true)
    expect(optimization.riskOptimizationBoard.value).toBe('sharpe')
    expect(deps.message.value).toContain('风险参数寻优完成')
  })

  it('cancels an active optimization and surfaces cancellation failures', async () => {
    const optimization = usePortfolioRiskOptimization(deps)

    await optimization.cancelRiskOptimization()
    expect(cancelStrategyDiscovery).not.toHaveBeenCalled()

    optimization.riskOptimizationJob.value = { job_id: 'job-1', status: 'running' } as never
    vi.mocked(cancelStrategyDiscovery).mockResolvedValueOnce({ cancel_requested: true } as never)
    await optimization.cancelRiskOptimization()
    expect(cancelStrategyDiscovery).toHaveBeenCalledWith('job-1')
    expect(optimization.riskOptimizationJob.value).toMatchObject({
      cancel_requested: true,
      phase: 'cancelling',
    })
    expect(deps.message.value).toContain('已请求取消风险参数寻优')

    await optimization.cancelRiskOptimization()
    expect(cancelStrategyDiscovery).toHaveBeenCalledTimes(1)

    optimization.riskOptimizationJob.value = { job_id: 'job-2', status: 'running' } as never
    vi.mocked(cancelStrategyDiscovery).mockRejectedValueOnce(new Error('取消失败'))
    await optimization.cancelRiskOptimization()
    expect(deps.message.value).toBe('取消失败')
  })
})
