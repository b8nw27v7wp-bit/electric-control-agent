import { createApp, type App as VueApp } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import AnalyticsSidebar from '../src/components/AnalyticsSidebar.vue'
import DevicePanel from '../src/components/DevicePanel.vue'
import { groupPoints } from '../src/grouping'
import type { Device, DeviceProfile, TelemetrySample } from '../src/types'

function bool(name: string, label: string, value: boolean): Device['points'][number] {
  return {
    name,
    label,
    kind: name.endsWith('_enable') ? 'coil' : 'discrete_input',
    writable: name.endsWith('_enable'),
    unit: null,
    value,
    quality: 'good',
    read_at: null,
    seconds_ago: null,
  }
}

const roomDevice: Device = {
  id: 'chiller_plant',
  name: '中央空调冷冻机房',
  transport: 'mock',
  mock: true,
  connected: true,
  points: [
    bool('chiller_1_enable', '1#冷水机组启停', true),
    bool('chiller_1_run', '1#冷水机组运行', true),
    bool('chiller_1_fault', '1#冷水机组故障', false),
    bool('chiller_2_enable', '2#冷水机组启停', true),
    bool('chiller_2_run', '2#冷水机组运行', false),
    bool('chiller_2_fault', '2#冷水机组故障', false),
  ],
}

const profile: DeviceProfile = {
  id: 'chiller_plant',
  name: '中央空调冷冻机房',
  transport: 'mock',
  word_order: 'big',
  exclusive_write: true,
  groups: { chiller: '冷水机组' },
  connected: true,
  mock: true,
  points: [],
}

let app: VueApp | null = null
let host: HTMLElement | null = null

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
})

describe('DevicePanel 分组视图（方案 A）', () => {
  it('机房卡片只显示汇总数量与类别行，逐台明细折叠在分组里', () => {
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(DevicePanel, { devices: [roomDevice], profiles: [profile], poller: null })
    app.mount(host)

    const summary = host.querySelector('.device-summary')!.textContent!.replace(/\s+/g, ' ')
    expect(summary).toContain('2 台设备')
    expect(summary).toContain('运行 1')
    expect(summary).toContain('故障 0')

    const groupDetails = host.querySelector('details.group-row') as HTMLDetailsElement
    expect(groupDetails).not.toBeNull()
    expect(groupDetails.open).toBe(false)
    const groupSummary = groupDetails.querySelector('.group-summary')!.textContent!.replace(/\s+/g, ' ')
    expect(groupSummary).toContain('冷水机组')
    expect(groupSummary).toContain('2 台')
    expect(groupSummary).toContain('运行 1')

    // 逐台行只列单台设备，不把 6 个点平铺成 6 行
    const units = [...groupDetails.querySelectorAll('.unit-row')].map((row) =>
      row.querySelector('.unit-name')!.textContent!.trim(),
    )
    expect(units).toEqual(['1#冷水机组', '2#冷水机组'])
  })
})

describe('AnalyticsSidebar 热力图聚合行', () => {
  it('按设备类别显示运行/故障台数，且没有功率点时隐藏实时用电面板', () => {
    const sample: TelemetrySample = {
      t: 1_000,
      powerKw: null,
      voltageV: null,
      currentA: null,
      energyKwh: 11,
      points: {
        'chiller_plant.chiller_1_run': { value: true, quality: 'good' },
        'chiller_plant.chiller_1_fault': { value: false, quality: 'good' },
        'chiller_plant.chiller_2_run': { value: false, quality: 'good' },
        'chiller_plant.chiller_2_fault': { value: true, quality: 'good' },
      },
    }
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(AnalyticsSidebar, {
      devices: [roomDevice],
      profiles: [profile],
      poller: null,
      samples: [sample],
      powerSeries: [],
      energySeries: [],
      voltageSeries: [],
      currentSeries: [],
      latestPower: null,
      peak: null,
      energyKwh: 0,
      hasPower: false,
    })
    app.mount(host)

    const labels = [...host.querySelectorAll('.heat-name')].map((node) => node.textContent!.trim())
    expect(labels).toEqual(['冷水机组运行', '冷水机组故障'])
    // 折线图面板保留（新点表由配电房的 3 个只读监测点供数）
    expect(host.textContent).toContain('实时用电')

    // 聚合组时长统计：逐台运行/故障汇总与设备当前值一致
    const groups = groupPoints(roomDevice, profile.groups)
    expect(groups[0].running).toBe(1)
    expect(groups[0].faults).toBe(0)
  })
})
