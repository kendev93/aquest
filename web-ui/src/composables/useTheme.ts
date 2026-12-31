import { readonly, ref } from 'vue'

export type ThemePreference = 'system' | 'light' | 'dark'

const STORAGE_KEY = 'aquest.theme'
const preference = ref<ThemePreference>('system')
let systemTheme: MediaQueryList | undefined
let initialized = false

function isPreference(value: unknown): value is ThemePreference {
  return value === 'system' || value === 'light' || value === 'dark'
}

function applyTheme(): void {
  const systemChoice = (systemTheme?.matches ?? true) ? 'dark' : 'light'
  document.documentElement.dataset.theme = preference.value === 'system' ? systemChoice : preference.value
}

export function initializeTheme(): void {
  if (initialized) return
  initialized = true
  systemTheme = window.matchMedia?.('(prefers-color-scheme: dark)')
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY)
    if (isPreference(saved)) preference.value = saved
  } catch {
    // The current session can still switch themes with storage disabled.
  }
  systemTheme?.addEventListener('change', applyTheme)
  applyTheme()
}

function setPreference(value: unknown): void {
  if (!isPreference(value)) return
  initializeTheme()
  preference.value = value
  applyTheme()
  try {
    window.localStorage.setItem(STORAGE_KEY, value)
  } catch {
    // The in-memory setting remains active.
  }
}

export function useTheme() {
  return { preference: readonly(preference), setPreference }
}
