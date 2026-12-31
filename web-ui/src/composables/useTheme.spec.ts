import { afterEach, expect, it, vi } from 'vitest'

afterEach(() => {
  vi.unstubAllGlobals()
  localStorage.clear()
  delete document.documentElement.dataset.theme
})

it('follows system changes, remembers manual selection, and resumes following the system', async () => {
  vi.resetModules()
  const media = Object.assign(new EventTarget(), { matches: false })
  vi.stubGlobal('matchMedia', () => media)
  const { initializeTheme, useTheme } = await import('./useTheme')
  initializeTheme()
  const theme = useTheme()
  expect(document.documentElement.dataset.theme).toBe('light')

  media.matches = true
  media.dispatchEvent(new Event('change'))
  expect(document.documentElement.dataset.theme).toBe('dark')

  theme.setPreference('light')
  media.dispatchEvent(new Event('change'))
  expect(document.documentElement.dataset.theme).toBe('light')
  expect(localStorage.getItem('aquest.theme')).toBe('light')

  vi.resetModules()
  const restored = await import('./useTheme')
  restored.initializeTheme()
  expect(restored.useTheme().preference.value).toBe('light')
  expect(document.documentElement.dataset.theme).toBe('light')

  restored.useTheme().setPreference('system')
  expect(document.documentElement.dataset.theme).toBe('dark')
})
