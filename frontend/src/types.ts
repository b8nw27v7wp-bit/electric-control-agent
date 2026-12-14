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

export type MessageRole = 'user' | 'assistant' | 'error'

export interface ChatMessage {
  id: number
  role: MessageRole
  text: string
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

export type HeatKind = 'bool' | 'number'

export interface HeatRow {
  key: string
  label: string
  unit: string | null
  kind: HeatKind
  domain: [number, number] | null
  groupLabel?: string
}
