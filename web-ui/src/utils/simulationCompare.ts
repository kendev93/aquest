/**
 * 模拟盘多选对比共用：配色、曲线归一化与指标/参数并排行定义。
 *
 * 曲线口径与列表页一致：按各盘初始资金归一为累计收益率，并在成立日补 0 收益起点；
 * 指标来自后端与详情页同一份 detail_metrics，取不到显示「—」，不补 0。
 */
import { formatNumber, formatPercent, formatSignedPercent } from './format'

export const SIMULATION_COLORS = ['#34d399', '#60a5fa', '#fbbf24', '#f472b6', '#a78bfa', '#fb923c'] as const
export const SIMULATION_COMPARE_LIMIT = 6

export const SIMULATION_RANK_LABELS = {
  default: '默认顺序（关注置顶）', win_rate: '全区间胜率', payoff_ratio: '全区间盈亏比',
  annual_return: '全区间年化收益', sharpe: '全区间夏普', composite: '全区间综合',
  postLaunchReturn: '上线后收益', benchmark: '同期买入持有', excess: '超额',
  holdingReturn: '当前持仓收益', createdReturn: '创建至今收益',
} as const
export type SimulationRank = keyof typeof SIMULATION_RANK_LABELS

export interface SimulationCompareMetrics {
  trading: {
    closed: number
    win_rate: number | null
    payoff_ratio: number | null
    profit_factor: number | null
    avg_holding_days: number | null
  }
  risk: {
    max_drawdown: number
    annual_return: number | null
    volatility: number | null
    sharpe: number | null
    sortino: number | null
    calmar: number | null
    daily_win_rate: number | null
    sample_days: number
  }
  relative: {
    beta: number | null
    correlation: number | null
    information_ratio: number | null
  }
}

export interface SimulationCompareAccount {
  id: string
  name: string
  objective: 'annual_return' | 'sharpe'
  ranking: string
  start_date: string
  initial_cash: number
  max_positions?: number
  rebalance_band_pct?: number
  empty_months?: number[]
  reduced_months?: number[]
  reduced_position_pct?: number
  paused?: boolean
  total_return: number
  max_drawdown: number
  day_return?: number | null
  turnover: number
  equity: { date: string; value: number }[]
  excess_benchmark?: number | null
  excess_smallcap?: number | null
  excess_nasdaq?: number | null
  excess_holdings?: number | null
  metrics?: SimulationCompareMetrics
}

export interface SimulationEquityPoint {
  date: string
  value: number
}

export interface SimulationCompareSeries {
  id: string
  name: string
  color: string
  /** 按交易日并集索引的累计收益率；该盘当天没有净值时为 null。 */
  values: (number | null)[]
}

export interface SimulationCompareCurves {
  dates: string[]
  series: SimulationCompareSeries[]
}

/** 成立日按 0 收益补点：模拟盘从次一交易日才有净值，不补就看不出从 0 起步。 */
export function compareEquitySeries(account: SimulationCompareAccount): SimulationEquityPoint[] {
  const series = account.equity.slice().sort((left, right) => left.date.localeCompare(right.date))
  if (series.length && account.start_date && series[0]!.date > account.start_date) {
    series.unshift({ date: account.start_date, value: account.initial_cash })
  }
  return series
}

/** 多条模拟盘曲线按交易日并集对齐；横轴只铺真实出现过的交易日。 */
export function buildCompareCurves(accounts: SimulationCompareAccount[]): SimulationCompareCurves {
  const dates = [...new Set(accounts.flatMap(account => compareEquitySeries(account).map(point => point.date)))]
    .sort((left, right) => left.localeCompare(right))
  const indexByDate = new Map(dates.map((date, index) => [date, index]))
  const series = accounts.map((account, accountIndex) => {
    const values = new Array<number | null>(dates.length).fill(null)
    for (const point of compareEquitySeries(account)) {
      values[indexByDate.get(point.date)!] = account.initial_cash > 0 ? point.value / account.initial_cash - 1 : null
    }
    return {
      id: account.id,
      name: account.name,
      color: SIMULATION_COLORS[accountIndex % SIMULATION_COLORS.length],
      values,
    }
  })
  return { dates, series }
}

export interface SimulationCompareRow {
  key: string
  label: string
  format: (account: SimulationCompareAccount) => string
}

export interface SimulationCompareGroup {
  title: string
  rows: SimulationCompareRow[]
}

function metric(
  account: SimulationCompareAccount,
  pick: (metrics: SimulationCompareMetrics) => number | null | undefined,
): number | null {
  const metrics = account.metrics
  if (!metrics) return null
  const value = pick(metrics)
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function monthRules(account: SimulationCompareAccount): string {
  const parts: string[] = []
  if (account.empty_months?.length) parts.push(`空仓 ${account.empty_months.join('、')} 月`)
  if (account.reduced_months?.length) {
    const pct = formatNumber(account.reduced_position_pct ?? 50, 0)
    parts.push(`降仓 ${account.reduced_months.join('、')} 月（仓位 ${pct}%）`)
  }
  return parts.length ? parts.join(' · ') : '无'
}

function rebalanceBand(account: SimulationCompareAccount): string {
  const value = account.rebalance_band_pct ?? 5
  return value > 0 ? `${formatNumber(value, 1)} 百分点` : '关闭'
}

function rankLabel(ranking: string): string {
  return SIMULATION_RANK_LABELS[ranking as SimulationRank] ?? ranking
}

function daysText(value: number | null, digits = 1): string {
  return value === null ? '—' : `${formatNumber(value, digits)} 天`
}

export const SIMULATION_COMPARE_GROUPS: SimulationCompareGroup[] = [
  {
    title: '收益与风险',
    rows: [
      { key: 'total_return', label: '累计收益', format: account => formatSignedPercent(account.total_return) },
      { key: 'annual_return', label: '年化收益', format: account => formatPercent(metric(account, m => m.risk.annual_return)) },
      { key: 'day_return', label: '最新交易日收益', format: account => formatSignedPercent(account.day_return ?? null) },
      { key: 'max_drawdown', label: '最大回撤', format: account => formatPercent(account.max_drawdown) },
      { key: 'volatility', label: '年化波动', format: account => formatPercent(metric(account, m => m.risk.volatility)) },
      { key: 'sharpe', label: '夏普比率', format: account => formatNumber(metric(account, m => m.risk.sharpe)) },
      { key: 'sortino', label: '索提诺比率', format: account => formatNumber(metric(account, m => m.risk.sortino)) },
      { key: 'calmar', label: '卡玛比率', format: account => formatNumber(metric(account, m => m.risk.calmar)) },
      { key: 'daily_win_rate', label: '日胜率', format: account => formatPercent(metric(account, m => m.risk.daily_win_rate)) },
      { key: 'sample_days', label: '净值样本天数', format: account => daysText(metric(account, m => m.risk.sample_days), 0) },
    ],
  },
  {
    title: '交易',
    rows: [
      {
        key: 'closed', label: '平仓笔数',
        format: account => {
          const closed = metric(account, m => m.trading.closed)
          return closed === null ? '—' : `${Math.round(closed)} 笔`
        },
      },
      { key: 'win_rate', label: '胜率', format: account => formatPercent(metric(account, m => m.trading.win_rate)) },
      { key: 'payoff_ratio', label: '盈亏比', format: account => formatNumber(metric(account, m => m.trading.payoff_ratio)) },
      { key: 'profit_factor', label: '盈亏因子', format: account => formatNumber(metric(account, m => m.trading.profit_factor)) },
      { key: 'avg_holding_days', label: '平均持仓', format: account => daysText(metric(account, m => m.trading.avg_holding_days)) },
      { key: 'turnover', label: '换手倍数', format: account => `${formatNumber(account.turnover)} 倍` },
    ],
  },
  {
    title: '相对基准',
    rows: [
      { key: 'excess_benchmark', label: '较沪深300', format: account => formatSignedPercent(account.excess_benchmark ?? null) },
      { key: 'excess_smallcap', label: '较中证2000', format: account => formatSignedPercent(account.excess_smallcap ?? null) },
      { key: 'excess_nasdaq', label: '较纳指', format: account => formatSignedPercent(account.excess_nasdaq ?? null) },
      { key: 'excess_holdings', label: '较持仓等权', format: account => formatSignedPercent(account.excess_holdings ?? null) },
      { key: 'beta', label: '贝塔系数', format: account => formatNumber(metric(account, m => m.relative.beta)) },
      { key: 'information_ratio', label: '信息比率', format: account => formatNumber(metric(account, m => m.relative.information_ratio)) },
      { key: 'correlation', label: '相关系数', format: account => formatNumber(metric(account, m => m.relative.correlation)) },
    ],
  },
  {
    title: '建仓参数',
    rows: [
      { key: 'objective', label: '策略目标', format: account => account.objective === 'sharpe' ? '夏普' : '年化收益' },
      { key: 'ranking', label: '榜单', format: account => rankLabel(account.ranking) },
      { key: 'start_date', label: '首批信号日', format: account => account.start_date || '—' },
      { key: 'initial_cash', label: '初始资金', format: account => formatNumber(account.initial_cash, 0) },
      { key: 'max_positions', label: '持仓上限', format: account => `${account.max_positions ?? 5} 只` },
      { key: 'rebalance_band_pct', label: '再平衡阈值', format: account => rebalanceBand(account) },
      { key: 'month_rules', label: '月份风控', format: monthRules },
      { key: 'status', label: '状态', format: account => account.paused ? '已暂停' : '运行中' },
    ],
  },
]
