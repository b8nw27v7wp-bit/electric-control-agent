import type { Device, DevicePoint, PointCell, TelemetrySample } from './types'

/** 折线图保留的窗口；热力图只取其中最近的一小段。 */
export const TELEMETRY_WINDOW_MS = 120_000
/** 180 个 1s 样本，足以覆盖 2 分钟窗口并容忍少量重复刷新。 */
export const TELEMETRY_MAX_SAMPLES = 180

/**
 * 两次采样间隔超过该值时不再补算电量。
 *
 * 页面被后台节流、连接中断或机器休眠后，1s 轮询会断档；按断档时长补算
 * 等于凭空造电量，所以宁可让这一段电量缺失。
 */
const MAX_ENERGY_GAP_S = 5

function numeric(point: DevicePoint | undefined): number | null {
  if (!point || point.quality !== 'good') return null
  const value = point.value
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function findByUnit(
  devices: Device[],
  unit: string,
  preferredName: string,
): DevicePoint | undefined {
  const candidates = devices
    .flatMap((device) => device.points)
    .filter((point) => point.unit === unit)
  return candidates.find((point) => point.name === preferredName) ?? candidates[0]
}

/** 当前总有功功率点；优先按点名匹配，其次取第一个 kW 点。 */
export function findPowerPoint(devices: Device[]): DevicePoint | undefined {
  return findByUnit(devices, 'kW', 'power_total')
}

export function findVoltagePoint(devices: Device[]): DevicePoint | undefined {
  return findByUnit(devices, 'V', 'voltage_l_n')
}

export function findCurrentPoint(devices: Device[]): DevicePoint | undefined {
  return findByUnit(devices, 'A', 'current_a')
}

/**
 * 梯形积分：用前后两次功率估算这段时间的用电量。
 *
 * 任一端缺失（读数失败、quality 非 good）或间隔异常时返回 0，不猜测。
 */
export function integrateEnergy(
  previousKw: number | null,
  currentKw: number | null,
  seconds: number,
): number {
  if (previousKw === null || currentKw === null) return 0
  if (!Number.isFinite(seconds) || seconds <= 0 || seconds > MAX_ENERGY_GAP_S) return 0
  return ((previousKw + currentKw) / 2) * (seconds / 3600)
}

/** 把一次 `/api/state` 的所有点拍平成 `device.point` 索引，供热力图按行取值。 */
export function collectPoints(devices: Device[]): Record<string, PointCell> {
  const points: Record<string, PointCell> = {}
  for (const device of devices) {
    for (const point of device.points) {
      points[`${device.id}.${point.name}`] = {
        value: point.value,
        quality: point.quality || 'unknown',
      }
    }
  }
  return points
}

/**
 * 生成一次遥测快照。
 *
 * 电量只在上一次样本存在且两次功率读数都有效时累加；第一个样本从 0 开始。
 */
export function sampleDevices(
  devices: Device[],
  t: number,
  previous: TelemetrySample | null,
): TelemetrySample {
  const powerKw = numeric(findPowerPoint(devices))
  const voltageV = numeric(findVoltagePoint(devices))
  const currentA = numeric(findCurrentPoint(devices))
  const seconds = previous ? (t - previous.t) / 1000 : 0
  const energyKwh = previous
    ? previous.energyKwh + integrateEnergy(previous.powerKw, powerKw, seconds)
    : 0

  return {
    t,
    powerKw,
    voltageV,
    currentA,
    energyKwh,
    points: collectPoints(devices),
  }
}
