import { computed, ref, type Ref } from 'vue'

import type {
  StrategyPoolHolding,
  StrategyPoolJobResult,
  StrategyPoolSignal,
} from '../types'
import { formatSignedPercent } from '../utils/format'
import { formatChinaTimestamp } from '../utils/time'
import type { SellPanelItem } from './useStrategyPoolSignalView'

interface StrategyPoolSignalPanelOptions {
  signalResult: Ref<StrategyPoolJobResult | null>
}

export function useStrategyPoolSignalPanels(options: StrategyPoolSignalPanelOptions) {
  const { signalResult } = options

  const ruleSellSignals = computed(() => signalResult.value?.sell_signals ?? [])
  const sellNextTradingDaySymbols = computed(() => new Set([
    ...ruleSellSignals.value.map((item) => item.symbol),
  ]))
  const currentHoldings = computed<StrategyPoolHolding[]>(
    () => signalResult.value?.holding_scope === 'per_stock_strategy'
      && signalResult.value.model_portfolio?.available !== false
      ? signalResult.value.model_portfolio?.holdings ?? []
      : [],
  )
  // 风控在触发日收盘就出信号，下一交易日开盘才成交：成交前它只挂在持仓行的
  // pending_exit_* 上；已成交的历史退出记录不属于当天待执行信号。
  const pendingRiskSellSignals = computed<Array<Record<string, unknown>>>(() => currentHoldings.value
    // held_stale 是没参与本轮回放的旧快照：次日是否已经成交无法确认，不能当作当天待成交信号。
    .filter((holding) => holding.status !== 'held_stale'
      && (holding.pending_exit_reason || holding.pending_exit_risk_trigger)
      && (!holding.pending_exit_signal_date || holding.pending_exit_signal_date === signalResult.value?.as_of_date))
    .map((holding) => ({
      market: holding.market,
      code: holding.code,
      name: holding.name ?? '',
      signal_date: holding.pending_exit_signal_date ?? signalResult.value?.as_of_date ?? '',
      pending: true,
      risk_trigger: holding.pending_exit_risk_trigger ?? '',
      reason: holding.pending_exit_reason ?? '',
      holding_return_pct: holding.holding_return_pct,
    })))
  // 当前持仓：模拟盘补位不会买入已持仓的标的，触发买入面板也按同一口径过滤。
  const heldSymbols = computed(() => new Set(
    currentHoldings.value.map((holding) => `${holding.market}${holding.code}`),
  ))
  // 两个面板默认都只显示可执行的信号：买入隐藏已持仓，卖出隐藏未持仓。
  // 持仓快照不完整时不能过滤，否则会把实际已持仓的标的当成新开仓机会。
  const holdingFilterAvailable = computed(() =>
    signalResult.value?.holding_snapshot_complete === true
    && signalResult.value?.holding_scope === 'per_stock_strategy'
    && signalResult.value?.model_portfolio?.available !== false,
  )
  const showHeldBuySignals = ref(false)
  const showUnheldSellSignals = ref(false)
  // 当天卖出优先：成交于今天但前一交易日触发的风控退出不屏蔽今天的新买入。
  const buySignals = computed(() => {
    const asOf = signalResult.value?.as_of_date ?? ''
    const excluded = new Set(ruleSellSignals.value.map((signal) => signal.symbol))
    for (const signal of pendingRiskSellSignals.value) {
      if (!signal.signal_date || signal.signal_date === asOf) excluded.add(`${signal.market}${signal.code}`)
    }
    const held = holdingFilterAvailable.value && !showHeldBuySignals.value
      ? heldSymbols.value
      : new Set<string>()
    return (signalResult.value?.buy_signals ?? []).filter(
      (signal) => !excluded.has(signal.symbol) && !held.has(signal.symbol),
    )
  })
  // 被过滤掉的已持仓买入信号数量：面板上要说明它们去哪了，否则数量变化不可解释。
  const heldBuyCount = computed(() => {
    if (!holdingFilterAvailable.value || showHeldBuySignals.value) return 0
    const held = heldSymbols.value
    return (signalResult.value?.buy_signals ?? []).filter((signal) => held.has(signal.symbol)).length
  })
  const buySignalsEmptyText = computed(() => {
    if (!signalResult.value) return '选择目标后点击“刷新最新交易日信号”，扫描最新完整行情日。'
    if (heldBuyCount.value > 0 && !buySignals.value.length) {
      return `当前触发买入的 ${heldBuyCount.value} 只均已持仓，没有新的开仓机会。`
    }
    return signalResult.value.buy_signals?.length
      ? '当前没有可执行的买入信号（同日卖出优先）。'
      : '当前没有股票触发买入规则。'
  })
  // 卖出规则是对每根 K 线独立求值的，空仓时也可能成立；面板默认只列可执行的卖出，
  // 与买入面板同一口径。归档里的卖出信号不能跟着过滤：模拟盘的持仓和逐股账户
  // 不是同一份，它可能正持有这只票，仍需要这条卖出信号来离场。
  const executableSellSignals = computed(() => {
    if (!holdingFilterAvailable.value || showUnheldSellSignals.value) return ruleSellSignals.value
    const held = heldSymbols.value
    return ruleSellSignals.value.filter((signal) => held.has(signal.symbol))
  })
  const unheldSellCount = computed(() => {
    if (!holdingFilterAvailable.value || showUnheldSellSignals.value) return 0
    return ruleSellSignals.value.length - executableSellSignals.value.length
  })
  const riskSellSignals = pendingRiskSellSignals
  const sellPanelItems = computed<SellPanelItem[]>(() => {
    // 同一标的同一天既触发卖出规则、又触发风控退出时，执行上只是一笔清仓；
    // 面板合并成一行，把风控原因挂在卖出规则行上，避免同一只票出现两条卖出。
    const riskBySymbol = new Map(
      riskSellSignals.value.map((signal) => [
        `${String(signal.market ?? '')}${String(signal.code ?? '')}`,
        signal,
      ]),
    )
    const ruleItems = executableSellSignals.value.map((signal) => {
      const risk = riskBySymbol.get(signal.symbol)
      return {
        kind: 'rule' as const,
        key: `rule-${signal.symbol}`,
        signal,
        riskReason: risk ? String(risk.reason ?? '') : '',
      }
    })
    const ruleSymbols = new Set(executableSellSignals.value.map((signal) => signal.symbol))
    const riskItems = riskSellSignals.value
      .filter((signal) => !ruleSymbols.has(`${String(signal.market ?? '')}${String(signal.code ?? '')}`))
      .map((signal, index) => ({
        kind: 'risk' as const,
        key: `risk-${String(signal.market ?? '')}-${String(signal.code ?? '')}-${String(
          signal.date ?? (signal.pending === true ? 'pending' : index),
        )}`,
        signal,
        target: {
          market: signal.market === 'SZ' ? 'SZ' as const : 'SH' as const,
          code: String(signal.code ?? ''),
          name: typeof signal.name === 'string' ? signal.name : '',
        },
      }))
    return [...ruleItems, ...riskItems]
  })
  const sellPanelEmptyText = computed(() => {
    if (!signalResult.value) return '信号扫描会同时检查卖出规则，并复核逐股策略的风控退出。'
    if (unheldSellCount.value > 0 && !sellPanelItems.value.length) {
      return `当前触发卖出的 ${unheldSellCount.value} 只均未持仓，没有可执行的卖出。`
    }
    return '当前没有卖出条件或持仓风控退出信号。'
  })
  const currentHoldingReturns = computed(() => new Map(
    currentHoldings.value.map((holding) => [
      `${holding.market}${holding.code}`,
      holding.holding_return_pct,
    ]),
  ))
  const holdingSnapshots = computed(() => new Map(
    currentHoldings.value.map((holding) => [`${holding.market}${holding.code}`, holding]),
  ))
  const signalAsOf = computed(() => signalResult.value?.as_of_date ?? '')
  const signalLag = computed(() => signalResult.value?.data_lag ?? null)

  // 风控退出也是一条当日卖出信号（触发日收盘，下一交易日开盘成交），把它并进状态列：
  // 触发买入时状态升级为买卖均触发，无规则信号的持仓/空仓显示卖出。持仓徽章另由
  // heldSymbols 给出，所以同一行能同时看到「持仓中」「触发买入」「触发卖出」。
  const signalStates = computed<StrategyPoolSignal[]>(() => {
    const states = signalResult.value?.states ?? []
    const riskSellKeys = new Set(riskSellSignals.value.map(
      (signal) => `${String(signal.market ?? '')}${String(signal.code ?? '')}`,
    ))
    if (!riskSellKeys.size) return states
    return states.map((state) => {
      if (!riskSellKeys.has(state.symbol)) return state
      if (state.status === 'buy') return { ...state, status: 'buy_sell' }
      if (state.status === 'flat' || state.status === 'held') return { ...state, status: 'sell' }
      return state
    })
  })

  function holdingStatus(holding: StrategyPoolHolding): string {
    // 风控挂单是昨收判定、今开成交，还没成交前它仍是持仓，标签要说清是哪条线触发的。
    const exitLabel = holding.pending_exit_reason
      ? `今日触发${holding.pending_exit_reason} · 下一交易日开盘卖出`
      : sellNextTradingDaySymbols.value.has(`${holding.market}${holding.code}`)
        ? '今日触发卖出 · 下一交易日卖出'
        : '当前持仓中'
    const holdingReturn = typeof holding.holding_return_pct === 'number'
      && Number.isFinite(holding.holding_return_pct)
      ? `当前持仓收益 ${formatSignedPercent(holding.holding_return_pct)}`
      : ''
    return holdingReturn ? `${holdingReturn} · ${exitLabel}` : exitLabel
  }

  function incompleteHoldingsWarning(): string {
    const result = signalResult.value
    const portfolio = result?.model_portfolio
    const reason = portfolio?.reason ? ` ${portfolio.reason}` : ''
    if (typeof portfolio?.failed_symbols === 'number' && portfolio.failed_symbols > 0) {
      return `逐股持仓回放有 ${portfolio.failed_symbols} 个标的未能确认，结果不完整；当前仅展示已确认的持仓。${reason}`
    }
    if (typeof portfolio?.failed_batches === 'number' && portfolio.failed_batches > 0) {
      return `逐股持仓回放有 ${portfolio.failed_batches} 个批次失败，结果不完整；当前仅展示已确认的持仓。${reason}`
    }
    if (result?.signal_target) {
      return '这是单股增量结果，尚未覆盖全市场；当前仅展示已确认的持仓，请刷新最新交易日信号查看完整持仓。'
    }
    return '结果不完整，当前仅展示已确认的持仓；请刷新最新交易日信号查看完整持仓。'
  }

  function holdingReturnText(signal: StrategyPoolSignal): string {
    const value = currentHoldingReturns.value.get(signal.symbol)
    return typeof value === 'number' && Number.isFinite(value)
      ? `当前持仓收益 ${formatSignedPercent(value)}`
      : ''
  }

  function riskExitReturnText(signal: Record<string, unknown>): string {
    if (signal.pending === true) {
      const current = signal.holding_return_pct
      return typeof current === 'number' && Number.isFinite(current)
        ? `当前持仓收益 ${formatSignedPercent(current)}`
        : ''
    }
    const value = signal.trade_return_pct
    return typeof value === 'number' && Number.isFinite(value)
      ? `本次持仓收益 ${formatSignedPercent(value)}`
      : ''
  }

  /** 风控退出行的出处：哪一天的收盘碰到哪条线、成交了没有，状态要写清。 */
  function riskExitFilledText(signal: Record<string, unknown>): string {
    const reason = (typeof signal.reason === 'string' && signal.reason)
      || (typeof signal.risk_trigger === 'string' && signal.risk_trigger)
      || '风控'
    const trigger = typeof signal.signal_date === 'string' && signal.signal_date
      ? `${signal.signal_date} 收盘`
      : '前一交易日收盘'
    if (signal.pending === true) return `${trigger}触发${reason} · 下一交易日开盘待成交`
    const filled = typeof signal.date === 'string' && signal.date ? `${signal.date} 开盘` : '今日开盘'
    return `${trigger}触发${reason} · ${filled}已成交`
  }

  // created_at 是裸 UTC（后端 `_now()` 落库前把 tzinfo 去掉了），必须显式按东八区展示。
  // 以前直接 `new Date(串).toLocaleString('zh-CN')` 会按浏览器时区解释，同一个
  // job.created_at 在本页和别的页面能差出 8 小时。
  function formatTimestamp(value: unknown): string {
    if (typeof value === 'number') {
      return Number.isFinite(value)
        ? formatChinaTimestamp(new Date(value * 1000).toISOString())
        : '—'
    }
    return formatChinaTimestamp(value)
  }

  return {
    holdingStatus,
    incompleteHoldingsWarning,
    holdingReturnText,
    riskExitReturnText,
    riskExitFilledText,
    formatTimestamp,
    ruleSellSignals,
    sellNextTradingDaySymbols,
    currentHoldings,
    pendingRiskSellSignals,
    heldSymbols,
    holdingFilterAvailable,
    showHeldBuySignals,
    showUnheldSellSignals,
    buySignals,
    heldBuyCount,
    buySignalsEmptyText,
    executableSellSignals,
    unheldSellCount,
    riskSellSignals,
    sellPanelItems,
    sellPanelEmptyText,
    currentHoldingReturns,
    holdingSnapshots,
    signalAsOf,
    signalLag,
    signalStates,
  }
}
