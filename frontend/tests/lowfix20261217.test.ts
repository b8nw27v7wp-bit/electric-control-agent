import { createApp, ref, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useTelemetry } from '../src/composables/useTelemetry'
import type { Device, DevicePoint } from '../src/types'

function response(data: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

function point(
  name: string,
  value: DevicePoint['value'],
  unit: string | null,
  kind = 'holding_register',
): DevicePoint {
  return {
    name,
    label: name,
    kind,
    writable: false,
    unit,
    value,
    quality: 'good',
    read_at: null,
    seconds_ago: null,
  }
}

function meter(power: number, voltage = 220): Device {
  return {
    id: 'energy_meter',
    name: '三相电表',
    transport: 'mock',
    mock: true,
    connected: true,
    points: [
      point('power_total', power, 'kW'),
      point('voltage_l_n', voltage, 'V'),
      point('current_a', 10, 'A'),
    ],
  }
}

function restoredPayload(peakKw: number, samples: Array<[number, number]>) {
  return {
    enabled: true,
    sample_interval_s: 5,
    energy_kwh: 5,
    peak_kw: peakKw,
    peak_at: new Date(9_000).toISOString(),
    voltage_v: 220,
    current_a: 10,
    circuits: {},
    samples: samples.map(([t, power]) => ({
      t,
      power_kw: power,
      voltage_v: 220,
      current_a: 10,
      energy_kwh: 5,
      circuits: {},
    })),
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('useTelemetry.stop()', () => {
  it('调用 stop 后 devices 变化不再增加样本，也不覆盖峰值', () => {
    let clock = 0
    const devices = ref<Device[]>([])
    const telemetry = useTelemetry(devices, { now: () => clock })

    devices.value = [meter(2)]
    clock = 1_000
    devices.value = [meter(3)]
    expect(telemetry.samples.value.map((sample) => sample.t)).toEqual([0, 1_000])

    const samplesBefore = telemetry.samples.value
    const peakBefore = telemetry.peak.value
    expect(peakBefore?.v).toBe(3)

    telemetry.stop()
    clock = 2_000
    devices.value = [meter(9)]
    clock = 3_000
    devices.value = [meter(1)]

    expect(telemetry.samples.value).toBe(samplesBefore)
    expect(telemetry.samples.value.map((sample) => sample.t)).toEqual([0, 1_000])
    expect(telemetry.peak.value).toBe(peakBefore)
    expect(telemetry.peak.value?.v).toBe(3)

    // 幂等：重复 stop 不抛错。
    telemetry.stop()
  })

  it('stop 后尚未返回的 restore 结果不再写入 samples/peak', async () => {
    let clock = 10_000
    const devices = ref<Device[]>([])
    let resolveFetch: ((value: Response) => void) | null = null
    const fetchMock = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveFetch = resolve
        }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const telemetry = useTelemetry(devices, {
      restore: true,
      now: () => clock,
      windowMs: 120_000,
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)

    // 请求在途时已有一个实时样本。
    devices.value = [meter(2)]
    const samplesBefore = telemetry.samples.value
    const peakBefore = telemetry.peak.value
    expect(samplesBefore.map((sample) => sample.t)).toEqual([10_000])
    expect(peakBefore?.v).toBe(2)

    telemetry.stop()
    expect(resolveFetch).not.toBeNull()
    resolveFetch!(
      response(
        restoredPayload(9, [
          [7_000, 8],
          [9_000, 7],
        ]),
      ),
    )
    // 让 fetch → response.json → restore 的微任务链全部跑完。
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(telemetry.samples.value).toBe(samplesBefore)
    expect(telemetry.samples.value.map((sample) => sample.t)).toEqual([10_000])
    expect(telemetry.peak.value).toBe(peakBefore)
    expect(telemetry.peak.value?.v).toBe(2)
    expect(telemetry.energyKwh.value).toBe(0)
  })

  it('stop 后再手动调用 restore 不再发请求也不写状态', async () => {
    let clock = 10_000
    const devices = ref<Device[]>([])
    const fetchMock = vi.fn().mockResolvedValue(response(restoredPayload(9, [[9_000, 8]])))
    vi.stubGlobal('fetch', fetchMock)

    const telemetry = useTelemetry(devices, {
      now: () => clock,
      windowMs: 120_000,
    })
    telemetry.stop()
    await telemetry.restore()

    expect(fetchMock).not.toHaveBeenCalled()
    expect(telemetry.samples.value).toEqual([])
    expect(telemetry.peak.value).toBeNull()
  })
})

describe('App.vue 卸载清理', () => {
  const boardStop = vi.fn()
  const boardStart = vi.fn().mockResolvedValue(undefined)
  const telemetryStop = vi.fn()
  const schedulesStop = vi.fn()

  beforeEach(() => {
    vi.resetModules()
  })

  it('卸载时同时调用 useTelemetry、useSwitchboard 与 useSchedules 的 stop', async () => {
    vi.doMock('../src/composables/useSwitchboard', async () => {
      const { ref: vueRef } = await import('vue')
      return {
        useSwitchboard: () => ({
          provider: vueRef(''),
          modelLabel: vueRef(''),
          providers: vueRef([]),
          scenes: vueRef({}),
          devices: vueRef([]),
          deviceProfiles: vueRef({}),
          poller: vueRef(null),
          auditRecords: vueRef([]),
          auditEmpty: vueRef(''),
          auditInfo: vueRef(''),
          messages: vueRef([]),
          emptyMessage: vueRef(''),
          historySessions: vueRef([]),
          sessionId: vueRef(null),
          pending: vueRef(null),
          confirmVisible: vueRef(false),
          mockDevice: vueRef(null),
          halted: vueRef(false),
          bannerText: vueRef(''),
          connectionText: vueRef(''),
          connectionState: vueRef('idle'),
          toast: vueRef({ text: '', bad: false, visible: false }),
          token: vueRef(''),
          busy: vueRef(false),
          updateToken: vi.fn(),
          selectProvider: vi.fn(),
          reloadModels: vi.fn(),
          refreshState: vi.fn(),
          runScene: vi.fn(),
          confirmPending: vi.fn(),
          closeModals: vi.fn(),
          openMock: vi.fn(),
          sendChat: vi.fn(),
          newSession: vi.fn(),
          openHistorySession: vi.fn(),
          renameHistorySession: vi.fn(),
          deleteHistorySession: vi.fn(),
          dropSession: vi.fn(),
          emergencyStop: vi.fn(),
          resume: vi.fn(),
          showToast: vi.fn(),
          start: boardStart,
          stop: boardStop,
        }),
      }
    })
    vi.doMock('../src/composables/useTelemetry', async () => {
      const { ref: vueRef } = await import('vue')
      return {
        useTelemetry: () => ({
          samples: vueRef([]),
          peak: vueRef(null),
          latest: vueRef(null),
          powerSeries: vueRef([]),
          voltageSeries: vueRef([]),
          currentSeries: vueRef([]),
          energySeries: vueRef([]),
          energyKwh: vueRef(0),
          hasPower: vueRef(false),
          restoring: vueRef(false),
          restore: vi.fn(),
          stop: telemetryStop,
        }),
      }
    })
    vi.doMock('../src/composables/useSchedules', async () => {
      const { ref: vueRef } = await import('vue')
      return {
        useSchedules: () => ({
          enabled: vueRef(false),
          running: vueRef(false),
          timezone: vueRef(''),
          tasks: vueRef([]),
          recentRuns: vueRef([]),
          runsByTask: vueRef({}),
          runsLoading: vueRef({}),
          runsError: vueRef({}),
          loaded: vueRef(false),
          loading: vueRef(false),
          error: vueRef(null),
          busy: vueRef(false),
          refresh: vi.fn(),
          start: vi.fn().mockResolvedValue(undefined),
          stop: schedulesStop,
          approve: vi.fn(),
          cancel: vi.fn(),
          plan: vi.fn(),
          loadRuns: vi.fn(),
        }),
      }
    })
    for (const name of [
      'AnalyticsSidebar',
      'AuditPanel',
      'ChatPanel',
      'ConfirmDialog',
      'MockDialog',
      'SchedulePanel',
      'SettingsDialog',
      'TopBar',
    ]) {
      vi.doMock(`../src/components/${name}.vue`, () => ({
        default: { name: `${name}Stub`, render: () => null },
      }))
    }

    const { default: App } = await import('../src/App.vue')
    const host = document.createElement('div')
    document.body.appendChild(host)
    let app: VueApp | null = null
    try {
      app = createApp(App)
      app.mount(host)
      app.unmount()
      app = null
    } finally {
      app?.unmount()
      host.remove()
    }

    expect(telemetryStop).toHaveBeenCalledTimes(1)
    expect(boardStop).toHaveBeenCalledTimes(1)
    expect(schedulesStop).toHaveBeenCalledTimes(1)
  })
})
