import type { ProviderDraft, ProviderSettings } from './types'

/**
 * 设置界面里一张 provider 卡片的可编辑状态。
 *
 * 数字字段用字符串保存：输入框清空时要能表示「不发送/清空」，
 * 而 `number | null` 在 `<input>` 里表达不了这个中间态。
 */
export interface ProviderFormState {
  kind: string
  model: string
  baseUrl: string
  apiKeyEnv: string
  /** 新密钥；留空表示「不改动已有的密钥」。 */
  apiKey: string
  supportsTools: boolean
  supportsToolChoice: boolean
  strictTools: boolean
  systemRole: 'system' | 'user'
  maxTokensField: 'max_tokens' | 'max_completion_tokens'
  maxTokens: string
  /** 空串表示清空 temperature（发送 null），而不是保持原值。 */
  temperature: string
  timeoutS: string
  /** 附加请求头，JSON 文本；非法 JSON 在提交时报错。 */
  extraHeaders: string
}

const KIND_VALUES = new Set(['openai_compat', 'anthropic'])

/** 服务端对敏感请求头的掩码占位值（GET/PUT 响应都不回显明文）。 */
export const MASKED_HEADER_VALUE = '***'

/** 基线里被服务端掩码的请求头键名：它们的 `***` 是占位符，不是真实值。 */
export function maskedHeaderKeys(headers: Record<string, string> | undefined): string[] {
  if (!headers) return []
  return Object.keys(headers).filter((key) => headers[key] === MASKED_HEADER_VALUE)
}

function asKind(value: string): ProviderDraft['kind'] {
  return (KIND_VALUES.has(value) ? value : 'openai_compat') as ProviderDraft['kind']
}

export function formFromProvider(provider: ProviderSettings): ProviderFormState {
  return {
    kind: provider.kind,
    model: provider.model,
    baseUrl: provider.base_url ?? '',
    apiKeyEnv: provider.api_key_env ?? '',
    apiKey: '',
    supportsTools: provider.supports_tools,
    supportsToolChoice: provider.supports_tool_choice,
    strictTools: provider.strict_tools,
    systemRole: provider.system_role,
    maxTokensField: provider.max_tokens_field,
    maxTokens: String(provider.max_tokens),
    temperature: provider.temperature === null ? '' : String(provider.temperature),
    timeoutS: String(provider.timeout_s),
    extraHeaders: Object.keys(provider.extra_headers).length
      ? JSON.stringify(provider.extra_headers, null, 2)
      : '',
  }
}

/** 新 provider 的默认表单：保守但可直接用。 */
/**
 * 表单级校验：只检查保存/探测前必须填对的字段。
 * 与后端一致：只有 openai_compat 强制要求 base_url，anthropic 允许留空。
 */
export function validateProviderForm(
  kind: string,
  model: string,
  baseUrl: string,
): string | null {
  if (!model.trim()) return 'model 不能为空'
  if (asKind(kind) === 'openai_compat' && !baseUrl.trim()) {
    return 'openai_compat 必须填 Base URL（含 /v1）'
  }
  return null
}

export function emptyForm(): ProviderFormState {
  return {
    kind: 'openai_compat',
    model: '',
    baseUrl: '',
    apiKeyEnv: 'OPENAI_API_KEY',
    apiKey: '',
    supportsTools: true,
    supportsToolChoice: true,
    strictTools: false,
    systemRole: 'system',
    maxTokensField: 'max_tokens',
    maxTokens: '4000',
    temperature: '',
    timeoutS: '60',
    extraHeaders: '',
  }
}

function positiveInt(text: string, label: string): number {
  const value = Number(text.trim())
  if (!Number.isFinite(value) || value <= 0 || !Number.isInteger(value)) {
    throw new Error(`${label} 必须是正整数`)
  }
  return value
}

function positiveFloat(text: string, label: string): number {
  const value = Number(text.trim())
  if (!Number.isFinite(value) || value <= 0) {
    throw new Error(`${label} 必须是正数`)
  }
  return value
}

/**
 * 把表单转成提交体。
 *
 * 三条容易写错的规则：
 * - `api_key` 只在用户填了新值时才发送；空串在后端等于「清除」，
 *   不填却被当成清除就等于每次保存都把密钥删了。
 * - `temperature` 空串要发 `null`（显式清空），不能省略。
 * - 服务端返回的敏感请求头是 `***` 掩码占位，绝不能把占位符当真实值回传；
 *   `maskedHeaders` 是 GET 得到的基线（含掩码），保持 `***` 的键会被省略，
 *   改了非敏感头时也不会带上 `***`。
 */
function rawHeaderKeys(text: string): Set<string> {
  const trimmed = text.trim()
  if (!trimmed) return new Set()
  try {
    const parsed: unknown = JSON.parse(trimmed)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return new Set()
    }
    return new Set(Object.keys(parsed))
  } catch {
    return new Set()
  }
}

export function draftFromForm(
  form: ProviderFormState,
  options: { clearKey?: boolean; maskedHeaders?: Record<string, string> } = {},
): ProviderDraft {
  const headers: Record<string, string | null> = parseHeaders(
    form.extraHeaders,
    maskedHeaderKeys(options.maskedHeaders),
  )
  // 基线里的键若已从文本框删除，显式发送 null：服务端按「缺省保留」合并，
  // 不显式标记删除就永远删不掉。保留 `***` 占位或新值的键不在此列。
  const present = rawHeaderKeys(form.extraHeaders)
  for (const key of Object.keys(options.maskedHeaders ?? {})) {
    if (!present.has(key)) headers[key] = null
  }
  const draft: ProviderDraft = {
    kind: asKind(form.kind),
    model: form.model.trim(),
    base_url: form.baseUrl.trim(),
    api_key_env: form.apiKeyEnv.trim(),
    supports_tools: form.supportsTools,
    supports_tool_choice: form.supportsToolChoice,
    strict_tools: form.strictTools,
    system_role: form.systemRole,
    max_tokens_field: form.maxTokensField,
    max_tokens: positiveInt(form.maxTokens, 'max_tokens'),
    timeout_s: positiveFloat(form.timeoutS, 'timeout_s'),
    extra_headers: headers,
  }

  if (form.temperature.trim() === '') {
    draft.temperature = null
  } else {
    const value = Number(form.temperature)
    if (!Number.isFinite(value) || value < 0 || value > 2) {
      throw new Error('temperature 必须在 0 到 2 之间')
    }
    draft.temperature = value
  }

  const apiKey = form.apiKey.trim()
  if (apiKey) draft.api_key = apiKey
  if (options.clearKey) draft.clear_api_key = true

  return draft
}

/**
 * 附加请求头：空文本视为无；非对象或非字符串值直接报错，不静默丢弃。
 *
 * `maskedKeys` 里的键若值仍是 `***`，是服务端掩码占位：省略不提交。
 * 其它键出现字面量 `***` 一律拒绝——把掩码当请求头值写进配置会让鉴权失败。
 */
export function parseHeaders(
  text: string,
  maskedKeys: string[] = [],
): Record<string, string> {
  const trimmed = text.trim()
  if (!trimmed) return {}
  let parsed: unknown
  try {
    parsed = JSON.parse(trimmed)
  } catch {
    throw new Error('附加请求头必须是合法 JSON 对象')
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new Error('附加请求头必须是 JSON 对象')
  }
  const out: Record<string, string> = {}
  for (const [key, value] of Object.entries(parsed)) {
    if (typeof value !== 'string') throw new Error(`请求头 ${key} 的值必须是字符串`)
    if (value === MASKED_HEADER_VALUE) {
      if (maskedKeys.includes(key)) continue
      throw new Error(`请求头 ${key} 不能使用掩码值 ${MASKED_HEADER_VALUE}`)
    }
    out[key] = value
  }
  return out
}

/**
 * 只提交与原配置不同的字段。
 *
 * 全量提交会把每个字段都固化进 `llm.local.yaml` 的覆盖层，之后人工改
 * `llm.yaml` 就不再生效——覆盖层只该记住真正的差异。
 * 新建 provider 时原字段为空，差异即全量，行为与直接保存一致。
 */
export function diffFromForm(
  provider: ProviderSettings,
  form: ProviderFormState,
  options: { clearKey?: boolean } = {},
): ProviderDraft {
  const full = draftFromForm(form, { ...options, maskedHeaders: provider.extra_headers })
  const base = formFromProvider(provider)
  const out: ProviderDraft = {}

  if (form.kind !== base.kind) out.kind = full.kind
  if (form.model.trim() !== base.model) out.model = full.model
  if (form.baseUrl.trim() !== base.baseUrl) out.base_url = full.base_url
  if (form.apiKeyEnv.trim() !== base.apiKeyEnv) out.api_key_env = full.api_key_env
  if (form.supportsTools !== base.supportsTools) out.supports_tools = full.supports_tools
  if (form.supportsToolChoice !== base.supportsToolChoice) {
    out.supports_tool_choice = full.supports_tool_choice
  }
  if (form.strictTools !== base.strictTools) out.strict_tools = full.strict_tools
  if (form.systemRole !== base.systemRole) out.system_role = full.system_role
  if (form.maxTokensField !== base.maxTokensField) {
    out.max_tokens_field = full.max_tokens_field
  }
  if (form.maxTokens.trim() !== base.maxTokens) out.max_tokens = full.max_tokens
  if (form.timeoutS.trim() !== base.timeoutS) out.timeout_s = full.timeout_s
  if (form.temperature.trim() !== base.temperature) out.temperature = full.temperature
  if (form.extraHeaders.trim() !== base.extraHeaders.trim()) {
    out.extra_headers = full.extra_headers
  }

  if (full.api_key) out.api_key = full.api_key
  if (options.clearKey) out.clear_api_key = true
  return out
}
