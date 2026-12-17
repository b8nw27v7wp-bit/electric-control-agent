import type { Device, DevicePoint, PointValue } from './types'

/**
 * 机房设备分组：把逐台点位（`<组键>_<序号>_<角色>` 或 `<组键>_<角色>`）聚合成
 * 「设备类别 → 逐台」，页面用它显示台数、运行台数、故障台数与逐台明细。
 *
 * 页面不展示逐点平铺：一个机房 20~30 个点会淹没右侧栏，所以按类别汇总数量；
 * 需要看单台时再展开该组。分组元数据来自档案的 `groups` 字段
 * （`GET /api/devices`），档案缺失或点名不匹配时返回空数组，调用方回退到旧的
 * 逐点平铺视图。
 */

export const ROLE_LABELS: Record<string, string> = {
  enable: '启停',
  run: '运行',
  fault: '故障',
  temp_setpoint: '送风温度设定',
  airflow_setpoint: '风量设定',
  direction_setpoint: '风向设定',
  valve_setpoint: '开度设定',
  valve_opening: '实际开度',
  setpoint: '开度设定',
  power_total: '总有功功率',
  voltage_l_n: 'A相电压',
  current_a: 'A相电流',
}

/** 监测类角色：只读的电量读数，不按「台设备」计数（供实时用电折线图取数）。 */
const METER_ROLES = new Set(['power_total', 'voltage_l_n', 'current_a'])

export function isMonitorGroup(group: DeviceGroup): boolean {
  return group.roles.length > 0 && group.roles.every((role) => METER_ROLES.has(role))
}

/** 个别组的角色称谓与通用叫法不同（如断路器是合分/合位）。 */
const GROUP_ROLE_LABELS: Record<string, Record<string, string>> = {
  main_breaker: { enable: '合分', run: '合位', fault: '故障' },
}

export function roleLabel(groupKey: string, role: string): string {
  return GROUP_ROLE_LABELS[groupKey]?.[role] ?? ROLE_LABELS[role] ?? role
}

export interface GroupPoint {
  name: string
  role: string
  roleLabel: string
  unit: string
  value: PointValue
  pointUnit: string | null
  quality: string
}

export interface GroupUnit {
  /** 序号字符串；单台组为空串。 */
  unit: string
  label: string
  roles: Record<string, GroupPoint>
}

export interface DeviceGroup {
  key: string
  label: string
  unitCount: number
  units: GroupUnit[]
  /** 角色顺序：启停/运行/故障在前，其余按出现顺序。 */
  roles: string[]
  hasRun: boolean
  hasFault: boolean
  analogRoles: string[]
  running: number
  faults: number
  /** 运行/故障点位中存在非 good 质量（stale/error/unknown）的台数。 */
  stale: number
  /** 属于该组的全部点名（供热力图聚合取值）。 */
  points: string[]
}

export interface DeviceSummary {
  units: number
  running: number
  faults: number
  /** 汇总范围内读数质量异常的台数（按台去重，跨组累加）。 */
  stale: number
}

const ROLE_ORDER = ['enable', 'run', 'fault']

function splitPointName(
  name: string,
  keys: string[],
): { group: string; unit: string; role: string } | null {
  for (const key of keys) {
    if (!name.startsWith(`${key}_`)) continue
    const rest = name.slice(key.length + 1)
    const match = /^(\d+)_(.+)$/.exec(rest)
    if (match) return { group: key, unit: match[1], role: match[2] }
    return { group: key, unit: '', role: rest }
  }
  return null
}

export function groupPoints(
  device: Device,
  groups: Record<string, string> | undefined,
): DeviceGroup[] {
  if (!groups) return []
  const keys = Object.keys(groups)
  if (!keys.length) return []
  // 最长的组键优先，避免 `hx` 误吞 `hx_control_pump_*` 这类同前缀点名。
  const byLength = [...keys].sort((a, b) => b.length - a.length)
  const buckets = new Map<string, Map<string, GroupUnit>>()
  const roleSeen = new Map<string, string[]>()
  const pointNames = new Map<string, string[]>()

  for (const point of device.points) {
    const parsed = splitPointName(point.name, byLength)
    if (!parsed || !(parsed.group in groups)) return []
    if (!buckets.has(parsed.group)) buckets.set(parsed.group, new Map())
    if (!roleSeen.has(parsed.group)) roleSeen.set(parsed.group, [])
    if (!pointNames.has(parsed.group)) pointNames.set(parsed.group, [])
    const units = buckets.get(parsed.group)!
    if (!units.has(parsed.unit)) {
      const label = parsed.unit ? `${parsed.unit}#${groups[parsed.group]}` : groups[parsed.group]
      units.set(parsed.unit, { unit: parsed.unit, label, roles: {} })
    }
    units.get(parsed.unit)!.roles[parsed.role] = toGroupPoint(point, parsed, parsed.group)
    const roles = roleSeen.get(parsed.group)!
    if (!roles.includes(parsed.role)) roles.push(parsed.role)
    pointNames.get(parsed.group)!.push(point.name)
  }

  const result: DeviceGroup[] = []
  for (const key of keys) {
    const unitsMap = buckets.get(key)
    if (!unitsMap) continue
    const units = [...unitsMap.values()].sort((a, b) => {
      if (a.unit === b.unit) return 0
      if (a.unit === '') return -1
      if (b.unit === '') return 1
      return Number(a.unit) - Number(b.unit)
    })
    const roles = sortRoles(roleSeen.get(key) ?? [])
    const analogRoles = roles.filter((role) => !ROLE_ORDER.includes(role))
    const running = units.filter((unit) => unit.roles.run?.value === true).length
    const faults = units.filter((unit) => unit.roles.fault?.value === true).length
    const stale = units.filter((unit) =>
      (['run', 'fault'] as const).some((role) => {
        const member = unit.roles[role]
        return member !== undefined && member.quality !== 'good'
      }),
    ).length
    result.push({
      key,
      label: groups[key] ?? key,
      unitCount: units.length,
      units,
      roles,
      hasRun: roles.includes('run'),
      hasFault: roles.includes('fault'),
      analogRoles,
      running,
      faults,
      stale,
      points: pointNames.get(key) ?? [],
    })
  }
  return result
}

function toGroupPoint(point: DevicePoint, parsed: { role: string }, groupKey: string): GroupPoint {
  return {
    name: point.name,
    role: parsed.role,
    roleLabel: roleLabel(groupKey, parsed.role),
    unit: point.unit ?? '',
    value: point.value,
    pointUnit: point.unit,
    quality: point.quality,
  }
}

function sortRoles(roles: string[]): string[] {
  const head = ROLE_ORDER.filter((role) => roles.includes(role))
  const tail = roles.filter((role) => !ROLE_ORDER.includes(role))
  return [...head, ...tail]
}

export function summarizeGroups(groups: DeviceGroup[]): DeviceSummary {
  // 监测组（kW/V/A 读数）不算「台设备」，否则配电房会凭空多出 1 台。
  const equipment = groups.filter((group) => !isMonitorGroup(group))
  return {
    units: equipment.reduce((sum, group) => sum + group.unitCount, 0),
    running: equipment.reduce((sum, group) => sum + group.running, 0),
    faults: equipment.reduce((sum, group) => sum + group.faults, 0),
    stale: equipment.reduce((sum, group) => sum + group.stale, 0),
  }
}
