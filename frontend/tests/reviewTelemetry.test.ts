import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { splitGaps } from '../src/charts'
import {
  SSE_RECONCILE_MS,
  TELEMETRY_SAMPLE_MS,
  useSwitchboard,
} from '../src/composables/useSwitchboard'
import { useTelemetry } from '../src/composables/useTelemetry'
import type { StateResponse } from '../src/types'

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

/** 保持打开的 SSE 流；返回 controller 以便测试主动结束/握坏流。 */
function openStream(chunks: string[]): { response: Response; close: () => void } {
  const encoder = new TextEncoder()
  let streamController: ReadableStreamDefaultController<Uint8Array> | null = null
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      streamController = controller
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
    },
  })
  return {
    response: { ok: true, status: 200, body } as unknown as Response,
    close: () => streamController?.close(),
  }
}

const powerDevice = {
  id: 'energy_meter',
  name: '三相电表',
  transport: 'mock',
  mock: true,
  connected: true,
  points: [
    {
      name: 'power_total',
      label: '总有功功率',
      kind: 'holding_register',
      writable: false,
      unit: 'kW',
      value: 3.6,
      quality: 'good',
      read_at: '2026-12-15T00:00:00Z',
      seconds_ago: 0.1,
    },
  ],
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  localStorage.clear()
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function wireServer(options: {
  stateCalls: () => void
  failState: () => boolean
  /** 半开流被看门狗判死后，重连 `/api/events` 也失败（模拟网络仍断）。 */
  failEventsReconnect?: () => boolean
}): { close: () => void } {
  let streamHandle: { response: Response; close: () => void } | null = null
  fetchMock.mockImplementation((path: string) => {
    if (path === '/api/models') {
      return Promise.resolve(
        response({
          default: 'echo',
          providers: [{ name: 'echo', kind: 'echo', model: 'echo', key_set: true }],
        }),
      )
    }
    if (path === '/api/scenes') return Promise.resolve(response({}))
    if (path === '/api/devices') return Promise.resolve(response({ devices: [] }))
    if (path.startsWith('/api/history')) {
      return Promise.resolve(
        response({ enabled: false, sessions: [], messages: [], samples: [] }),
      )
    }
    if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
    if (path === '/api/state') {
      if (options.failState()) return Promise.reject(new Error('network down'))
      options.stateCalls()
      const state: StateResponse = {
        devices: [powerDevice],
        halted: false,
        audit_degraded: false,
        audit_error: null,
        poller: null,
      }
      return Promise.resolve(response(state))
    }
    if (path === '/api/events') {
      if (options.failEventsReconnect?.()) return Promise.reject(new Error('network down'))
      streamHandle = openStream(['event: hello\ndata: {"ok":true}\n\n'])
      return Promise.resolve(streamHandle.response)
    }
    return Promise.resolve(response({}, 500))
  })
  return { close: () => streamHandle?.close() }
}

describe('SSE 模式下的遥测采样（回归）', () => {
  it('SSE 正常且读数不变时仍按 1s 采样：电量持续累计、折线不断段', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let stateCalls = 0
    wireServer({
      stateCalls: () => {
        stateCalls += 1
      },
      failState: () => false,
    })

    const board = useSwitchboard()
    const telemetry = useTelemetry(board.devices, { restore: false })
    await board.start()
    await vi.waitFor(() => expect(board.devices.value.length).toBe(1))

    const callsAfterStart = stateCalls
    await vi.advanceTimersByTimeAsync(6_000)

    // 对账仍是 5s 级低频：6s 内只应多 1 次（而不是每秒一次）。
    expect(stateCalls - callsAfterStart).toBeLessThanOrEqual(2)
    // 但遥测样本每 ~1s 一个，且间隔不超过电量积分/断线阈值 5s。
    const times = telemetry.samples.value.map((sample) => sample.t)
    expect(times.length).toBeGreaterThanOrEqual(5)
    for (let i = 1; i < times.length; i += 1) {
      expect(times[i] - times[i - 1]).toBeLessThanOrEqual(TELEMETRY_SAMPLE_MS + 100)
    }
    expect(TELEMETRY_SAMPLE_MS).toBeLessThan(SSE_RECONCILE_MS)

    // 3.6 kW 持续 ~6s：电量应接近 3.6 * elapsed / 3600，而不是停在 0。
    const elapsedS = (times[times.length - 1] - times[0]) / 1000
    expect(elapsedS).toBeGreaterThanOrEqual(5)
    expect(telemetry.energyKwh.value).toBeCloseTo((3.6 * elapsedS) / 3600, 3)

    // 折线不应在 5s 对账周期处被切段。
    expect(splitGaps(telemetry.powerSeries.value, 5000).length).toBe(1)

    telemetry.stop()
    board.stop()
  })

  it('SSE 静默超过心跳窗口且轮询失败时停止采样，不凭空累计电量', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let failState = false
    let eventsCalls = 0
    wireServer({
      stateCalls: () => {},
      failState: () => failState,
      failEventsReconnect: () => {
        eventsCalls += 1
        return eventsCalls > 1
      },
    })

    const board = useSwitchboard()
    const telemetry = useTelemetry(board.devices, { restore: false })
    await board.start()
    await vi.waitFor(() => expect(board.devices.value.length).toBe(1))

    // 流一直保持打开但不再发送任何字节（含心跳）；service 层进入静默。
    await vi.advanceTimersByTimeAsync(2_000)
    failState = true
    await vi.advanceTimersByTimeAsync(25_000)

    const settled = telemetry.samples.value.length
    const energyBefore = telemetry.energyKwh.value
    await vi.advanceTimersByTimeAsync(10_000)

    expect(telemetry.samples.value.length).toBe(settled)
    expect(telemetry.energyKwh.value).toBe(energyBefore)

    telemetry.stop()
    board.stop()
  })
})
