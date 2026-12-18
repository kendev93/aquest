import type { AppSettingSection, SettingValue, SettingsSaveResult } from '../types'
import { ApiError, createRequestClient } from './client'

const API_BASE = '/api/v1'

const request = createRequestClient({
  errorClass: ApiError,
  messages: {
    fallback: '保存设置失败，请检查服务是否正常运行后重试。',
    emptyBody: '服务器返回了空响应，请稍后重试。',
    invalidBody: (status, raw) => raw.trim().slice(0, 240) || `服务器返回了无效响应（${status}）`,
  },
})

export async function fetchSettings(): Promise<AppSettingSection[]> {
  const response = await request<{ data: { sections: AppSettingSection[] } }>(
    `${API_BASE}/settings`,
    { headers: {} },
  )
  return response.data.sections
}

export async function saveSettings(
  values: Record<string, SettingValue>,
): Promise<SettingsSaveResult> {
  const response = await request<{ data: SettingsSaveResult }>(`${API_BASE}/settings`, {
    method: 'PUT',
    body: JSON.stringify({ values }),
  })
  return response.data
}
