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
  extra_headers?: Record<string, string | null>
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

/** 档案里一个点的静态定义（`GET /api/devices`），与实时 `DevicePoint` 分开。 */
export interface DevicePointSpec {
  name: string
  label: string
  kind: string
  address: number
  dtype: string
  register_count: number
  scale: number
  offset: number
  unit: string | null
  writable: boolean
  min: number | null
  max: number | null
  stale_after_s: number
  min_interval_s: number
  emergency_stop: boolean
  emergency_value: PointValue
}

export interface DeviceProfile {
  id: string
  name: string
  transport: string
  word_order: string
  exclusive_write: boolean
  /** 设备分组：组键 → 显示名（逐台设备按它汇总台数）。档案缺省时为空。 */
  groups?: Record<string, string>
  connected: boolean
  mock: boolean
  points: DevicePointSpec[]
}

export interface DevicesResponse {
  devices: DeviceProfile[]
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
  /** `command`：一次写入/判定；`event`：系统事件（旧记录没有该字段，按命令解析）。 */
  kind?: 'command' | 'event'
  device: string
  point: string
  requested?: PointValue
  rule_id?: string | null
  decision_reason?: string | null
  reason?: string | null
  detail?: string | null
  status: string
  /** 系统事件名，如 `policy_reload`；命令记录为空。 */
  event?: string | null
  /** 系统事件的结构化数据；命令记录为空。 */
  event_data?: Record<string, unknown> | null
}

/**
 * SSE `/api/events` 的一条读数。`seconds_ago` 由服务端算好，客户端不依赖本机时钟。
 * `previous` 只在 `state` 事件里出现，用来判断值/质量是否真正变化。
 */
export interface ReadingEvent {
  device_id: string
  point: string
  value: PointValue
  unit: string | null
  quality: string
  read_at: string
  seconds_ago: number
  previous?: { value: PointValue; quality: string } | null
}

export interface AuditResponse {
  records: AuditRecord[]
}

/** `GET /api/weather` 的天气快照（服务端只给数值与时间，不含上游原始文本）。 */
export interface WeatherSnapshotView {
  location: string
  temperature_c: number
  feels_like_c: number | null
  humidity_percent: number | null
  today_max_c: number
  today_min_c: number
  condition: string
  weather_code: number | null
  forecast_date: string
  fetched_at: string
  source: string
  cached: boolean
}

export interface WeatherResponse {
  enabled: boolean
  available: boolean
  weather: WeatherSnapshotView | null
  error: string | null
  display: {
    show: boolean
    refresh_s: number
  }
}

export type ScheduleKind = 'once' | 'cron'

export type ApprovalStatus =
  | 'pending_approval'
  | 'approved'
  | 'needs_reapproval'
  | 'revoked'
  | 'expired'

export type RunStatus =
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'skipped'
  | 'missed'
  | 'needs_reapproval'

/** `GET /api/schedules` 的安全视图（不含授权内部字段）。 */
export interface ScheduleTask {
  id: string
  name: string
  action_skill: string
  action_args: Record<string, unknown>
  schedule_kind: ScheduleKind
  cron: string | null
  run_at: string | null
  timezone: string
  enabled: boolean
  next_run_at: string | null
  last_run_at: string | null
  last_status: string
  last_detail: string
  approval_status: ApprovalStatus
  expires_at: string | null
  approval_expires_at: string | null
  approved_at: string | null
  approved_by: string
  created_at: string
}

/** 一条定时任务的执行记录（`GET /api/schedules/{id}/runs`）。 */
export interface ScheduleRun {
  id: string
  task_id: string
  scheduled_for: string
  started_at: string
  finished_at: string | null
  status: RunStatus
  detail: string
  result: Record<string, unknown>
}

export interface SchedulesResponse {
  enabled: boolean
  running: boolean
  timezone: string
  approval_ttl_days?: number
  tasks: ScheduleTask[]
  recent_runs: ScheduleRun[]
}

export interface ScheduleRunsResponse {
  task_id: string
  runs: ScheduleRun[]
}

export interface ScheduleTaskResponse {
  task: ScheduleTask
}

/** `POST /api/schedules/plan` 的结果；只规划待批准任务，绝不自动批准。 */
export interface SchedulePlanResponse {
  enabled: boolean
  created: boolean
  skill: string
  name: string
  when: string
  timezone: string
  next_runs: string[]
  task: ScheduleTask | null
  existing: ScheduleTask | null
  detail: string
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
  /**
   * 聚合行的取值函数：按样本计算「运行台数」「故障台数」或设定均值。
   * 缺省时按 `key` 直接在 `sample.points` 里取原始点位（旧的逐点行）。
   */
  cell?: (sample: TelemetrySample) => PointCell | undefined
}
