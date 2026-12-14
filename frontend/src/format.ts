import type { PointValue } from './types'

export function fmtValue(value: PointValue | undefined): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'boolean') return value ? '开' : '关'
  if (typeof value === 'number') {
    if (Number.isInteger(value)) return String(value)
    return String(Number(value.toFixed(3)))
  }
  return String(value)
}
