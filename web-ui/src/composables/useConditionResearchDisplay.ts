import { computed, type Ref } from 'vue'

import type {
  ConditionResearchCandidate,
  ConditionResearchRanking,
  ConditionResearchReport,
  CustomFormulaMetadata,
  FormulaScreenMetadata,
  RankOrder,
  ValueDefinition,
} from '../types'
import {
  conditionHitRate as formatConditionHitRate,
  duplicateSummaryText,
  duplicateTitle as formatDuplicateTitle,
  formatConditionText,
  significanceSummaryText,
  significanceTitle as formatSignificanceTitle,
  topNTitle as formatTopNTitle,
  trialSummaryText,
  validationTrades as formatValidationTrades,
} from '../utils/conditionResearch'

interface ConditionResearchDisplayOptions {
  metadata: Ref<FormulaScreenMetadata | null>
  customMetadata: Ref<CustomFormulaMetadata | null>
  mode: Ref<'preset' | 'custom'>
  form: { significancePermutations: number }
  report: Ref<ConditionResearchReport | null>
  rankingValue: Ref<string>
  rankingOrder: Ref<RankOrder>
  rankingTopN: Ref<number>
}

export function useConditionResearchDisplay(options: ConditionResearchDisplayOptions) {
  const {
    metadata,
    customMetadata,
    mode,
    form,
    report,
    rankingValue,
    rankingOrder,
    rankingTopN,
  } = options

  const availableValues = computed<ValueDefinition[]>(() => (
    mode.value === 'custom'
      ? customMetadata.value?.values ?? []
      : metadata.value?.indicators.flatMap((indicator) => indicator.values ?? []) ?? []
  ))
  // 排序下拉只列能跨股票比较的输出：按收盘价从高到低排序只是「谁股价贵谁排前面」。
  const rankableValues = computed<ValueDefinition[]>(() => (
    availableValues.value.filter((value) => value.rankable === true)
  ))
  // 展示口径的实现在 utils/conditionResearch.ts（纯函数），这里只补上页面上下文：
  // 候选名要看当前可选输出，命中率和门槛类要看当前报告、检验次数看表单。
  function conditionText(candidate: ConditionResearchCandidate): string {
    return formatConditionText(availableValues.value, candidate)
  }

  function duplicateTitle(candidate: ConditionResearchCandidate): string {
    return formatDuplicateTitle(availableValues.value, candidate)
  }

  function conditionHitRate(candidate: ConditionResearchCandidate): string {
    return formatConditionHitRate(report.value, candidate)
  }

  function topNTitle(candidate: ConditionResearchCandidate): string {
    return formatTopNTitle(report.value, candidate)
  }

  function significanceTitle(candidate: ConditionResearchCandidate): string {
    return formatSignificanceTitle(candidate, form.significancePermutations, report.value?.trials)
  }

  function validationTrades(candidate: ConditionResearchCandidate): string {
    return formatValidationTrades(report.value, candidate)
  }

  const rankingReport = computed<ConditionResearchRanking | null>(() => (
    report.value?.ranking ?? null
  ))
  const rankingRecommendation = computed(() => rankingReport.value?.recommended ?? null)
  /** 用户没指定排序指标时，「应用到组合回测」就用研究推荐的那一个。 */
  const effectiveRankingValue = computed(() => (
    rankingValue.value || (rankingRecommendation.value?.value_id ?? '')
  ))
  const effectiveRankOrder = computed<RankOrder>(() => (
    rankingValue.value ? rankingOrder.value : (rankingRecommendation.value?.order ?? rankingOrder.value)
  ))
  /** 日均命中股票数 vs 槽位数：判断这个条件在组合里到底还有没有话语权。 */
  const slotHint = computed<string | null>(() => {
    const totals = report.value?.sample_totals?.buy
    const daily = totals?.daily_hits
    if (daily === null || daily === undefined) return null
    const slots = rankingTopN.value
    const hits = daily.toFixed(1)
    if (daily <= slots) {
      return `日均命中 ${hits} 只，不超过 ${slots} 个槽位：买谁基本由这个条件说了算，排序只是补位时的兜底。`
    }
    if (daily >= slots * 10) {
      const ratio = Math.round(daily / slots)
      return `日均命中 ${hits} 只，是 ${slots} 个槽位的约 ${ratio} 倍：真正决定买谁的是排序规则，这个条件只负责筛掉不合格的。`
    }
    return `日均命中 ${hits} 只、槽位 ${slots} 个：条件和排序共同决定结果，两边都值得调。`
  })

  // 三句摘要的生成逻辑在 utils/conditionResearch（纯函数），页面只负责接上报告。
  const significanceSummary = computed(() => significanceSummaryText(report.value))
  const duplicateSummary = computed(() => duplicateSummaryText(report.value))
  const trialSummary = computed(() => trialSummaryText(report.value))

  return {
    availableValues,
    rankableValues,
    conditionText,
    duplicateTitle,
    conditionHitRate,
    topNTitle,
    significanceTitle,
    validationTrades,
    rankingReport,
    rankingRecommendation,
    effectiveRankingValue,
    effectiveRankOrder,
    slotHint,
    significanceSummary,
    duplicateSummary,
    trialSummary,
  }
}
