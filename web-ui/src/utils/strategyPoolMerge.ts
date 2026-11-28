import type {
  StrategyPoolHolding,
  StrategyPoolJobResult,
  StrategyPoolObjective,
  StrategyPoolSignal,
} from '../types'

/**
 * 把单只股票的增量信号结果并回全市场结果。
 *
 * 增量任务只应更新目标标的：历史上单只任务会把其他标的的缓存摘要也带进结果，
 * 这里只取目标行，避免整块榜单被重复追加。`update` 里其他标的的行一律忽略，
 * 以全市场基线为准。
 */
export function mergeSignalResult(
  previous: StrategyPoolJobResult,
  update: StrategyPoolJobResult,
  target: { market: 'SH' | 'SZ'; code: string },
  objective: StrategyPoolObjective,
): StrategyPoolJobResult {
  const targetSymbol = `${target.market}${target.code}`
  const mergeRows = (
    before: StrategyPoolSignal[] | undefined,
    after: StrategyPoolSignal[] | undefined,
  ) => {
    const rows = new Map<string, StrategyPoolSignal>()
    for (const item of before ?? []) {
      if (item.symbol !== targetSymbol) rows.set(item.symbol, item)
    }
    for (const item of after ?? []) {
      if (item.symbol === targetSymbol) rows.set(item.symbol, item)
    }
    return [...rows.values()].sort((left, right) => {
      const leftScore = left[objective] ?? Number.NEGATIVE_INFINITY
      const rightScore = right[objective] ?? Number.NEGATIVE_INFINITY
      return rightScore - leftScore || left.symbol.localeCompare(right.symbol)
    })
  }
  const mergePositions = (
    before: StrategyPoolHolding[] | undefined,
    after: StrategyPoolHolding[] | undefined,
  ) => {
    const rows = new Map<string, StrategyPoolHolding>()
    for (const item of before ?? []) {
      const key = `${item.market}${item.code}`
      if (key !== targetSymbol) rows.set(key, item)
    }
    for (const item of after ?? []) {
      const key = `${item.market}${item.code}`
      if (key === targetSymbol) rows.set(key, item)
    }
    return [...rows.values()]
  }
  const mergeRiskExits = (
    before: Array<Record<string, unknown>> | undefined,
    after: Array<Record<string, unknown>> | undefined,
  ) => {
    const rows = new Map<string, Record<string, unknown>>()
    const keyOf = (item: Record<string, unknown>) =>
      `${String(item.market ?? '')}${String(item.code ?? '')}`
    for (const item of before ?? []) {
      if (keyOf(item) !== targetSymbol) rows.set(keyOf(item), item)
    }
    for (const item of after ?? []) {
      if (keyOf(item) === targetSymbol) rows.set(keyOf(item), item)
    }
    return [...rows.values()]
  }
  const previousPortfolio = previous.model_portfolio ?? {}
  const updatedPortfolio = update.model_portfolio ?? {}
  const canMergeCompleteHoldings = previous.holding_scope === 'per_stock_strategy'
    && previous.holding_snapshot_complete === true
    && updatedPortfolio.holding_scope === 'per_stock_strategy'
  const targetReplayAvailable = updatedPortfolio.available !== false
  const holdings = canMergeCompleteHoldings
    ? targetReplayAvailable
      ? mergePositions(previousPortfolio.holdings, updatedPortfolio.holdings)
      : previousPortfolio.holdings ?? []
    : updatedPortfolio.holding_scope === 'per_stock_strategy'
      ? updatedPortfolio.holdings ?? []
      : []
  const riskExitSignals = mergeRiskExits(
    canMergeCompleteHoldings && targetReplayAvailable ? previousPortfolio.risk_exit_signals : [],
    targetReplayAvailable ? updatedPortfolio.risk_exit_signals : [],
  )
  const previousCurrentState = previousPortfolio.current_state ?? {}
  const updatedCurrentState = updatedPortfolio.current_state ?? {}
  return {
    ...previous,
    ...update,
    holding_scope: 'per_stock_strategy',
    holding_snapshot_complete: canMergeCompleteHoldings,
    buy_signals: mergeRows(previous.buy_signals, update.buy_signals),
    sell_signals: mergeRows(previous.sell_signals, update.sell_signals),
    states: mergeRows(previous.states, update.states),
    model_portfolio: {
      ...previousPortfolio,
      ...updatedPortfolio,
      available: Boolean(previousPortfolio.available || updatedPortfolio.available),
      holdings,
      risk_exit_signals: riskExitSignals,
      current_state: {
        ...previousCurrentState,
        ...updatedCurrentState,
        holdings,
      },
    },
  }
}
