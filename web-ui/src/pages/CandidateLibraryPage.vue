<script setup lang="ts">
import PageIntro from '../components/PageIntro.vue'
import { computed, onMounted, ref, watch } from 'vue'

import { getConditionResearchHistory } from '../api/conditionResearch'
import {
  deleteCandidate,
  fetchCandidates,
  fetchPublishPreview,
  publishCandidate,
  updateCandidateStatus,
} from '../api/candidateLibrary'
import { fetchMetadata } from '../api/formulaScreen'
import { ApiError, describeError } from '../api/client'
import TermHint from '../components/TermHint.vue'
import type {
  CandidateLibraryItem,
  CandidatePublishPreview,
  CandidateStatus,
  FormulaScreenMetadata,
} from '../types'
import {
  availableActions,
  evidenceRows,
  previewNeedsExit,
  previewNeedsRanking,
  publishBlockedReason,
  publishWarningText,
  sideLabel,
  significanceTone,
  significanceText,
  statusLabel,
  statusTone,
  studyRangeText,
  studyScaleText,
} from '../utils/candidateLibrary'
import { CONDITION_RESEARCH_RESTORE_KEY } from '../utils/handoffKeys'
import AppTopbar from '../components/AppTopbar.vue'

/** 候选库的「载入复测」：把来源研究的整份输入搬到条件研究页。走 storage 不走 URL 参数。 */
const RESTORE_KEY = CONDITION_RESEARCH_RESTORE_KEY

const FILTERS: { key: '' | CandidateStatus; label: string }[] = [
  { key: '', label: '全部' },
  { key: 'pending', label: '待定' },
  { key: 'adopted', label: '已采纳' },
  { key: 'rejected', label: '已否决' },
  { key: 'published', label: '已发布' },
]

const items = ref<CandidateLibraryItem[]>([])
const filter = ref<'' | CandidateStatus>('')
const loading = ref(false)
const message = ref('')
const messageIsError = ref(false)
const metadata = ref<FormulaScreenMetadata | null>(null)

const expandedId = ref('')
const preview = ref<CandidatePublishPreview | null>(null)
const previewLoading = ref(false)
const publishName = ref('')
const rankingValue = ref('')
const stopLossPct = ref<number | null>(null)
const publishing = ref(false)
const publishResult = ref('')
const restoringId = ref('')

const mutationBusy = ref(false)
const query = ref('')
const page = ref(1)
const filteredItems = computed(() => {
  const keyword = query.value.trim().toLowerCase()
  return items.value.filter((item) => !keyword
    || `${item.label} ${item.note} ${item.source_history_id}`.toLowerCase().includes(keyword))
})
const pageCount = computed(() => Math.max(1, Math.ceil(filteredItems.value.length / 20)))
const visibleItems = computed(() => filteredItems.value.slice((page.value - 1) * 20, page.value * 20))
watch([items, query], () => { page.value = 1 })

const rankableValues = computed(() => (
  metadata.value?.indicators.flatMap((indicator) => indicator.values ?? [])
    .filter((value) => value.rankable === true) ?? []
))
const needsRanking = computed(() => previewNeedsRanking(preview.value))
const needsExit = computed(() => previewNeedsExit(preview.value))

function showMessage(text: string, isError = false): void {
  message.value = text
  messageIsError.value = isError
}

function apiMessage(error: unknown): string {
  return describeError(error, { fallback: '候选库请求失败，请稍后重试。' })
}

let listVersion = 0
let previewVersion = 0

async function load(): Promise<void> {
  const version = ++listVersion
  loading.value = true
  try {
    const completed = await fetchCandidates(filter.value || undefined)
    if (version === listVersion) items.value = completed
  } catch (error) {
    if (version === listVersion) showMessage(apiMessage(error), true)
  } finally {
    if (version === listVersion) loading.value = false
  }
}

async function applyFilter(key: '' | CandidateStatus): Promise<void> {
  previewVersion += 1
  previewLoading.value = false
  filter.value = key
  expandedId.value = ''
  preview.value = null
  await load()
}

/**
 * 把候选带回它来源的那次研究：取出当时的完整输入，交给条件研究页还原表单。
 *
 * 失败必须说清是哪一种——历史只留最近若干条，来源研究被淘汰是很常见的，而"点了没反应"
 * 会让人以为功能坏了。这种情况明确提示，绝不静默。
 */
async function restoreResearch(item: CandidateLibraryItem): Promise<void> {
  if (restoringId.value) return
  restoringId.value = item.candidate_id
  try {
    const request = item.evidence.source_request ?? (await getConditionResearchHistory(item.source_history_id)).request
    sessionStorage.setItem(RESTORE_KEY, JSON.stringify(request))
    window.location.href = '/condition-research'
  } catch (error) {
    const gone = error instanceof ApiError && error.status === 404
    showMessage(
      gone
        ? `来源研究 ${item.source_history_id.slice(0, 8)} 的历史记录已被淘汰，无法还原配置。`
        : `还原失败：${apiMessage(error)}`,
      true,
    )
    restoringId.value = ''
  }
}

async function changeStatus(item: CandidateLibraryItem, status: CandidateStatus): Promise<void> {
  if (mutationBusy.value || publishing.value) return
  mutationBusy.value = true
  try {
    await updateCandidateStatus(item.candidate_id, { status })
    const withdrawn = item.status === 'published' && status === 'adopted'
    showMessage(
      withdrawn
        ? '已撤回发布：由它生成的策略一并删除，候选回到「已采纳」。'
        : `已更新为「${statusLabel(status)}」。`,
    )
    expandedId.value = ''
    preview.value = null
    await load()
  } catch (error) {
    showMessage(apiMessage(error), true)
  } finally {
    mutationBusy.value = false
  }
}

async function remove(item: CandidateLibraryItem): Promise<void> {
  if (mutationBusy.value || publishing.value) return
  mutationBusy.value = true
  try {
    const deleted = await deleteCandidate(item.candidate_id)
    showMessage(deleted.deleted ? '已删除这条候选。' : '候选已变化或不存在。')
    await load()
  } catch (error) {
    showMessage(apiMessage(error), true)
  } finally {
    mutationBusy.value = false
  }
}

/** 展开发布区时先把"将要写什么"取回来——确认是看见了才确认，不是点了就算。 */
async function openPublish(item: CandidateLibraryItem): Promise<void> {
  const version = ++previewVersion
  previewLoading.value = false
  if (expandedId.value === item.candidate_id) {
    expandedId.value = ''
    preview.value = null
    return
  }
  expandedId.value = item.candidate_id
  publishResult.value = ''
  publishName.value = `${item.label}｜策略`
  rankingValue.value = ''
  stopLossPct.value = null
  preview.value = null
  previewLoading.value = true
  try {
    const completed = await fetchPublishPreview(item.candidate_id)
    if (version !== previewVersion || expandedId.value !== item.candidate_id) return
    preview.value = completed
    // 缺离场规则时给个常见的起点，但必须让人看见并可以改——不是替他决定。
    if (previewNeedsExit(preview.value)) stopLossPct.value = 10
  } catch (error) {
    if (version === previewVersion) showMessage(apiMessage(error), true)
  } finally {
    if (version === previewVersion) previewLoading.value = false
  }
}

function blockedReason(item: CandidateLibraryItem): string {
  const reason = publishBlockedReason(
    item,
    expandedId.value === item.candidate_id ? preview.value : null,
  )
  if (!reason) return preview.value ? '' : '请先读取发布预览。'
  if (item.status !== 'adopted' || !preview.value) return reason
  return preview.value.blockers.find((blocker) => {
    if (needsRanking.value && rankingValue.value && /排序/.test(blocker)) return false
    if (needsExit.value && stopLossPct.value !== null && stopLossPct.value > 0
      && stopLossPct.value < 100 && /离场|卖出规则/.test(blocker)) return false
    return true
  }) ?? ''
}

async function confirmPublish(item: CandidateLibraryItem): Promise<void> {
  if (publishing.value || mutationBusy.value || expandedId.value !== item.candidate_id
    || previewLoading.value || blockedReason(item) || !publishName.value.trim()) return
  publishing.value = true
  try {
    const outcome = await publishCandidate(item.candidate_id, {
      name: publishName.value.trim(),
      ranking_value: rankingValue.value || null,
      stop_loss_pct: stopLossPct.value === null ? null : stopLossPct.value / 100,
    })
    publishResult.value = outcome.message
    showMessage(outcome.message)
    expandedId.value = ''
    preview.value = null
    await load()
  } catch (error) {
    showMessage(apiMessage(error), true)
  } finally {
    publishing.value = false
  }
}

onMounted(async () => {
  await load()
  // 排序下拉只在"这次研究没指定排序规则"时才用得上，但仍然一并取回来：等用户
  // 打开发布区再去取，按钮就会先灰一段时间，看起来像坏了。
  try {
    metadata.value = await fetchMetadata()
  } catch {
    metadata.value = null
  }
})
</script>

<template>
  <div class="screen-page candidate-library-page" data-testid="candidate-library-page">
    <AppTopbar />

    <main class="content-shell">
      <PageIntro
        eyebrow="CANDIDATE LIBRARY"
        note-label="为什么单独存一份"
        guide-key="candidate-library"
      >
        <template #title>候选库<TermHint term="candidateLibrary" /></template>
        <template #copy>
          研究挖出来的候选条件存在这里，带它当时的证据快照和你的表态。
          <strong>发布必须由你确认，且发布后永远是离线的。</strong>
          <TermHint term="adoptVsPublish" />
        </template>
        <p>
          研究历史的候选编号只在一次报告里有效，而历史只留最近 20 条。
          所以入库时把证据整份复制进来——它不回指历史记录，也就不会跟着消失。
        </p>
      </PageIntro>

      <section class="panel">
        <div class="panel-head">
          <h2>候选（{{ items.length }}）</h2>
          <div class="preset-toolbar" data-testid="candidate-filters">
            <button
              v-for="option in FILTERS"
              :key="option.key"
              class="text-button"
              type="button"
              :class="{ 'filter-active': filter === option.key }"
              :data-testid="'candidate-filter-' + (option.key || 'all')"
              @click="applyFilter(option.key)"
            >{{ option.label }}</button>
          </div>
        </div>

        <p v-if="message" :class="messageIsError ? 'field-error' : 'scope-helper'" data-testid="candidate-message">
          {{ message }}
        </p>
        <label>搜索候选 <input v-model="query" type="search" placeholder="条件、备注或研究 ID"></label>
        <p v-if="loading" class="helper">载入中…</p>
        <div v-else-if="!items.length" class="inline-empty" data-testid="candidate-empty">
          还没有候选。到<a href="/condition-research">买卖条件研究</a>跑一次，勾选候选后点「加入候选库」。
        </div>

        <p v-else-if="!visibleItems.length" class="inline-empty">没有符合搜索条件的候选。</p>
        <div v-else class="candidate-list">
          <article
            v-for="item in visibleItems"
            :key="item.candidate_id"
            class="candidate-card"
            :data-testid="'candidate-card-' + item.candidate_id"
          >
            <header>
              <div class="candidate-title">
                <span class="candidate-side" :data-testid="'candidate-side-' + item.candidate_id">
                  {{ sideLabel(item.side) }}
                </span>
                <strong>{{ item.label }}</strong>
                <span class="candidate-status" :class="'tone-' + statusTone(item.status)" :data-testid="'candidate-status-' + item.candidate_id">
                  {{ statusLabel(item.status) }}
                </span>
              </div>
              <span class="candidate-source">
                {{ studyRangeText(item.evidence) }}
                <template v-if="studyScaleText(item.evidence)"> · {{ studyScaleText(item.evidence) }}</template>
                · 研究 {{ item.source_history_id.slice(0, 8) }}
              </span>
            </header>

            <p class="candidate-significance" :class="'tone-' + significanceTone(item.evidence)" data-testid="'candidate-significance-' + item.candidate_id">
              {{ significanceText(item.evidence) }}
              <template v-if="item.evidence.permutation_pvalue !== null">
                （p = {{ item.evidence.permutation_pvalue.toFixed(3) }}）
              </template>
              <TermHint term="blockPermutation" />
            </p>

            <dl class="candidate-evidence">
              <div v-for="row in evidenceRows(item)" :key="row.label">
                <dt>{{ row.label }}</dt>
                <dd>{{ row.value }}</dd>
              </div>
            </dl>

            <p v-if="item.note" class="candidate-note">备注：{{ item.note }}</p>
            <p v-if="item.published_strategy_id" class="candidate-note">
              已生成策略 {{ item.published_strategy_id.slice(0, 8) }}
            </p>

            <footer class="candidate-actions">
              <button
                v-for="action in availableActions(item.status)"
                :key="action"
                class="text-button"
                type="button"
                :data-testid="'candidate-action-' + action + '-' + item.candidate_id"
                :disabled="mutationBusy || publishing" @click="changeStatus(item, action)"
              >{{ action === 'adopted' ? (item.status === 'published' ? '撤回发布' : '采纳') : action === 'rejected' ? '否决' : '恢复为待定' }}</button>
              <button
                class="secondary-button"
                type="button"
                :disabled="restoringId === item.candidate_id"
                :data-testid="'candidate-restore-' + item.candidate_id"
                @click="restoreResearch(item)"
              >{{ restoringId === item.candidate_id ? '正在载入…' : '载入复测' }}</button>
              <button
                class="secondary-button"
                type="button"
                :data-testid="'candidate-publish-open-' + item.candidate_id"
                @click="openPublish(item)"
              >发布…</button>
              <button
                class="text-button"
                type="button"
                :data-testid="'candidate-delete-' + item.candidate_id"
                :disabled="mutationBusy || publishing" @click="remove(item)"
              >删除</button>
            </footer>

            <section v-if="expandedId === item.candidate_id" class="candidate-publish" :data-testid="'candidate-publish-panel-' + item.candidate_id">
              <p class="scope-helper publish-warning" data-testid="publish-warning">{{ publishWarningText() }}</p>
              <p v-if="previewLoading" class="helper">正在拼装将要写入的配置…</p>
              <template v-else-if="preview">
                <div v-if="preview.blockers.length" class="field-error" data-testid="publish-blockers">
                  <span v-for="blocker in preview.blockers" :key="blocker">{{ blocker }}</span>
                </div>
                <ul v-if="preview.notes.length" class="publish-notes" data-testid="publish-notes">
                  <li v-for="note in preview.notes" :key="note">{{ note }}</li>
                </ul>
                <div class="preset-save-row">
                  <label :for="'publish-name-' + item.candidate_id">策略名称</label>
                  <input
                    :id="'publish-name-' + item.candidate_id"
                    v-model="publishName"
                    type="text"
                    maxlength="60"
                    :data-testid="'publish-name-' + item.candidate_id"
                  >
                </div>
                <div v-if="needsRanking" class="preset-save-row">
                  <label :for="'publish-ranking-' + item.candidate_id">排序指标</label>
                  <select
                    :id="'publish-ranking-' + item.candidate_id"
                    v-model="rankingValue"
                    :data-testid="'publish-ranking-' + item.candidate_id"
                  >
                    <option value="">请选择</option>
                    <option v-for="value in rankableValues" :key="value.id" :value="value.id">
                      {{ value.display_name }}
                    </option>
                  </select>
                </div>
                <div v-if="needsExit" class="preset-save-row">
                  <label :for="'publish-stop-' + item.candidate_id">止损比例（%）</label>
                  <input
                    :id="'publish-stop-' + item.candidate_id"
                    v-model.number="stopLossPct"
                    type="number"
                    min="1"
                    max="100"
                    step="1"
                    :data-testid="'publish-stop-loss-' + item.candidate_id"
                  >
                </div>
                <button
                  class="primary-button"
                  type="button"
                  :disabled="publishing || mutationBusy || previewLoading || !publishName.trim() || blockedReason(item) !== ''"
                  :data-testid="'candidate-publish-confirm-' + item.candidate_id"
                  @click="confirmPublish(item)"
                >{{ publishing ? '发布中…' : '确认发布（不会上线）' }}</button>
                <p v-if="blockedReason(item)" class="helper" data-testid="publish-blocked-reason">
                  {{ blockedReason(item) }}
                </p>
              </template>
            </section>
          </article>
        </div>

        <nav v-if="pageCount > 1" class="pagination" aria-label="候选分页"><button type="button" :disabled="page <= 1" @click="page -= 1">上一页</button><span>{{ page }} / {{ pageCount }}</span><button type="button" :disabled="page >= pageCount" @click="page += 1">下一页</button></nav>
        <p v-if="publishResult" class="scope-helper" data-testid="publish-result">{{ publishResult }}</p>
      </section>
    </main>
  </div>
</template>
