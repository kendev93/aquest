import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import type { StrategyPoolCandidate, StrategyPoolEntry, StrategyPoolSignal } from '../types'
import StrategyPoolEntryTable from './StrategyPoolEntryTable.vue'

const candidate = {
  candidate_id: 'candidate-600000',
  buy_rule: { signals: ['technical.macd'] },
  sell_rule: { signals: ['technical.rsi14'] },
  config: { stop_loss_pct: 0.08 },
  metrics: {
    validation: { annual_return: 0.24, sharpe: 1.35, closed_trades: 12 },
    holdout: { closed_trades: 4 },
    full_period: { total_return: 0.71, annual_return: 0.19, win_rate: 0.55, avg_holding_days: 12.5 },
  },
} as unknown as StrategyPoolCandidate

function entry(code: string, name = `测试${code}`): StrategyPoolEntry {
  return {
    market: 'SH',
    code,
    name,
    manual_overrides: { annual_return: null, sharpe: null },
    active_candidate: candidate,
    active_source: 'automatic',
    status: 'ready',
    created_return: 0.12,
    benchmark: { full_period: { total_return: 0.5 } },
  } as StrategyPoolEntry
}

const buyState = { symbol: 'SH600000', status: 'buy', candidate_id: candidate.candidate_id } as StrategyPoolSignal

function mountTable(overrides: Record<string, unknown> = {}) {
  return mount(StrategyPoolEntryTable, {
    props: {
      entries: [entry('600000')],
      objective: 'annual_return' as const,
      states: [buyState],
      heldKeys: new Set<string>(),
      followKeys: new Set<string>(),
      testid: 'pool',
      ...overrides,
    },
  })
}

describe('StrategyPoolEntryTable', () => {
  it('renders the same 16 columns with prefixed test ids for each scope', () => {
    const wrapper = mountTable()

    expect(wrapper.findAll('thead th')).toHaveLength(16)
    expect(wrapper.get('[data-testid="pool-row-600000"]').text()).toContain('触发买入')
    expect(wrapper.get('[data-testid="pool-entry-benchmark-600000"]').text()).toContain('全段基准 +50.00%')
    expect(wrapper.get('[data-testid="pool-holding-days-600000"]').text()).toContain('12.5 天')
    expect(wrapper.get('[data-testid="pool-detail-600000"]').attributes('href')).toBe(
      '/strategy-pool/SH/600000?objective=annual_return&list=',
    )
    expect(wrapper.get('[data-testid="pool-follow-entry-600000"]').text()).toBe('添加到分组')

    const focus = mountTable({ testid: 'focus' })
    expect(focus.find('[data-testid="focus-row-600000"]').exists()).toBe(true)
    expect(focus.find('[data-testid="pool-row-600000"]').exists()).toBe(false)
  })

  it('shows snapshot holding returns without treating missing values as zero', () => {
    const holdings = new Map([
      ['SH600000', { market: 'SH', code: '600000', holding_return_pct: 0.12 }],
      ['SH600001', { market: 'SH', code: '600001', holding_return_pct: -0.03, status: 'held_stale' }],
    ])
    const wrapper = mountTable({ entries: [entry('600000'), entry('600001'), entry('600002')], holdings, holdingAsOf: '2026-10-01' })
    expect(wrapper.get('[data-testid="pool-holding-return-600000"]').text()).toContain('+12.00%快照截至 2026-10-01')
    expect(wrapper.get('[data-testid="pool-holding-return-600001"]').text()).toContain('-3.00%旧持仓快照')
    expect(wrapper.get('[data-testid="pool-holding-return-600002"]').text()).toBe('—')
  })

  it('marks the full-period metrics with the replay end date', () => {
    // 绩效与基准每天按当前策略回放到最新收盘；标出截至日，避免把「研究那一刻」的数
    // 当成「到今天」的数。旧摘要没有这一块时不标，继续显示研究口径。
    const tracked = { ...entry('600000'), full_period_as_of_date: '2026-10-27' }
    const wrapper = mountTable({ entries: [tracked] })
    expect(wrapper.get('[data-testid="pool-strategy-return-600000"]').text()).toContain(
      '截至 2026-10-27',
    )
    expect(wrapper.get('[data-testid="pool-entry-benchmark-600000"]').text()).toContain(
      '截至 2026-10-27',
    )

    const legacy = mountTable({ entries: [entry('600001')] })
    expect(legacy.get('[data-testid="pool-strategy-return-600001"]').text()).not.toContain('截至')
  })

  it('prints the latest completed close on every row, held or not', () => {
    // 价从行情直接取，不依赖跟踪摘要：空仓、没有信号、甚至还没有跟踪版本的行都得有同一个数。
    const tracked = {
      ...entry('600000'),
      latest_close: 12.34,
      latest_close_date: '2026-10-16',
      tracking_as_of_date: '2026-10-16',
      tracking: { summary: { holding: [] } },
    }
    const flat = mountTable({ entries: [tracked] })
    expect(flat.get('[data-testid="pool-latest-close-600000"]').text()).toBe('12.34')

    const untracked = {
      ...entry('600001'),
      latest_close: 8.5,
      latest_close_date: '2026-10-16',
      tracking: null,
      tracking_status: 'unavailable',
      tracking_as_of_date: null,
    }
    const noVersion = mountTable({ entries: [untracked] })
    // 这一行没有别的日期可对照，所以价的日期直接标出来：停牌很久的票，这个日期本身就是信息。
    expect(noVersion.get('[data-testid="pool-latest-close-600001"]').text()).toBe('8.50价截至 2026-10-16')

    // 价和风控线的判定日期不是一天时，必须把价的日期标出来，不然就是拿今天的价比昨天的线。
    const stale = { ...tracked, tracking_as_of_date: '2026-09-30' }
    const lagging = mountTable({ entries: [stale] })
    expect(lagging.get('[data-testid="pool-latest-close-600000"]').text()).toBe('12.34价截至 2026-10-16')

    // 库里没有这根日线（行情还没同步进来）就留白，不拿别的日期的价凑一个。
    const none = mountTable({ entries: [entry('600000')] })
    expect(none.get('[data-testid="pool-latest-close-600000"]').text()).toBe('—')

    // 持仓行上那个收盘价也不再拿来填空：价只有行情这一份来源。检查点里的价是回放算出来的
    // 历史价，让它冒名「最新收盘」，这一列就重新变成只有持仓中的才有、而且来源不同。
    const heldOnly = {
      ...entry('600002'),
      tracking: { summary: { holding: [{ market: 'SH', code: '600002', close: 9.9 }] } },
    }
    const noProjection = mountTable({ entries: [heldOnly] })
    expect(noProjection.get('[data-testid="pool-latest-close-600002"]').text()).toBe('—')
  })

  it('carries the list context into the detail link so 返回 restores the table state', () => {
    const wrapper = mountTable({ listContext: 'objective=sharpe&page=3' })

    expect(wrapper.get('[data-testid="pool-detail-600000"]').attributes('href'))
      .toBe('/strategy-pool/SH/600000?objective=annual_return&list=objective%3Dsharpe%26page%3D3')
  })

  it('shows sort buttons only for the sortable market table', () => {
    const sortable = mountTable()
    expect(sortable.findAll('thead button')).toHaveLength(10)
    expect(sortable.get('thead button').text()).toContain('基准涨跌')

    const fixed = mountTable({ sortable: false, sortColumn: 'win_rate' as const })
    expect(fixed.findAll('thead button')).toHaveLength(0)
    expect(fixed.get('thead').text()).toContain('平均持仓')
  })

  it('marks the active sort direction on one column and hints the next click', () => {
    const descending = mountTable({ sortColumn: 'sharpe' as const, sortDirection: 'desc' as const })
    expect(descending.get('[data-testid="pool-sort-sharpe"]').text()).toBe('夏普 ↓')
    expect(descending.get('[data-testid="pool-sort-sharpe"]').attributes('title'))
      .toBe('当前按夏普从高到低排序；点击改为低→高，再点取消排序回到按状态分组')
    // 非活动列不带方向箭头，但提示里说明三态循环怎么走。
    expect(descending.get('[data-testid="pool-sort-annual_return"]').text()).toBe('年化')
    expect(descending.get('[data-testid="pool-sort-annual_return"]').attributes('title'))
      .toBe('点击按年化从高到低排序；再点改为低→高，第三次取消排序')

    const ascending = mountTable({ sortColumn: 'sharpe' as const, sortDirection: 'asc' as const })
    expect(ascending.get('[data-testid="pool-sort-sharpe"]').text()).toBe('夏普 ↑')
    expect(ascending.get('[data-testid="pool-sort-sharpe"]').attributes('title'))
      .toBe('当前按夏普从低到高排序；点击取消排序，回到按状态分组')

    // 取消排序回到 status 档：所有列头都不再显示箭头。
    const unsorted = mountTable({ sortColumn: 'status' as const, sortDirection: 'asc' as const })
    expect(unsorted.get('[data-testid="pool-sort-sharpe"]').text()).toBe('夏普')
  })

  it('marks followed rows and emits the row the user acted on', async () => {
    const wrapper = mountTable({ followKeys: new Set(['SH600000']) })

    expect(wrapper.get('[data-testid="pool-follow-entry-600000"]').text()).toBe('管理分组')
    expect(wrapper.get('[data-testid="pool-follow-entry-600000"]').attributes('title'))
      .toBe('管理 SH 600000 的关注分组')

    await wrapper.get('[data-testid="pool-follow-entry-600000"]').trigger('click')
    await wrapper.get('[data-testid="pool-rerun-entry-600000"]').trigger('click')
    await wrapper.get('thead button').trigger('click')

    expect(wrapper.emitted('toggleFollow')?.[0]?.[0]).toMatchObject({ code: '600000' })
    expect(wrapper.emitted('rerun')?.[0]?.[0]).toMatchObject({ code: '600000' })
    expect(wrapper.emitted('sort')?.[0]).toEqual(['benchmark_return'])
  })

  it('only offers the one-click unfollow inside the focus list', async () => {
    const pool = mountTable()
    expect(pool.find('[data-testid="pool-remove-focus-600000"]').exists()).toBe(false)

    const focus = mountTable({ testid: 'focus', focusList: true, followKeys: new Set(['SH600000']) })
    const remove = focus.get('[data-testid="focus-remove-focus-600000"]')
    expect(remove.text()).toBe('移除关注')
    expect(remove.attributes('title')).toContain('所有分组')
    await remove.trigger('click')
    expect(focus.emitted('removeFocus')?.[0]?.[0]).toMatchObject({ code: '600000' })
  })

  it('disables rerun while a task owns the worker and keeps the queue label', () => {
    const wrapper = mountTable({
      busy: true,
      busyIntent: 'full',
      queuedSymbol: 'SH600000',
    })

    const rerun = wrapper.get('[data-testid="pool-rerun-entry-600000"]')
    expect((rerun.element as HTMLButtonElement).disabled).toBe(true)
    expect(rerun.text()).toBe('排队中')
    expect(rerun.attributes('title')).toBe('该标的已排队重跑')
  })

  it('shows the post-launch excess against its own benchmark window', () => {
    const withWindow = {
      ...entry('600000'),
      post_launch_return: 0.082,
      post_launch_benchmark_return: 0.031,
      post_launch_days: 90,
      post_launch_has_data: true,
      tracking_as_of_date: '2026-11-03',
    }
    const wrapper = mountTable({ entries: [withWindow] })
    const cell = wrapper.get('[data-testid="pool-post-launch-excess-600000"]')
    // 单元格只给减出来的差额，减掉的那两项写进悬停明细，省掉两个并列列。
    expect(cell.text()).toContain('+5.10%')
    expect(cell.attributes('title'))
      .toBe('上线后 +8.20% · 同期买入持有 +3.10% · 超额 +5.10% · 90 个交易日 · 截至 2026-11-03')
    // 窗口够用就不再标天数。
    expect(wrapper.find('[data-testid="pool-post-launch-note-600000"]').exists()).toBe(false)

    const short = mountTable({ entries: [{ ...withWindow, post_launch_days: 12 }] })
    // 不满 60 个交易日和后端「上线后衰减」判定同门槛：数字照给，但标明窗口太短。
    expect(short.get('[data-testid="pool-post-launch-note-600000"]').text()).toBe('仅 12 个交易日')
  })

  it('keeps a missing post-launch window out of the numbers instead of showing zero', () => {
    // 创建之后还没有新行情时后端给的上线后收益是 0，那是「还没跑」不是平盘；
    // 显示成 0.00% 会让整池看起来都像跑过却没赚钱，所以这里必须是占位符并写明原因。
    const noWindow = {
      ...entry('600000'),
      post_launch_return: 0,
      post_launch_benchmark_return: 0,
      post_launch_has_data: false,
    }
    const wrapper = mountTable({ entries: [noWindow] })
    const cell = wrapper.get('[data-testid="pool-post-launch-excess-600000"]')
    expect(cell.text()).toContain('—')
    expect(wrapper.get('[data-testid="pool-post-launch-note-600000"]').text()).toBe('上线后还没有新行情')
    expect(cell.attributes('title')).toBe('这一版策略创建之后还没有新行情，还没有上线后窗口')
  })

  it('sorts the post-launch column and explains its window in the header', async () => {
    const wrapper = mountTable()
    const header = wrapper.get('[data-testid="pool-sort-post_launch_excess"]')
    expect(header.text()).toContain('上线后超额')
    // 列头要自己说清窗口口径，否则它和「创建至今收益」看着像在讲同一件事。
    expect(wrapper.get('thead th[title*="上线后收益"]').attributes('title'))
      .toContain('不满 60 个交易日会标出天数')

    await header.trigger('click')
    expect(wrapper.emitted('sort')?.[0]).toEqual(['post_launch_excess'])
  })

  it('renders the empty row with the caller wording across all columns', () => {
    const wrapper = mountTable({ entries: [], emptyText: '策略池为空，开始全市场研究后会逐只写入候选。' })

    const empty = wrapper.get('[data-testid="pool-entry-empty"]')
    expect(empty.text()).toContain('策略池为空')
    expect(empty.attributes('colspan')).toBe('16')
  })

  it('prints the risk lines of a held symbol under its status column', () => {
    const held = entry('600000')
    held.tracking = {
      summary: {
        holding: [{
          market: 'SH',
          code: '600000',
          stop_loss_price: 9,
          trailing_stop_price: 11.4,
          take_profit_price: null,
          risk_level_as_of: '2026-10-16',
          pending_exit_reason: null,
          pending_exit_signal_date: null,
          pending_exit_risk_trigger: null,
          max_hold_days: 20,
          max_hold_days_left: 9,
          max_hold_expiry_date: null,
        }],
      },
    }

    const wrapper = mountTable({ entries: [held], heldKeys: new Set(['SH600000']) })
    // 未启用的止盈线留空而不是显示 0；到期那根还没走出来就只报剩余交易日。
    expect(wrapper.get('[data-testid="pool-holding-risk-600000"]').text()).toBe(
      '止损 9.00 · 移动止盈 11.40（截至 2026-10-16 收盘） · 还剩 9 个交易日到期',
    )

    const noSnapshot = mountTable({ entries: [entry('600001')], heldKeys: new Set(['SH600001']) })
    expect(noSnapshot.find('[data-testid="pool-holding-risk-600001"]').exists()).toBe(false)
  })

  it('collapses a research failure into one label with the raw reason in the tooltip', () => {
    // 后端把整段异常（含底层 traceback）存进 last_error，直接铺在单元格里会把表格撑成
    // 一堵墙；表格里只需要知道这只没搜出结果，原因悬停看。
    const failed = entry('600010')
    failed.active_candidate = null
    failed.status = 'failed'
    failed.last_error = '行情数据库当前被其它进程占用或存在瞬态 I/O 错误，请稍后重试；底层错误：Traceback ... psycopg.OperationalError: IO'

    const wrapper = mountTable({ entries: [failed] })
    const cell = wrapper.get('[data-testid="pool-entry-error-600010"]')
    expect(cell.text()).toBe('策略搜索失败 · 悬停查看原因')
    expect(cell.attributes('title')).toContain('psycopg.OperationalError')
    expect(wrapper.get('[data-testid="pool-row-600010"]').text()).not.toContain('Traceback')
  })
})
