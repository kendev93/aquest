import { expect, it } from 'vitest'

import type { StrategyPoolHolding, StrategyPoolJobResult, StrategyPoolSignal } from '../types'
import { mergeSignalResult } from './strategyPoolMerge'

function signal(symbol: string, score: number, name = symbol): StrategyPoolSignal {
  return {
    market: symbol.slice(0, 2),
    code: symbol.slice(2),
    name,
    symbol,
    status: 'buy',
    annual_return: score,
  } as unknown as StrategyPoolSignal
}

function holding(symbol: string, name = symbol): StrategyPoolHolding {
  return {
    market: symbol.slice(0, 2),
    code: symbol.slice(2),
    name,
  } as unknown as StrategyPoolHolding
}

function board(buys: string[], sells: string[], holdings: string[], risk: string[], score = 0.1, name?: string): StrategyPoolJobResult {
  return {
    mode: 'signals',
    objective: 'annual_return',
    holding_scope: 'per_stock_strategy',
    holding_snapshot_complete: true,
    buy_signals: buys.map((symbol) => signal(symbol, score, name)),
    sell_signals: sells.map((symbol) => signal(symbol, score, name)),
    states: [...buys, ...sells].map((symbol) => signal(symbol, score, name)),
    model_portfolio: {
      available: true,
      holding_scope: 'per_stock_strategy',
      holdings: holdings.map((symbol) => holding(symbol, name)),
      risk_exit_signals: risk.map((symbol) => ({
        market: symbol.slice(0, 2),
        code: symbol.slice(2),
        reason: '止损',
      })),
    },
  } as unknown as StrategyPoolJobResult
}

it('only takes the target rows from an incremental result and keeps the baseline for others', () => {
  const baseline = board(
    ['SH600000', 'SZ000001'],
    ['SZ000001'],
    ['SH600000', 'SZ000001'],
    ['SZ000001'],
  )
  // 历史单只任务会把整块榜单一起带回来；非目标行必须忽略，否则会整块重复追加。
  const update = board(
    ['SH600000', 'SZ000001'],
    ['SZ000001'],
    ['SH600000', 'SZ000001'],
    ['SZ000001'],
    0.9,
    'new',
  )

  const merged = mergeSignalResult(
    baseline,
    update,
    { market: 'SH', code: '600000' },
    'annual_return',
  )

  const buys = merged.buy_signals ?? []
  expect(buys.map((row) => [row.symbol, row.annual_return])).toEqual([
    ['SH600000', 0.9],
    ['SZ000001', 0.1],
  ])
  const holdings = merged.model_portfolio?.holdings ?? []
  expect(holdings.map((row) => `${row.market}${row.code}`)).toEqual(['SZ000001', 'SH600000'])
  expect(holdings.find((row) => row.code === '600000')?.name).toBe('new')
  expect(holdings.find((row) => row.code === '000001')?.name).toBe('SZ000001')
  expect(merged.sell_signals ?? []).toHaveLength(1)
  expect(merged.states ?? []).toHaveLength(2)
})
