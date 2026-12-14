import { describe, expect, it } from 'vitest'
import { ref } from 'vue'
import { useTelemetry } from '../src/composables/useTelemetry'
import {
  collectPoints,
  integrateEnergy,
  sampleDevices,
} from '../src/telemetry'
import type { Device, DevicePoint } from '../src/types'

function point(
  name: string,
  value: DevicePoint['value'],
  unit: string | null,
  kind = 'holding_register',
  quality = 'good',
): DevicePoint {
  return {
    name,
    label: name,
    kind,
    writable: false,
    unit,
    value,
    quality,
    read_at: null,
    seconds_ago: null,
  }
}

function meter(power: number | null, quality = 'good'): Device {
  return {
    id: 'energy_meter',
    name: '三相电表',
    transport: 'mock',
    mock: true,
    connected: true,
    points: [
      point('power_total', power, 'kW', 'holding_register', quality),
      point('voltage_l_n', 220, 'V'),
      point('current_a', 10, 'A'),
      point('main_breaker', false, null, 'coil'),
    ],
  }
}

describe('integrateEnergy', () => {
  it('按梯形积分估算用电量', () => {
    expect(integrateEnergy(3.2, 3.2, 1)).toBeCloseTo(3.2 / 3600, 10)
    expect(integrateEnergy(2, 4, 1)).toBeCloseTo(3 / 3600, 10)
  })

  it('读数缺失或断档时不凭空补算', () => {
    expect(integrateEnergy(null, 4, 1)).toBe(0)
    expect(integrateEnergy(2, null, 1)).toBe(0)
    expect(integrateEnergy(2, 2, 0)).toBe(0)
    expect(integrateEnergy(2, 2, 10)).toBe(0)
  })
})

describe('sampleDevices', () => {
  it('第一个样本电量从 0 开始，后续按功率累加', () => {
    const first = sampleDevices([meter(3.2)], 1_000, null)
    const second = sampleDevices([meter(3.2)], 2_000, first)

    expect(first.energyKwh).toBe(0)
    expect(second.energyKwh).toBeCloseTo(3.2 / 3600, 10)
    expect(second.powerKw).toBe(3.2)
    expect(second.voltageV).toBe(220)
    expect(second.currentA).toBe(10)
  })

  it('quality 不是 good 时功率为空且电量暂停', () => {
    const first = sampleDevices([meter(3.2)], 1_000, null)
    const stale = sampleDevices([meter(3.2, 'stale')], 2_000, first)

    expect(stale.powerKw).toBeNull()
    expect(stale.energyKwh).toBe(first.energyKwh)
  })

  it('拍平点表供按 device.point 取值', () => {
    const points = collectPoints([meter(3.2)])

    expect(points['energy_meter.power_total']).toEqual({ value: 3.2, quality: 'good' })
    expect(points['energy_meter.main_breaker']).toEqual({ value: false, quality: 'good' })
  })
})

describe('useTelemetry', () => {
  it('每次状态更新记录一个样本，限制长度并跟踪峰值', () => {
    let clock = 0
    const devices = ref<Device[]>([])
    const telemetry = useTelemetry(devices, { now: () => clock, maxSamples: 3 })

    devices.value = [meter(3.2)]
    clock = 1_000
    devices.value = [meter(5)]
    clock = 2_000
    devices.value = [meter(2)]
    clock = 3_000
    devices.value = [meter(4)]

    expect(telemetry.samples.value.map((sample) => sample.t)).toEqual([1_000, 2_000, 3_000])
    expect(telemetry.powerSeries.value.map((item) => item.v)).toEqual([5, 2, 4])
    expect(telemetry.peak.value?.v).toBe(5)
    expect(telemetry.energyKwh.value).toBeGreaterThan(0)
    telemetry.stop()
  })

  it('丢弃窗口外的旧样本', () => {
    let clock = 0
    const devices = ref<Device[]>([])
    const telemetry = useTelemetry(devices, { now: () => clock, windowMs: 2_500 })

    devices.value = [meter(1)]
    clock = 1_000
    devices.value = [meter(1)]
    clock = 3_000
    devices.value = [meter(1)]

    expect(telemetry.samples.value.map((sample) => sample.t)).toEqual([1_000, 3_000])
    telemetry.stop()
  })
})
