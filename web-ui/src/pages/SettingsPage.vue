<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'

import AppTopbar from '../components/AppTopbar.vue'
import PageIntro from '../components/PageIntro.vue'
import { describeError } from '../api/client'
import { fetchSettings, saveSettings } from '../api/settings'
import type { AppSettingItem, AppSettingSection, SettingValue } from '../types'

const sections = ref<AppSettingSection[]>([])
const drafts = reactive<Record<string, SettingValue>>({})
const initial = reactive<Record<string, SettingValue>>({})
const loading = ref(true)
const saving = ref(false)
const message = ref('')
const error = ref('')
const restartKeys = ref<string[]>([])

const itemByKey = computed(() => {
  const map = new Map<string, AppSettingItem>()
  for (const section of sections.value) {
    for (const item of section.items) map.set(item.key, item)
  }
  return map
})

function applyLoaded(loaded: AppSettingSection[]): void {
  sections.value = loaded
  for (const key of Object.keys(drafts)) {
    delete drafts[key]
    delete initial[key]
  }
  for (const section of loaded) {
    for (const item of section.items) {
      drafts[item.key] = item.value
      initial[item.key] = item.value
    }
  }
}

async function load(): Promise<void> {
  if (saving.value || dirtyCount.value) return
  loading.value = true
  error.value = ''
  try {
    applyLoaded(await fetchSettings())
  } catch (cause) {
    error.value = describeError(cause, { fallback: '读取设置失败，请稍后重试。' })
  } finally {
    loading.value = false
  }
}

const dirtyKeys = computed(() =>
  Object.keys(drafts).filter((key) => drafts[key] !== initial[key]),
)

const dirtyCount = computed(() => dirtyKeys.value.length)

const restartLabels = computed(() =>
  restartKeys.value
    .map((key) => itemByKey.value.get(key)?.label ?? key)
    .filter(Boolean),
)

function sourceLabel(source: AppSettingItem['source']): string {
  return { saved: '页面设置', env: '环境变量', default: '默认值' }[source]
}

function boolValue(key: string): boolean {
  return drafts[key] === true
}

function onBoolChange(key: string, event: Event): void {
  drafts[key] = (event.target as HTMLInputElement).checked
  message.value = ''
}

function isAuto(item: AppSettingItem): boolean {
  return drafts[item.key] === 'auto'
}

function fallbackNumber(item: AppSettingItem): number {
  if (typeof initial[item.key] === 'number') return initial[item.key] as number
  if (item.unit === 'MB') return 4096
  return item.minimum ?? 1
}

function onAutoChange(item: AppSettingItem, event: Event): void {
  drafts[item.key] = (event.target as HTMLInputElement).checked ? 'auto' : fallbackNumber(item)
  message.value = ''
}

function onNumberInput(key: string, event: Event): void {
  const raw = (event.target as HTMLInputElement).value.trim()
  drafts[key] = raw === '' ? '' : Number(raw)
  message.value = ''
}

function validateDrafts(keys: string[]): string {
  for (const key of keys) {
    const item = itemByKey.value.get(key)
    if (!item) continue
    const value = drafts[key]
    if (item.kind === 'bool') {
      if (typeof value !== 'boolean') return `${item.label}必须是开关值`
      continue
    }
    if (item.kind === 'auto_int' && value === 'auto') continue
    if (typeof value !== 'number' || !Number.isInteger(value)) {
      return `${item.label}必须是整数`
    }
    if (item.minimum !== null && value < item.minimum) {
      return `${item.label}不能小于 ${item.minimum}${item.unit ?? ''}`
    }
    if (item.maximum !== null && value > item.maximum) {
      return `${item.label}不能大于 ${item.maximum}${item.unit ?? ''}`
    }
  }
  return ''
}

async function submit(): Promise<void> {
  if (!dirtyCount.value || saving.value || loading.value) return
  const keys = [...dirtyKeys.value]
  const validation = validateDrafts(keys)
  if (validation) {
    error.value = validation
    message.value = ''
    return
  }
  saving.value = true
  error.value = ''
  message.value = ''
  try {
    const payload: Record<string, SettingValue> = {}
    for (const key of keys) payload[key] = drafts[key]
    const result = await saveSettings(payload)
    for (const key of result.saved) {
      if (!Object.prototype.hasOwnProperty.call(payload, key)) continue
      initial[key] = payload[key]
      drafts[key] = payload[key]
      const item = itemByKey.value.get(key)
      if (item) {
        item.value = payload[key]
        item.source = 'saved'
      }
    }
    restartKeys.value = [...new Set([...restartKeys.value, ...result.restart_required])]
    message.value = result.restart_required.length
      ? '设置已保存，以下设置需要重启服务后生效。'
      : '设置已保存并立即生效，正在运行的任务不受影响。'
    if (result.scheduler_reload_failed) message.value = '设置已保存，但后台调度未能刷新。请重启服务后确认。'
  } catch (cause) {
    error.value = describeError(cause, { fallback: '保存设置失败，请稍后重试。' })
  } finally {
    saving.value = false
  }
}

function discardDrafts(): void {
  if (loading.value || saving.value) return
  Object.assign(drafts, initial)
  error.value = ''
}

onMounted(async () => {
  await load()
})
</script>

<template>
  <div class="screen-page settings-page" data-testid="settings-page">
    <AppTopbar />

    <main class="content-shell">
      <PageIntro
        eyebrow="SYSTEM SETTINGS / RUNTIME"
        title="系统设置"
        copy="常见运行参数可以在这里用中文调整，保存后立即对后续调度和任务生效；数据库、端口、目录等部署参数仍由启动配置管理。"
        note-label="生效方式"
        guide-key="settings"
      >
        <strong>业务参数页面配置</strong>
        <small>正在运行的任务不会被打断，新设置从下一次检查或任务开始生效</small>
      </PageIntro>

      <div v-if="error" class="notice error" role="alert" data-testid="settings-error">{{ error }}</div>
      <div v-if="message" class="notice" data-testid="settings-message">
        {{ message }}
        <span v-if="restartLabels.length" data-testid="settings-restart-list">需重启项：{{ restartLabels.join('、') }}</span>
      </div>

      <section class="panel settings-toolbar">
        <div>
          <strong>保存设置</strong>
          <small class="settings-hint">已修改 {{ dirtyCount }} 项。只提交有改动的项；可放弃未保存的改动。</small>
        </div>
        <div class="settings-actions">
          <button class="secondary-button" data-testid="settings-reload" type="button" :disabled="loading || saving || dirtyCount > 0" @click="load">重新读取</button>
          <button v-if="dirtyCount" class="secondary-button" type="button" :disabled="loading || saving" data-testid="settings-discard" @click="discardDrafts">放弃修改</button>
          <button class="primary-button" data-testid="settings-save" type="button" :disabled="loading || saving || dirtyCount === 0" @click="submit">{{ saving ? '保存中…' : '保存设置' }}</button>
        </div>
      </section>

      <div v-if="loading" class="inline-empty" data-testid="settings-loading">正在读取设置…</div>
      <template v-else>
        <section v-for="section in sections" :key="section.key" class="panel settings-section" :data-testid="`settings-section-${section.key}`">
          <div class="panel-heading">
            <div>
              <span class="section-kicker">{{ section.key.toUpperCase() }}</span>
              <h2>{{ section.title }}</h2>
              <p class="settings-section-copy">{{ section.description }}</p>
            </div>
          </div>
          <div class="settings-list">
            <div v-for="item in section.items" :key="item.key" class="setting-row" :data-testid="`setting-row-${item.key}`">
              <div class="setting-copy">
                <div class="setting-label-line">
                  <label :for="`setting-${item.key}`">{{ item.label }}</label>
                  <span class="setting-badge" :class="`source-${item.source}`" :data-testid="`setting-source-${item.key}`">{{ sourceLabel(item.source) }}</span>
                  <span v-if="item.restart_required" class="setting-badge restart">需重启生效</span>
                </div>
                <p>{{ item.description }}</p>
                <small v-if="item.source === 'env'" class="settings-hint" :data-testid="`setting-env-hint-${item.key}`">
                  当前继承环境变量 {{ item.env_var }}，保存后将采用页面设置并覆盖该值。
                </small>
              </div>
              <div class="setting-control">
                <template v-if="item.kind === 'bool'">
                  <label class="setting-switch">
                    <input
                      :id="`setting-${item.key}`"
                      :data-testid="`setting-input-${item.key}`"
                      type="checkbox"
                      :checked="boolValue(item.key)"
                      :disabled="saving || loading"
                      @change="onBoolChange(item.key, $event)"
                    >
                    <span>{{ boolValue(item.key) ? '开启' : '关闭' }}</span>
                  </label>
                </template>
                <template v-else-if="item.kind === 'auto_int'">
                  <div class="setting-number-group">
                    <label class="setting-auto">
                      <input
                        :data-testid="`setting-auto-${item.key}`"
                        type="checkbox"
                        :checked="isAuto(item)"
                        :disabled="saving || loading"
                        @change="onAutoChange(item, $event)"
                      >
                      自动
                    </label>
                    <div class="setting-number">
                      <input
                        :id="`setting-${item.key}`"
                        :data-testid="`setting-input-${item.key}`"
                        type="number"
                        :value="isAuto(item) ? '' : drafts[item.key]"
                        :min="item.minimum ?? undefined"
                        :max="item.maximum ?? undefined"
                        :disabled="isAuto(item) || saving || loading"
                        :placeholder="isAuto(item) ? '由系统自动计算' : ''"
                        step="1"
                        @input="onNumberInput(item.key, $event)"
                      >
                      <span v-if="item.unit">{{ item.unit }}</span>
                    </div>
                  </div>
                </template>
                <template v-else>
                  <div class="setting-number">
                    <input
                      :id="`setting-${item.key}`"
                      :data-testid="`setting-input-${item.key}`"
                      type="number"
                      :value="drafts[item.key]"
                      :disabled="saving || loading"
                      :min="item.minimum ?? undefined"
                      :max="item.maximum ?? undefined"
                      step="1"
                      @input="onNumberInput(item.key, $event)"
                    >
                    <span v-if="item.unit">{{ item.unit }}</span>
                  </div>
                </template>
                <small v-if="item.kind !== 'bool' && (item.minimum !== null || item.maximum !== null)" class="settings-range">
                  范围：{{ item.minimum ?? '不限' }} ~ {{ item.maximum ?? '不限' }}{{ item.unit ?? '' }}
                </small>
              </div>
            </div>
          </div>
        </section>
        <p class="settings-footnote">
          数据库连接、监听端口、数据目录、worker 密钥等部署级参数不在页面中提供修改，请遵循部署文档通过环境变量或桌面配置调整。
        </p>
      </template>
    </main>
  </div>
</template>

<style scoped>
.settings-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 16px; margin-bottom: 16px; padding: 16px 18px; }
.settings-toolbar strong { display: block; font-size: 14px; }
.settings-hint { color: var(--subtle); font-size: 11px; line-height: 1.6; }
.settings-actions { display: flex; gap: 10px; flex-wrap: wrap; }
.settings-actions .primary-button, .settings-actions .secondary-button { width: auto; min-height: 36px; margin: 0; padding: 0 14px; }
.settings-section { margin-bottom: 16px; padding: 20px 18px; }
.settings-section-copy { margin: 8px 0 0; max-width: 760px; color: var(--subtle); font-size: 12px; line-height: 1.65; }
.settings-list { display: grid; gap: 2px; }
.setting-row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(180px, 220px); gap: 18px; align-items: start; padding: 14px 0; border-top: 1px solid var(--border); }
.setting-label-line { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.setting-label-line label { font-size: 13px; font-weight: 700; color: var(--text); }
.setting-copy p { margin: 5px 0 0; color: var(--subtle); font-size: 12px; line-height: 1.65; }
.setting-badge { display: inline-flex; align-items: center; height: 18px; padding: 0 7px; border: 1px solid var(--border); border-radius: 999px; color: var(--subtle); font-size: 10px; }
.setting-badge.source-saved { border-color: rgba(34, 197, 94, 0.45); color: var(--theme-success-text, #86efac); }
.setting-badge.source-env { border-color: rgba(96, 165, 250, 0.45); color: #93c5fd; }
.setting-badge.restart { border-color: rgba(245, 158, 11, 0.5); color: var(--theme-warning-text, #fbbf24); }
.setting-control { display: grid; gap: 6px; justify-items: end; }
.setting-switch { display: inline-flex; align-items: center; gap: 8px; font-size: 12px; cursor: pointer; }
.setting-switch input { width: 16px; height: 16px; }
.setting-number-group { display: grid; gap: 6px; justify-items: end; }
.setting-auto { display: inline-flex; align-items: center; gap: 6px; color: var(--subtle); font-size: 11px; cursor: pointer; }
.setting-number { display: inline-flex; align-items: center; gap: 6px; }
.setting-number input { width: 128px; min-height: 34px; padding: 0 9px; border: 1px solid var(--border-strong); border-radius: 4px; background: var(--surface-raised); color: var(--text); font: inherit; font-size: 12px; text-align: right; }
.setting-number input:disabled { opacity: 0.5; cursor: not-allowed; }
.setting-number span { min-width: 30px; color: var(--subtle); font-size: 11px; }
.settings-range { color: var(--subtle); font-size: 10px; }
.settings-footnote { margin: 4px 2px 30px; color: var(--subtle); font-size: 11px; line-height: 1.7; }
@media (max-width: 720px) {
  .settings-toolbar { align-items: stretch; flex-direction: column; }
  .setting-row { grid-template-columns: 1fr; gap: 8px; }
  .setting-control { justify-items: start; }
  .setting-number-group { justify-items: start; }
}
</style>
