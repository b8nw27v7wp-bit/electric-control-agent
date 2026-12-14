import type { SeriesPoint } from './types'

export interface PlotPoint {
  x: number
  y: number
}

/** 相邻样本间隔超过 `maxGapMs` 就断开折线，避免把断档画成一条连续的线。 */
export function splitGaps(points: SeriesPoint[], maxGapMs = 5000): SeriesPoint[][] {
  const segments: SeriesPoint[][] = []
  let current: SeriesPoint[] = []
  let previous: SeriesPoint | null = null

  for (const point of points) {
    if (previous && point.t - previous.t > maxGapMs) {
      if (current.length) segments.push(current)
      current = []
    }
    current.push(point)
    previous = point
  }
  if (current.length) segments.push(current)
  return segments
}

function round(value: number): number {
  return Math.round(value * 100) / 100
}

export function linePath(points: PlotPoint[]): string {
  if (!points.length) return ''
  return points
    .map((point, index) => `${index === 0 ? 'M' : 'L'}${round(point.x)},${round(point.y)}`)
    .join(' ')
}

export function areaPath(points: PlotPoint[], baselineY: number): string {
  if (!points.length) return ''
  const first = points[0]
  const last = points[points.length - 1]
  return `${linePath(points)} L${round(last.x)},${round(baselineY)} L${round(first.x)},${round(baselineY)} Z`
}

export function normalize(value: number, lo: number, hi: number): number {
  if (!Number.isFinite(value) || !Number.isFinite(lo) || !Number.isFinite(hi) || hi <= lo) {
    return 0
  }
  return Math.min(1, Math.max(0, (value - lo) / (hi - lo)))
}

// 单一暖色相（橙棕）顺序色阶：低负载接近纸面，高负载收进深琥珀。
const HEAT_STOPS = [
  [253, 241, 231],
  [245, 176, 113],
  [154, 52, 18],
] as const

/** 热力图色阶：单一暖色相，浅 → 深。输入会自动夹到 0..1。 */
export function heatColor(ratio: number): string {
  const value = normalize(ratio, 0, 1)
  const scaled = value * (HEAT_STOPS.length - 1)
  const index = Math.min(HEAT_STOPS.length - 2, Math.floor(scaled))
  const fraction = scaled - index
  const from = HEAT_STOPS[index]
  const to = HEAT_STOPS[index + 1]
  const rgb = from.map((channel, i) => Math.round(channel + (to[i] - channel) * fraction))
  return `rgb(${rgb.join(', ')})`
}

/** 图表读数：保留有限小数，去掉无意义的尾零。 */
export function formatNumber(value: number, digits = 2): string {
  if (!Number.isFinite(value)) return '—'
  const text = value.toFixed(digits)
  if (!text.includes('.')) return text
  return text.replace(/0+$/, '').replace(/\.$/, '')
}

/** 坐标轴刻度：按数值跨度决定小数位，避免三行刻度显示成同一个数。 */
export function formatAxis(value: number, span: number): string {
  if (!Number.isFinite(value)) return '—'
  const step = Math.abs(span) / 2
  if (step >= 10) return value.toFixed(0)
  if (step >= 1) return value.toFixed(1)
  if (step >= 0.05) return value.toFixed(2)
  if (step >= 0.005) return value.toFixed(3)
  return value.toFixed(4)
}
