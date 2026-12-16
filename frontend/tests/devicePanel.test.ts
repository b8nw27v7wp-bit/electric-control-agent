import { createApp, type App as VueApp } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import DevicePanel from '../src/components/DevicePanel.vue'
import type { Device, DeviceProfile } from '../src/types'

const devices: Device[] = [
  {
    id: 'relay_board_1',
    name: '8路继电器板',
    transport: 'mock',
    mock: true,
    connected: true,
    points: [
      {
        name: 'relay_3',
        label: '3号照明回路',
        kind: 'coil',
        writable: true,
        unit: null,
        value: true,
        quality: 'good',
        read_at: null,
        seconds_ago: null,
      },
    ],
  },
  {
    id: 'no_profile',
    name: '无档案设备',
    transport: 'mock',
    mock: false,
    connected: false,
    points: [],
  },
]

const profiles: DeviceProfile[] = [
  {
    id: 'relay_board_1',
    name: '8路继电器板',
    transport: 'mock',
    word_order: 'big',
    exclusive_write: true,
    connected: true,
    mock: true,
    points: [
      {
        name: 'relay_3',
        label: '3号照明回路',
        kind: 'coil',
        address: 2,
        dtype: 'bool',
        register_count: 1,
        scale: 1,
        offset: 0,
        unit: null,
        writable: true,
        min: null,
        max: null,
        stale_after_s: 5,
        min_interval_s: 0.5,
        emergency_stop: true,
        emergency_value: false,
      },
    ],
  },
]

let app: VueApp | null = null
let host: HTMLElement | null = null

function mount(): HTMLElement {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(DevicePanel, { devices, profiles, poller: null })
  app.mount(host)
  return host
}

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
})

describe('DevicePanel 点表', () => {
  it('按设备 id 匹配档案，渲染只读的点表列', () => {
    const root = mount()
    const details = root.querySelector('details.point-table')
    expect(details).not.toBeNull()

    expect(details!.querySelector('summary')!.textContent).toContain('点表')
    const meta = details!.querySelector('.point-table-meta')!.textContent!.replace(/\s+/g, ' ')
    expect(meta).toContain('字序 big')
    expect(meta).toContain('独占写 开')

    const headers = [...details!.querySelectorAll('th')].map((th) => th.textContent!.trim())
    expect(headers).toEqual([
      '点名',
      '地址',
      '类型',
      '缩放',
      '量程',
      '可写',
      '陈旧s',
      '间隔s',
      '急停',
    ])

    const cells = [...details!.querySelectorAll('tbody td')].map((td) =>
      td.textContent!.replace(/\s+/g, ' ').trim(),
    )
    expect(cells).toEqual(['3号照明回路', '2', 'bool', '1 +0', '—', '是', '5', '0.5', '是'])
  })

  it('点表没有任何写入控件，且无档案的设备不显示折叠', () => {
    const root = mount()
    const details = root.querySelector('details.point-table')
    expect(details!.querySelectorAll('button, input, select, a').length).toBe(0)
    expect(root.querySelectorAll('details.point-table')).toHaveLength(1)
  })
})

describe('DevicePanel 模拟控制入口（回归）', () => {
  it('机房 Mock 设备也显示并可触发模拟控制', () => {
    const roomDevice: Device = {
      id: 'fresh_air_plant',
      name: '新风机房',
      transport: 'mock',
      mock: true,
      connected: true,
      points: [],
    }
    const opened: string[] = []
    const roomHost = document.createElement('div')
    document.body.appendChild(roomHost)
    const roomApp = createApp(DevicePanel, {
      devices: [roomDevice],
      profiles: [],
      poller: null,
      onOpenMock: (device: Device) => opened.push(device.id),
    })
    roomApp.mount(roomHost)
    const button = roomHost.querySelector('button[data-testid="open-mock"]') as HTMLButtonElement | null
    expect(button).not.toBeNull()
    expect(button!.textContent).toContain('模拟控制')
    button!.click()
    expect(opened).toEqual(['fresh_air_plant'])
    roomApp.unmount()
    roomHost.remove()
  })
})
