import { describe, expect, it } from 'vitest'
import { fmtValue } from '../src/format'

describe('fmtValue', () => {
  it('保持原有空值、开关与数值格式', () => {
    expect(fmtValue(null)).toBe('—')
    expect(fmtValue(undefined)).toBe('—')
    expect(fmtValue(true)).toBe('开')
    expect(fmtValue(false)).toBe('关')
    expect(fmtValue(60)).toBe('60')
    expect(fmtValue(1.23456)).toBe('1.235')
    expect(fmtValue(1.2)).toBe('1.2')
  })
})
