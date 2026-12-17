import type { ApprovalStatus, ScheduleTask } from './types'

const APPROVAL_LABELS: Record<string, string> = {
  pending_approval: '待批准',
  approved: '已批准',
  needs_reapproval: '需重新批准',
  revoked: '已取消',
  expired: '已过期',
}

const RUN_STATUS_LABELS: Record<string, string> = {
  running: '执行中',
  succeeded: '成功',
  failed: '失败',
  skipped: '已跳过',
  missed: '已错过',
  needs_reapproval: '需重新批准',
}

const SKILL_LABELS: Record<string, string> = {
  apply_weather_setpoint: '按天气调温',
  set_temperature: '设置温度',
  set_switch: '开关设备',
  set_level: '调节百分比',
  set_scene: '执行场景',
}

export function approvalLabel(status: string): string {
  return APPROVAL_LABELS[status] ?? status
}

/** 状态胶囊的语义样式：已批准正常，待处理待确认，取消/过期中性。 */
export function approvalClass(status: string): string {
  if (status === 'approved') return 'chip-ok'
  if (status === 'pending_approval' || status === 'needs_reapproval') return 'chip-warn'
  return ''
}

export function runStatusLabel(status: string): string {
  return RUN_STATUS_LABELS[status] ?? status
}

export function runStatusClass(status: string): string {
  if (status === 'succeeded') return 'run-good'
  if (status === 'failed' || status === 'needs_reapproval') return 'run-bad'
  if (status === 'skipped' || status === 'missed') return 'run-warn'
  return ''
}

export function skillLabel(skill: string): string {
  return SKILL_LABELS[skill] ?? skill
}

/**
 * 把任务动作参数压成一行 `key=value` 摘要。
 *
 * 契约：`on: true/false` 显示为开/关；对象/数组用 JSON；空值跳过。
 */
export function formatActionArgs(args: Record<string, unknown>): string {
  if (!args) return ''
  return Object.entries(args)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => {
      if (key === 'on' && typeof value === 'boolean') {
        return `on=${value ? '开' : '关'}`
      }
      const text = typeof value === 'object' ? JSON.stringify(value) : String(value)
      return `${key}=${text}`
    })
    .join(' · ')
}

function safeTimeZone(timezone: string | null | undefined): string | undefined {
  if (!timezone) return undefined
  try {
    new Intl.DateTimeFormat('zh-CN', { timeZone: timezone }).format(0)
    return timezone
  } catch {
    return undefined
  }
}

/**
 * 按指定时区（无效时回退本机时区）格式化 ISO 时间；无效/空值返回占位符。
 *
 * 输出固定为 `YYYY-MM-DD HH:mm`（`withSeconds` 时带秒），便于表格对齐。
 */
export function formatDateTime(
  iso: string | null | undefined,
  timezone?: string | null,
  withSeconds = false,
): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const options: Intl.DateTimeFormatOptions = {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    ...(withSeconds ? { second: '2-digit' } : {}),
    hourCycle: 'h23',
  }
  const timeZone = safeTimeZone(timezone)
  let formatter: Intl.DateTimeFormat
  try {
    formatter = new Intl.DateTimeFormat('zh-CN', timeZone ? { ...options, timeZone } : options)
  } catch {
    formatter = new Intl.DateTimeFormat('zh-CN', options)
  }
  const parts = formatter.formatToParts(date)
  const pick = (type: Intl.DateTimeFormatPartTypes): string =>
    parts.find((part) => part.type === type)?.value ?? ''
  const base = `${pick('year')}-${pick('month')}-${pick('day')} ${pick('hour')}:${pick('minute')}`
  return withSeconds ? `${base}:${pick('second')}` : base
}

/** 任务计划的一行描述：周期任务显示 cron，单次任务显示执行时间。 */
export function scheduleWhen(task: ScheduleTask): string {
  if (task.schedule_kind === 'cron') return `cron ${task.cron ?? ''}`.trim()
  return `单次 ${formatDateTime(task.run_at, task.timezone)}`
}

/** 已取消的任务不能再批准；其余状态都可以批准（含续期/重新批准）。 */
export function canApprove(task: Pick<ScheduleTask, 'approval_status'>): boolean {
  return task.approval_status !== 'revoked'
}

/** 已取消任务不再提供取消按钮（重复取消无意义）。 */
export function canCancel(task: Pick<ScheduleTask, 'approval_status'>): boolean {
  return task.approval_status !== 'revoked'
}

export function approveLabel(status: ApprovalStatus | string): string {
  if (status === 'pending_approval') return '批准'
  if (status === 'approved') return '续期'
  return '重新批准'
}

/** 批准/取消后给用户的动作提示（确认框文案）。 */
export function approveConfirmText(task: ScheduleTask): string {
  const args = formatActionArgs(task.action_args)
  const action = args ? `${skillLabel(task.action_skill)}（${args}）` : skillLabel(task.action_skill)
  return (
    `批准定时任务「${task.name}」？\n\n` +
    `到点将无人值守执行：${action}\n` +
    `计划：${scheduleWhen(task)}（${task.timezone}）\n\n` +
    '批准后到点执行会跳过确认环节；急停、策略变更或授权到期都会让授权失效。'
  )
}

export function cancelConfirmText(task: ScheduleTask): string {
  return `取消定时任务「${task.name}」？\n\n取消后不可恢复，无人值守授权将立即作废。`
}
