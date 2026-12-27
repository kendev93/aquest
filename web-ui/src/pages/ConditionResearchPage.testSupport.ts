import { vi } from 'vitest'

import * as researchApi from '../api/conditionResearch'
import * as candidateApi from '../api/candidateLibrary'
import * as formulaApi from '../api/formulaScreen'
import * as jobsApi from '../api/jobs'
import * as presetApi from '../api/researchPresets'
import type { ConditionResearchReport, FormulaScreenMetadata } from '../types'

export const metadata: FormulaScreenMetadata = {
  indicators: [{
    id: 'indicator',
    display_name: '测试指标',
    minimum_bars: 1,
    recommended_bars: 20,
    signals: [
      { id: 'indicator.buy', display_name: '买入信号', description: '测试买入' },
      { id: 'indicator.sell', display_name: '卖出信号', description: '测试卖出' },
    ],
    values: [
      { id: 'indicator.score', display_name: '强度', description: '测试指标值', rankable: true },
      { id: 'indicator.price', display_name: '绝对价位', description: '价格量纲，不能跨股票排序', rankable: false },
    ],
  }],
  combine_modes: [{ value: 'all', label: '全部满足' }, { value: 'any', label: '任一满足' }],
  condition_operators: [{ value: 'gt', label: '大于' }, { value: 'lt', label: '小于' }],
  supported_markets: ['SH', 'SZ'],
  supported_universe: [{ value: 'all', label: '沪深 A 股' }],
  periods: [{ value: 'daily', label: '日线' }],
  data_directory_help: '本地行情',
}

export const summary = {
  pooled_trades: {
    closed_trades: 40, wins: 28, losses: 12, win_rate: 0.7, payoff_ratio: 1.5,
    profit_factor: 2, mean_trade_return: 0.03, median_trade_return: 0.02, stocks_with_trades: 8,
  },
  per_stock: {
    stock_count: 8, median_win_rate: 0.68, median_payoff_ratio: 1.4,
    median_total_return: 0.3, median_annual_return: 0.06, median_max_drawdown: 0.1,
    median_sharpe: 1.2, compared_stock_count: 8, improved_stock_count: 6,
    improved_stock_ratio: 0.75,
  },
  stocks: [{
    market: 'SH', code: '600000', name: '浦发银行', closed_trades: 5, win_rate: 0.8,
    payoff_ratio: 1.5, profit_factor: 2, mean_trade_return: 0.04, median_trade_return: 0.03,
    total_return: 0.2, annual_return: 0.04, max_drawdown: 0.08, sharpe: 1.3,
  }],
}

export const result = {
  universe: 'all',
  start_date: '2020-01-01',
  end_date: '2024-12-31',
  search_sides: 'both',
  feature_count: 12,
  min_trades: 20,
  min_instruments: 5,
  sample_totals: {
    buy: { count: 40, unit: 'entry', hit_days: 20, daily_hits: 2 },
    sell: { count: 200, unit: 'decision_point', hit_days: 20, daily_hits: 10 },
  },
  disclosure: {
    universe_scope: 'current_listed_only',
    universe: 'all',
    survivorship_bias: true,
    requested_instruments: 100,
    processed_instruments: 98,
    coverage_ratio: 0.98,
    notes: [
      '标的范围取自当前行情库中的在市标的，无法还原历史时点成分或退市标的，结果存在幸存者偏差，不应视为完整历史全市场。',
      '本次仅 98/100 只标的进入统计，未覆盖标的未参与任何汇总。',
    ],
  },
  total_candidates: 100,
  processed: 100,
  skipped: 0,
  errors: 0,
  failure_reasons: {},
  splits: {
    train: { start_date: '2020-01-01', end_date: '2022-12-31' },
    validation: { start_date: '2023-01-01', end_date: '2023-12-31' },
    holdout: { start_date: '2024-01-01', end_date: '2024-12-31' },
  },
  baseline: { train: summary, validation: summary, full_period: summary, holdout: summary },
  ranking: {
    top_n: 5,
    min_cross_section: 5,
    sample_days: 240,
    available: true,
    recommended: {
      value_id: 'indicator.score',
      display_name: '强度',
      order: 'desc',
      ic_mean: 0.0612,
      icir: 0.82,
      segments: 6,
      same_sign_segments: 6,
      quantile_returns: [0.021, 0.012, 0.004, -0.003, -0.011],
      top_n_lift: 0.018,
      sample_days: 240,
      confidence: 'high',
      note: '三条证据同向：平均信息系数 0.061、信息比率 0.82、6/6 段同号',
    },
    evaluated: [{
      value_id: 'indicator.score',
      display_name: '强度',
      order: 'desc',
      ic_mean: 0.0612,
      icir: 0.82,
      segments: 6,
      same_sign_segments: 6,
      quantile_returns: [0.021, 0.012, 0.004, -0.003, -0.011],
      top_n_lift: 0.018,
      sample_days: 240,
      confidence: 'high',
      note: '三条证据同向：平均信息系数 0.061、信息比率 0.82、6/6 段同号',
    }],
    reason: null,
    selection: { value: null, order: 'desc' },
  },
  candidates: [{
    candidate_id: 'buy-1',
    side: 'buy',
    condition: { left_value: 'indicator.score', operator: 'gte', right_value: null, right_constant: 2.5 },
    mining: { support_count: 40, support_ratio: 0.2, instrument_count: 10, outcome_rate: 0.8, baseline_rate: 0.6, lift: 1.33, top_n_outcome_rate: 0.92, top_n_support_count: 25, top_n_filtered_days: 18 },
    validation: summary,
    passed_constraints: true,
    constraint_failures: [],
    full_period: summary,
    holdout: summary,
    holdout_evaluation: { status: 'evaluated', trading_days: 20, passed_constraints: true, failures: [] },
  }, {
    candidate_id: 'buy-2',
    side: 'buy',
    condition: { left_value: 'indicator.score', operator: 'gte', right_value: null, right_constant: 9.5 },
    mining: { support_count: 2, support_ratio: 0.01, instrument_count: 2, outcome_rate: 0.9, baseline_rate: 0.6, lift: 1.5 },
    validation: summary,
    passed_constraints: false,
    constraint_failures: ['交易样本不足', '胜率未高于基础规则'],
    full_period: null,
    holdout: null,
    holdout_evaluation: { status: 'insufficient_samples', trading_days: 0, reason: '留出段没有实际交易日', failures: ['交易样本不足'] },
  }, {
    candidate_id: 'sell-1',
    side: 'sell',
    condition: { left_value: 'indicator.score', operator: 'lte', right_value: null, right_constant: -1.5 },
    mining: { support_count: 50, support_ratio: 0.25, instrument_count: 9, outcome_rate: 0.7, baseline_rate: 0.5, lift: 1.4 },
    validation: summary,
    passed_constraints: true,
    constraint_failures: [],
    full_period: summary,
    holdout: summary,
    holdout_evaluation: { status: 'evaluated', trading_days: 20, passed_constraints: false, failures: ['胜率未高于基础规则'] },
  }],
  algorithm: { mining: 'contrastive_threshold_rules', search: 'single_condition_then_full_stock_replay' },
} as unknown as ConditionResearchReport

/** 条件研究页面测试的默认接口桩：每个测试文件在 beforeEach 中调用。 */
export function setupConditionResearchMocks(): void {
  vi.clearAllMocks()
  vi.mocked(candidateApi.importCandidates).mockResolvedValue({ added: [], skipped: [] })
  vi.mocked(formulaApi.fetchMetadata).mockResolvedValue(metadata)
  vi.mocked(researchApi.createConditionResearch).mockResolvedValue({ job_id: 'research-1', status: 'queued' })
  vi.mocked(researchApi.getConditionResearch).mockResolvedValue({
    job_id: 'research-1', status: 'completed', progress: 1, total_candidates: 100,
    total_scanned: 100, errors: 0, skipped: 0, error: null, result: null,
  })
  vi.mocked(researchApi.getConditionResearchResults).mockResolvedValue(result)
  vi.mocked(researchApi.fetchConditionResearchHistory).mockResolvedValue([])
  vi.mocked(jobsApi.fetchActiveJobs).mockResolvedValue([])
  vi.mocked(presetApi.fetchResearchPresets).mockResolvedValue([])
}
