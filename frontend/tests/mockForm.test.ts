import { describe, expect, it } from 'vitest'
import { parseMockSeedValue } from '../src/mockForm'

describe('parseMockSeedValue', () => {
  it('布尔点位只接受明确的真/假写法', () => {
    expect(parseMockSeedValue('coil', 'true')).toEqual({ ok: true, value: true })
    expect(parseMockSeedValue('coil', ' FALSE ')).toEqual({ ok: true, value: false })
    expect(parseMockSeedValue('discrete_input', '开')).toEqual({ ok: true, value: true })
    for (const bad of ['', '   ', 'ture', 'yes please', '2']) {
      expect(parseMockSeedValue('coil', bad).ok).toBe(false)
    }
  })

  it('数值点位拒绝空串、NaN 与 Infinity', () => {
    expect(parseMockSeedValue('holding_register', ' 12.5 ')).toEqual({ ok: true, value: 12.5 })
    expect(parseMockSeedValue('holding_register', '-3')).toEqual({ ok: true, value: -3 })
    for (const bad of ['', '  ', 'abc', '1e999', '-Infinity']) {
      expect(parseMockSeedValue('holding_register', bad).ok).toBe(false)
    }
  })
})
