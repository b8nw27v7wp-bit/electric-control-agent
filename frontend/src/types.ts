export type PointValue = boolean | number | string | null

export interface Provider {
  name: string
  kind: string
  model: string
  base_url?: string | null
  key_env?: string | null
  key_set: boolean
}

export interface ModelsResponse {
  default: string
  providers: Provider[]
}

export type ProviderKind = 'openai_compat' | 'anthropic'
/** env＝环境变量；keyring＝系统凭据库；file＝降级到本地明文文件；none＝未设置。 */
export type KeySource = 'env' | 'keyring' | 'file' | 'none'

/** 设置界面里的一个 provider（GET /api/settings/providers 的单项）。 */
export interface ProviderSettings {
  name: string
  kind: ProviderKind
  model: string
  base_url: string | null
  api_key_env: string | null
  key_set: boolean
  /** 密钥来源：env 优先，其次设置界面写进本地文件的值。 */
  key_source: KeySource
  supports_tools: boolean
  supports_tool_choice: boolean
  strict_tools: boolean
  system_role: 'system' | 'user'
  max_tokens_field: 'max_tokens' | 'max_completion_tokens'
  max_tokens: number
  temperature: number | null
  timeout_s: number
  effort: string
  extra_headers: Record<string, string>
  /** base＝仅在 llm.yaml；local＝仅本地覆盖；both＝两边都有。 */
  origin: 'base' | 'local' | 'both'
  removable: boolean
  is_default: boolean
}

export interface SettingsResponse {
  default: string
  local_file: string
  providers: ProviderSettings[]
}

/** 提交给 PUT /api/settings/providers/{name} 的字段；未给出的保持原值。 */
export interface ProviderDraft {
  kind?: ProviderKind
  model?: string
  base_url?: string
  api_key_env?: string
  api_key?: string
  clear_api_key?: boolean
  supports_tools?: boolean
  supports_tool_choice?: boolean
  strict_tools?: boolean
  system_role?: 'system' | 'user'
  max_tokens_field?: 'max_tokens' | 'max_completion_tokens'
  max_tokens?: number
  temperature?: number | null
  timeout_s?: number
  effort?: string
  extra_headers?: Record<string, string>
}

/** POST /api/settings/providers/{name}/probe 的响应；失败也是 200。 */
export interface ProbeResult {
  ok: boolean
  kind?: string
  model?: string
  latency_ms: number
  reply?: string
  tools_sent?: boolean
  tool_calls?: number
  error?: string | null
}

export interface SceneDefinition {
  label: string
  description: string | null
}

export type Scenes = Record<string, SceneDefinition>

export interface DevicePoint {
  name: string
  label: string
  kind: string
  writable: boolean
  unit: string | null
  value: PointValue
  quality: string
  read_at: string | null
  seconds_ago: number | null
}

export interface Device {
  id: string
  name: string
  transport: string
  mock: boolean
  connected: boolean
  points: DevicePoint[]
}

export interface PollerState {
  running: boolean
  ticks: number
  interval_s: number
}

export interface StateResponse {
  devices: Device[]
  halted: boolean
  audit_degraded: boolean
  audit_error: string | null
  poller: PollerState | null
}

export interface AuditRecord {
  ts: string
  device: string
  point: string
  requested: PointValue
  rule_id?: string | null
  decision_reason?: string | null
  reason?: string | null
  detail?: string | null
  status: string
}

export interface AuditResponse {
  records: AuditRecord[]
}

export interface PendingConfirmation {
  token: string
  device: string
  point: string
  requested: PointValue
  rule_id?: string | null
  reason?: string | null
}

export interface Receipt {
  status: string
  device: string
  point: string
  requested: PointValue
  final: PointValue
  verified: boolean
  detail?: string | null
  warning?: string | null
}

export interface ChatResponse {
  session_id: string
  provider: string
  model: string
  reset: boolean
  reply: string
  pending: PendingConfirmation[]
}

export interface SceneRunResponse {
  ok: boolean
  summary: string
  receipts: Receipt[]
}

export interface EstopResponse {
  count: number
  receipts: Receipt[]
  halted: boolean
}

export interface MockState {
  offline: boolean
  fail_next_write: boolean
  exception_code: number | null
  writes: number
}

export type MessageRole = 'user' | 'assistant' | 'error' | 'sql'

export interface ChatMessage {
  id: number
  role: MessageRole
  text: string
  /** `/sql` 控制台的结构化结果；历史消息里没有。 */
  sql?: {
    blocks: SqlStatementResult[]
    elapsedMs: number
  }
}

export interface ToastState {
  text: string
  bad: boolean
  visible: boolean
}

export interface PointCell {
  value: PointValue
  quality: string
}

/** 一次状态轮询得到的遥测快照；`energyKwh` 是会话内按功率积分的估算值。 */
export interface TelemetrySample {
  t: number
  powerKw: number | null
  voltageV: number | null
  currentA: number | null
  energyKwh: number
  points: Record<string, PointCell>
}

export interface SeriesPoint {
  t: number
  v: number
}

export interface PeakPoint {
  t: number
  v: number
}

/** 历史列表的一行（GET /api/history/sessions）。 */
export interface HistorySessionSummary {
  session_id: string
  title: string
  created_at: string
  updated_at: string
  provider: string
  model: string
  message_count: number
}

export interface HistorySessionsResponse {
  enabled: boolean
  sessions: HistorySessionSummary[]
}

export interface HistoryMessage {
  role: MessageRole
  text: string
  ts: string
}

/** GET /api/history/sessions/{id}；不含模型上下文。 */
export interface HistorySessionResponse {
  session_id: string
  title: string
  created_at: string
  updated_at: string
  provider: string
  model: string
  messages: HistoryMessage[]
}

/** 服务端采样的一条（GET /api/history/telemetry，t 为 epoch 毫秒）。 */
export interface TelemetryHistorySample {
  t: number
  power_kw: number | null
  voltage_v: number | null
  current_a: number | null
  energy_kwh: number
  circuits: Record<string, number>
}

export interface CircuitTotals {
  energy_kwh: number
  peak_kw: number | null
  peak_at: string | null
  last_kw: number | null
}

/** SQL 控制台里一条语句的结果。 */
export interface SqlStatementResult {
  sql: string
  kind: 'rows' | 'changes'
  columns: string[]
  rows: unknown[][]
  row_count: number
  truncated: boolean
}

export interface SqlResponse {
  ok: boolean
  requires_confirmation?: boolean
  kind?: string
  message?: string
  error?: string
  statements?: SqlStatementResult[]
  elapsed_ms?: number
}

export interface TelemetryHistoryResponse {
  enabled: boolean
  sample_interval_s: number | null
  energy_kwh: number
  peak_kw: number | null
  peak_at: string | null
  voltage_v: number | null
  current_a: number | null
  circuits: Record<string, CircuitTotals>
  samples: TelemetryHistorySample[]
}

export type HeatKind = 'bool' | 'number'

export interface HeatRow {
  key: string
  label: string
  unit: string | null
  kind: HeatKind
  domain: [number, number] | null
  groupLabel?: string
}
