import { describe, expect, it } from 'vitest'
import { groupPoints, isMonitorGroup, roleLabel, summarizeGroups } from '../src/grouping'
import { HEAT_PICKS } from '../src/heatPicks'
import type { Device, DevicePoint } from '../src/types'

function point(
  name: string,
  label: string,
  value: DevicePoint['value'],
  kind = 'coil',
  unit: string | null = null,
): DevicePoint {
  return {
    name,
    label,
    kind,
    writable: true,
    unit,
    value,
    quality: 'good',
    read_at: null,
    seconds_ago: null,
  }
}

const device: Device = {
  id: 'chiller_plant',
  name: '中央空调冷冻机房',
  transport: 'mock',
  mock: true,
  connected: true,
  points: [
    point('chiller_1_enable', '1#冷水机组启停', true),
    point('chiller_1_run', '1#冷水机组运行', true, 'discrete_input'),
    point('chiller_1_fault', '1#冷水机组故障', false, 'discrete_input'),
    point('chiller_2_enable', '2#冷水机组启停', true),
    point('chiller_2_run', '2#冷水机组运行', false, 'discrete_input'),
    point('chiller_2_fault', '2#冷水机组故障', true, 'discrete_input'),
    point('chiller_2_valve_setpoint', '2#调节阀开度设定', 50, 'holding_register', '%'),
  ],
}

describe('groupPoints', () => {
  it('按组键聚合逐台设备并统计运行/故障台数', () => {
    const groups = groupPoints(device, { chiller: '冷水机组' })

    expect(groups).toHaveLength(1)
    const group = groups[0]
    expect(group.label).toBe('冷水机组')
    expect(group.unitCount).toBe(2)
    expect(group.units.map((unit) => unit.label)).toEqual(['1#冷水机组', '2#冷水机组'])
    expect(group.running).toBe(1)
    expect(group.faults).toBe(1)
    expect(group.roles).toEqual(['enable', 'run', 'fault', 'valve_setpoint'])
    expect(group.analogRoles).toEqual(['valve_setpoint'])
    expect(summarizeGroups(groups)).toEqual({ units: 2, running: 1, faults: 1, stale: 0 })
  })

  it('单台组不带序号后缀', () => {
    const single: Device = {
      ...device,
      points: [
        point('main_breaker_enable', '主断路器合分', true),
        point('main_breaker_run', '主断路器合位', true, 'discrete_input'),
        point('main_breaker_fault', '主断路器故障', false, 'discrete_input'),
      ],
    }
    const groups = groupPoints(single, { main_breaker: '主断路器' })
    expect(groups[0].units[0].label).toBe('主断路器')
    expect(groups[0].units[0].roles.enable.roleLabel).toBe('合分')
    expect(roleLabel('main_breaker', 'run')).toBe('合位')
  })

  it('监测组（kW/V/A）不计入台数', () => {
    const monitor: Device = {
      ...device,
      points: [
        point('power_monitor_power_total', '总有功功率', 1267.25, 'holding_register', 'kW'),
        point('power_monitor_voltage_l_n', 'A相电压', 220, 'input_register', 'V'),
        point('power_monitor_current_a', 'A相电流', 1920, 'input_register', 'A'),
      ],
    }
    const groups = groupPoints(monitor, { power_monitor: '用电监测' })
    expect(isMonitorGroup(groups[0])).toBe(true)
    expect(summarizeGroups(groups)).toEqual({ units: 0, running: 0, faults: 0, stale: 0 })
  })

  it('热力图挑选项不超过 18 行（≤ 原 56 行的 1/3），且不重复画用电监测', () => {
    expect(HEAT_PICKS.length).toBeLessThanOrEqual(18)
    const keys = HEAT_PICKS.map((pick) => `${pick.device}.${pick.group}.${pick.metric}`)
    expect(new Set(keys).size).toBe(keys.length)
    expect(keys.some((key) => key.includes('power_monitor'))).toBe(false)
  })

  it('档案没有分组或点名不属于任何组时返回空（调用方回退逐点平铺）', () => {
    expect(groupPoints(device, undefined)).toEqual([])
    expect(groupPoints(device, {})).toEqual([])
    expect(groupPoints(device, { boiler: '锅炉' })).toEqual([])
  })
})
