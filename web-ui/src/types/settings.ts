export type SettingKind = 'bool' | 'int' | 'auto_int'
export type SettingValue = boolean | number | string
export type SettingSource = 'saved' | 'env' | 'default'

export interface AppSettingItem {
  key: string
  label: string
  description: string
  kind: SettingKind
  value: SettingValue
  source: SettingSource
  env_var: string
  restart_required: boolean
  unit: string | null
  minimum: number | null
  maximum: number | null
}

export interface AppSettingSection {
  key: string
  title: string
  description: string
  items: AppSettingItem[]
}

export interface SettingsSaveResult {
  saved: string[]
  restart_required: string[]
  scheduler_reload_failed?: boolean
}
