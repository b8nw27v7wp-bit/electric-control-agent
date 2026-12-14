import type { Device, ReadingEvent } from './types'

export type { ReadingEvent } from './types'

/**
 * 解析一个 SSE 帧（已按空行切开）。
 *
 * - 以 `:` 开头的行是注释/心跳（`: ping`），忽略；
 * - `event:` 缺省为 `message`；
 * - 多条 `data:` 按规范用 `\n` 连接；
 * - 没有任何 `data:` 时返回 `null`（纯心跳帧不产生事件）；
 * - 同时接受 `\r\n` 与 `\n` 换行。
 */
export function parseSseFrame(block: string): { event: string; data: string } | null {
  let event = 'message'
  const data: string[] = []
  for (const raw of block.split(/\r?\n/)) {
    if (!raw || raw.startsWith(':')) continue
    const colon = raw.indexOf(':')
    const field = colon === -1 ? raw : raw.slice(0, colon)
    let value = colon === -1 ? '' : raw.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'event') event = value
    else if (field === 'data') data.push(value)
  }
  if (data.length === 0) return null
  return { event, data: data.join('\n') }
}

/**
 * 把一条读数并入设备列表，返回新的数组与新的设备/点对象。
 *
 * 未知设备或未知点原样返回输入（不凭空造点），调用方可用引用相等判断是否命中。
 */
export function applyReading(devices: Device[], reading: ReadingEvent): Device[] {
  const deviceIndex = devices.findIndex((device) => device.id === reading.device_id)
  if (deviceIndex === -1) return devices
  const device = devices[deviceIndex]
  const pointIndex = device.points.findIndex((point) => point.name === reading.point)
  if (pointIndex === -1) return devices

  const points = device.points.slice()
  points[pointIndex] = {
    ...points[pointIndex],
    value: reading.value,
    unit: reading.unit,
    quality: reading.quality,
    read_at: reading.read_at,
    seconds_ago: reading.seconds_ago,
  }
  const next = devices.slice()
  next[deviceIndex] = { ...device, points }
  return next
}

/**
 * 全量快照：逐条套用 `applyReading`，未知点同样保持原样。
 *
 * `quality` 一律以服务端为准：前端不按 `read_at` 自己推陈旧——
 * SSE 只在值/质量变化时推送，值稳定的点不会有事件，本地按时间判陈旧
 * 会把健康点误标成 `stale`。
 */
export function applySnapshot(devices: Device[], readings: ReadingEvent[]): Device[] {
  return readings.reduce(applyReading, devices)
}
