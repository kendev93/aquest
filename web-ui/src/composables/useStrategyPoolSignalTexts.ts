import type { Ref } from 'vue'

import type {
  StrategyPoolHolding,
  StrategyPoolJobResult,
  StrategyPoolSignal,
} from '../types'
import { formatSignedPercent } from '../utils/format'
import { formatChinaTimestamp } from '../utils/time'

interface StrategyPoolSignalTextsOptions {
  sellNextTradingDaySymbols: Ref<Set<string>>
  currentHoldingReturns: Ref<Map<string, number | null | undefined>>
  signalResult: Ref<StrategyPoolJobResult | null>
}

/** 策略池持仓、风控退出与时间戳的展示文案。 */
export function useStrategyPoolSignalTexts(options: StrategyPoolSignalTextsOptions) {
  const { sellNextTradingDaySymbols, currentHoldingReturns, signalResult } = options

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
  }
}
