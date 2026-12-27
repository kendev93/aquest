import { vi } from 'vitest'

import * as api from '../api/strategyPool'
import * as marketDataApi from '../api/marketData'
import type {
  StrategyPoolCandidate,
  StrategyPoolEntry,
  StrategyPoolMetrics,
  StrategyPoolSignal,
} from '../types'

export const baseCandidate: StrategyPoolCandidate = {
  candidate_id: 'candidate-1',
  buy_rule: { signals: ['technical.macd'] },
  sell_rule: { signals: ['technical.rsi14'] },
  config: { stop_loss_pct: 0.08 },
  metrics: {
    validation: {
      annual_return: 0.24,
      total_return: 0.24,
      sharpe: 1.35,
      win_rate: 0.62,
      payoff_ratio: 1.8,
      max_drawdown: -0.18,
      total_trades: 12,
    },
    holdout: {
      total_return: 0.08,
      max_drawdown: -0.1,
      closed_trades: 4,
    },
    full_period: {
      total_return: 0.71,
      annual_return: 0.19,
      sharpe: 1.25,
      win_rate: 0.55,
      payoff_ratio: 1.6,
      max_drawdown: -0.22,
      avg_holding_days: 12.5,
    },
  },
  quality: { badges: ['样本较充分'] },
}

export function entry(code: string, score: number): StrategyPoolEntry {
  const candidate: StrategyPoolCandidate = {
    ...baseCandidate,
    candidate_id: `candidate-${code}`,
    metrics: {
      full_period: {
        ...baseCandidate.metrics?.full_period,
        total_return: score * 3,
      },
      validation: {
        ...baseCandidate.metrics?.validation,
        annual_return: score,
        sharpe: score * 2,
      },
      holdout: baseCandidate.metrics?.holdout,
    },
  }
  return {
    market: 'SH',
    code,
    name: `测试${code}`,
    manual_overrides: { annual_return: null, sharpe: null },
    active_candidate: candidate,
    active_source: 'automatic',
    status: 'ready',
    benchmark: {
      label: '个股买入持有',
      full_period: { total_return: 0.5, annual_return: 0.2, max_drawdown: -0.2, bars: 300 },
      validation: { total_return: 0.1, annual_return: 0.08, max_drawdown: -0.12, bars: 60 },
      holdout: { total_return: -0.05, annual_return: -0.18, max_drawdown: -0.2, bars: 60 },
    },
  }
}

export const buySignal: StrategyPoolSignal = {
  market: 'SH',
  code: '600000',
  name: '测试600000',
  symbol: 'SH600000',
  status: 'buy',
  signal_type: 'buy',
  candidate_id: 'candidate-600000',
  total_return: 0.24,
  annual_return: 0.24,
  sharpe: 1.35,
  win_rate: 0.62,
  payoff_ratio: 1.8,
  max_drawdown: -0.18,
  full_period_return: 0.71,
  holdout_return: 0.08,
  validation_trades: 12,
  holdout_trades: 4,
}

export function signalFor(code: string): StrategyPoolSignal {
  return { ...buySignal, code, name: `测试${code}`, symbol: `SH${code}`, candidate_id: `candidate-${code}` }
}

export function entryWithQuality(code: string, fullPeriod: Partial<StrategyPoolMetrics>): StrategyPoolEntry {
  const base = entry(code, 0.2)
  const active = base.active_candidate as StrategyPoolCandidate
  const candidate: StrategyPoolCandidate = {
    ...active,
    metrics: { ...active.metrics, full_period: { ...active.metrics?.full_period, ...fullPeriod } },
  }
  return { ...base, active_candidate: candidate }
}

/** 页面挂载前的默认接口桩：每个测试文件在 beforeEach 中调用。 */
export function setupPoolPageMocks(): void {
  vi.resetAllMocks()
  window.localStorage.clear()
  vi.mocked(api.fetchStrategyPoolEntries).mockResolvedValue([entry('600000', 0.24), entry('600001', 0.12)])
  vi.mocked(api.fetchStrategyPoolJobs).mockResolvedValue([{ job_id:'signal-1',mode:'signals',status:'completed',objective:'annual_return',dual_objectives:true,created_at:Date.now()/1000 }])
  vi.mocked(marketDataApi.fetchStoreStatus).mockResolvedValue({
    database_path: 'aquest-primary',
    schema_version: 1,
    instrument_count: 2,
    bar_count: 300,
    data_start: '2025-01-01',
    data_end: '2026-10-01',
    last_online_sync_at: '2026-10-01T18:00:00+08:00',
  })
  vi.mocked(api.createStrategyPoolJob).mockResolvedValue({ job_id: 'signal-1', status: 'queued' })
  vi.mocked(api.fetchResearchSettings).mockResolvedValue({
    boards: ['main', 'chinext', 'star'],
    exclude_st: false,
  })
  vi.mocked(api.saveResearchSettings).mockImplementation(async (payload) => payload)
  vi.mocked(api.fetchStrategyPoolFocus).mockResolvedValue([])
  vi.mocked(api.fetchFocusGroups).mockImplementation(async () => [{ id: 'default', name: '默认分组', items: await api.fetchStrategyPoolFocus() }])
  // 关注接口都返回服务端权威名单；默认模拟"只关注了这一只"。
  vi.mocked(api.addStrategyPoolFocus).mockImplementation(async (market, code, name) => [
    { market: market as 'SH' | 'SZ', code, name },
  ])
  vi.mocked(api.removeStrategyPoolFocus).mockResolvedValue([])
  vi.mocked(api.getStrategyPoolJob).mockResolvedValue({
    job_id: 'signal-1',
    status: 'completed',
    result: {
      mode: 'signals',
      objective: 'annual_return',
      holding_scope: 'per_stock_strategy',
      holding_snapshot_complete: true,
      as_of_date: '2026-10-01',
      buy_signals: [buySignal],
      sell_signals: [],
      states: [buySignal],
      model_portfolio: {
        available: true,
        holding_scope: 'per_stock_strategy',
        holdings: [],
        risk_exit_signals: [],
      },
    },
  })
  vi.mocked(api.saveStrategyPoolOverride).mockResolvedValue(entry('600000', 0.24))
}
