import { createApp, nextTick, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, PROBE_TIMEOUT_MS } from '../src/api'
import AnalyticsSidebar from '../src/components/AnalyticsSidebar.vue'
import ChatPanel from '../src/components/ChatPanel.vue'
import SettingsDialog from '../src/components/SettingsDialog.vue'
import { useSettings } from '../src/composables/useSettings'
import { useSwitchboard } from '../src/composables/useSwitchboard'
import { useTelemetry } from '../src/composables/useTelemetry'
import { mergeStateSnapshot } from '../src/events'
import { groupPoints, summarizeGroups } from '../src/grouping'
import {
  diffFromForm,
  formFromProvider,
  maskedHeaderKeys,
  parseHeaders,
} from '../src/settingsForm'
import type {
  Device,
  DevicePoint,
  DeviceProfile,
  ProviderSettings,
  StateResponse,
  TelemetrySample,
} from '../src/types'

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

const emptyState: StateResponse = {
  devices: [],
  halted: false,
  audit_degraded: false,
  audit_error: null,
  poller: null,
}

function provider(overrides: Partial<ProviderSettings> = {}): ProviderSettings {
  return {
    name: 'gw',
    kind: 'openai_compat',
    model: 'm1',
    base_url: 'https://api.example.com/v1',
    api_key_env: 'GW_KEY',
    key_set: true,
    key_source: 'env',
    supports_tools: true,
    supports_tool_choice: true,
    strict_tools: false,
    system_role: 'system',
    max_tokens_field: 'max_tokens',
    max_tokens: 4000,
    temperature: null,
    timeout_s: 60,
    effort: 'medium',
    extra_headers: {},
    origin: 'local',
    removable: true,
    is_default: true,
    ...overrides,
  }
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  localStorage.clear()
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  if (typeof AbortSignal.timeout !== 'function') {
    Object.defineProperty(AbortSignal, 'timeout', {
      value: () => new AbortController().signal,
      configurable: true,
    })
  }
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('api 超时分层（修复：全局 20s 中止长请求）', () => {
  it('读接口默认 20s；timeoutMs: 0 的写请求不带客户端超时信号', async () => {
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout')
    fetchMock.mockResolvedValue(response({}))

    await api('/api/state')
    expect(timeoutSpy).toHaveBeenCalledWith(20000)
    expect((fetchMock.mock.calls[0][1] as RequestInit).signal).toBeDefined()

    timeoutSpy.mockClear()
    await api('/api/chat', { method: 'POST', body: '{}', timeoutMs: 0 })
    const chatInit = fetchMock.mock.calls[1][1] as RequestInit
    expect(chatInit.signal).toBeUndefined()
    expect(timeoutSpy).not.toHaveBeenCalled()
  })

  it('对话与场景请求不挂 20s 超时；探测用 60s 长超时', async () => {
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/chat') {
        return Promise.resolve(
          response({
            session_id: 's1',
            provider: 'p',
            model: 'm',
            reset: false,
            reply: 'done',
            pending: [],
          }),
        )
      }
      if (path === '/api/scenes/calm') {
        return Promise.resolve(response({ ok: true, summary: 'ok', receipts: [] }))
      }
      if (path.startsWith('/api/settings/providers/')) {
        return Promise.resolve(response({ ok: true, latency_ms: 1, model: 'm' }))
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({ enabled: false, sessions: [] }))
    })
    const timeoutSpy = vi.spyOn(AbortSignal, 'timeout')

    const board = useSwitchboard()
    await board.sendChat('你好')
    await board.runScene('calm')

    const chatCall = fetchMock.mock.calls.find(([path]) => path === '/api/chat')!
    expect((chatCall[1] as RequestInit).signal).toBeUndefined()
    const sceneCall = fetchMock.mock.calls.find(([path]) => path === '/api/scenes/calm')!
    expect((sceneCall[1] as RequestInit).signal).toBeUndefined()

    timeoutSpy.mockClear()
    const settings = useSettings()
    await settings.probe('gw', {})
    const probeCall = fetchMock.mock.calls.find(([path]) =>
      String(path).endsWith('/probe'),
    )!
    expect((probeCall[1] as RequestInit).signal).toBeDefined()
    expect(PROBE_TIMEOUT_MS).toBeGreaterThan(45000)
    expect(timeoutSpy).toHaveBeenCalledWith(PROBE_TIMEOUT_MS)
    board.stop()
  })

  it('对话被中止时提示结果未知（服务端可能已执行），不谎称普通失败', async () => {
    const abort = Object.assign(new Error('The operation was aborted'), {
      name: 'AbortError',
    })
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/chat') return Promise.reject(abort)
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({ enabled: false, sessions: [] }))
    })
    const board = useSwitchboard()

    await board.sendChat('把灯打开')

    const last = board.messages.value.at(-1)!
    expect(last.role).toBe('error')
    expect(last.text).toContain('请求已中断')
    expect(last.text).toContain('服务端可能仍在处理或已执行部分操作')
    expect(board.chatBusy.value).toBe(false)
    // 中断后刷新状态/审计以便核对
    expect(fetchMock.mock.calls.some(([path]) => path === '/api/state')).toBe(true)
    board.stop()
  })
})

describe('settingsForm 掩码 extra_headers（修复：不回传 *** 覆盖真实凭据）', () => {
  it('编辑非敏感头时省略保持 *** 的敏感头，提交体不含掩码', () => {
    const base = provider({
      extra_headers: { Authorization: '***', 'X-Title': 'a' },
    })
    expect(maskedHeaderKeys(base.extra_headers)).toEqual(['Authorization'])
    const form = formFromProvider(base)
    expect(JSON.parse(form.extraHeaders)).toEqual({ Authorization: '***', 'X-Title': 'a' })
    form.extraHeaders = JSON.stringify(
      { Authorization: '***', 'X-Title': 'b' },
      null,
      2,
    )

    const draft = diffFromForm(base, form)

    expect(draft.extra_headers).toEqual({ 'X-Title': 'b' })
    expect(JSON.stringify(draft)).not.toContain('***')
  })

  it('非掩码键的字面量 *** 被拒绝，掩码键则跳过', () => {
    expect(() => parseHeaders('{"X-New": "***"}')).toThrow('掩码')
    expect(parseHeaders('{"Authorization": "***", "X-Title": "a"}', ['Authorization'])).toEqual({
      'X-Title': 'a',
    })
  })

  it('删除基线请求头行时显式发送 null，保留 *** 的键仍省略', () => {
    const base = provider({
      extra_headers: { Authorization: '***', 'X-Title': 'a' },
    })
    const form = formFromProvider(base)
    form.extraHeaders = JSON.stringify({ 'X-Title': 'b' })
    expect(diffFromForm(base, form).extra_headers).toEqual({
      'X-Title': 'b',
      Authorization: null,
    })

    form.extraHeaders = ''
    expect(diffFromForm(base, form).extra_headers).toEqual({
      Authorization: null,
      'X-Title': null,
    })
  })

  it('SettingsDialog 保存与探测都不把 *** 发给服务端', async () => {
    const masked = provider({ extra_headers: { Authorization: '***', 'X-Title': 'a' } })
    const calls: Array<{ path: string; method: string; body: unknown }> = []
    fetchMock.mockImplementation((path: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      calls.push({ path, method, body })
      if (method === 'GET' && path === '/api/settings/providers') {
        return Promise.resolve(
          response({ providers: [{ ...masked }], default: 'gw', local_file: '' }),
        )
      }
      if (method === 'PUT' && path.startsWith('/api/settings/providers/')) {
        return Promise.resolve(response({ ok: true }))
      }
      if (path.endsWith('/probe')) {
        return Promise.resolve(response({ ok: true, latency_ms: 5, model: 'm1' }))
      }
      return Promise.resolve(response({}, 404))
    })

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(SettingsDialog)
    app.mount(host)
    try {
      await vi.waitFor(() => expect(host.querySelector('.settings-body')).not.toBeNull())
      const textarea = host.querySelector('.settings-block textarea') as HTMLTextAreaElement
      textarea.value = JSON.stringify(
        { Authorization: '***', 'X-Title': 'b' },
        null,
        2,
      )
      textarea.dispatchEvent(new Event('input'))
      await nextTick()

      const buttons = [...host.querySelectorAll('button')]
      const save = buttons.find((item) => item.textContent?.trim() === '保存')!
      save.click()
      await vi.waitFor(() => expect(calls.some((call) => call.method === 'PUT')).toBe(true))
      const put = calls.find((call) => call.method === 'PUT')!
      expect((put.body as { extra_headers?: Record<string, string> }).extra_headers).toEqual({
        'X-Title': 'b',
      })
      expect(JSON.stringify(put.body)).not.toContain('***')

      // 等到重新加载完成后再探测
      await vi.waitFor(() => expect(host.querySelector('.settings-body')).not.toBeNull())
      const probe = [...host.querySelectorAll('button')].find(
        (item) => item.textContent?.trim() === '测试连接',
      )!
      probe.click()
      await vi.waitFor(() => expect(calls.some((call) => call.path.endsWith('/probe'))).toBe(true))
      const probeCall = calls.find((call) => call.path.endsWith('/probe'))!
      const draft = (probeCall.body as { draft?: { extra_headers?: Record<string, string> } })
        .draft
      expect(draft?.extra_headers).toEqual({ 'X-Title': 'b' })
      expect(JSON.stringify(probeCall.body)).not.toContain('***')
    } finally {
      app.unmount()
      host.remove()
    }
  })
})

describe('SSE 看门狗（修复：半开连接静默流触发 1s 轮询与重连）', () => {
  it('流静默超过心跳窗口后恢复 1s 轮询、重连 `/api/events` 并停止旧流采样', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let stateCalls = 0
    let eventsCalls = 0
    let failState = false
    const device: Device = {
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
        stateCalls += 1
        if (failState) return Promise.reject(new Error('network down'))
        return Promise.resolve(
          response({
            devices: [device],
            halted: false,
            audit_degraded: false,
            audit_error: null,
            poller: null,
          }),
        )
      }
      if (path === '/api/events') {
        eventsCalls += 1
        // 只发 hello，此后永不发送字节也不关闭（半开流）。
        const encoder = new TextEncoder()
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode('event: hello\ndata: {"ok":true}\n\n'))
          },
        })
        return Promise.resolve({ ok: true, status: 200, body } as unknown as Response)
      }
      return Promise.resolve(response({}, 500))
    })

    const board = useSwitchboard()
    const telemetry = useTelemetry(board.devices, { restore: false })
    await board.start()
    await vi.waitFor(() => expect(eventsCalls).toBe(1))
    await vi.waitFor(() => expect(board.devices.value.length).toBe(1))

    failState = true
    // 到 21.5s：看门狗已在 21s 处判死流并切换为 1s 轮询。
    await vi.advanceTimersByTimeAsync(21_500)
    const callsAtStall = stateCalls
    const samplesAtStall = telemetry.samples.value.length
    await vi.advanceTimersByTimeAsync(1_500)

    // 1s 轮询兜底（原先仍是 5s 对账）
    expect(stateCalls - callsAtStall).toBeGreaterThanOrEqual(1)
    // 死流期间不再按旧读数采样
    expect(telemetry.samples.value.length).toBe(samplesAtStall)

    // 退避 3s 后应尝试重新建立 /api/events
    await vi.advanceTimersByTimeAsync(3_000)
    expect(eventsCalls).toBeGreaterThanOrEqual(2)

    telemetry.stop()
    board.stop()
  })
})

describe('热力图/设备汇总质量（修复：陈旧读数不显示为无读数）', () => {
  function boolPoint(name: string, label: string, value: boolean, quality: string): DevicePoint {
    return {
      name,
      label,
      kind: name.endsWith('_enable') ? 'coil' : 'discrete_input',
      writable: name.endsWith('_enable'),
      unit: null,
      value,
      quality,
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
      boolPoint('chiller_1_enable', '1#冷水机组启停', true, 'good'),
      boolPoint('chiller_1_run', '1#冷水机组运行', true, 'stale'),
      boolPoint('chiller_1_fault', '1#冷水机组故障', false, 'good'),
      boolPoint('chiller_2_enable', '2#冷水机组启停', true, 'good'),
      boolPoint('chiller_2_run', '2#冷水机组运行', false, 'good'),
      boolPoint('chiller_2_fault', '2#冷水机组故障', false, 'good'),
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

  it('聚合运行行遇 stale 成员标 heat-bad/异常，并保留真实质量', () => {
    const sample: TelemetrySample = {
      t: 1_000,
      powerKw: null,
      voltageV: null,
      currentA: null,
      energyKwh: 0,
      points: {
        'chiller_plant.chiller_1_run': { value: true, quality: 'stale' },
        'chiller_plant.chiller_1_fault': { value: false, quality: 'good' },
        'chiller_plant.chiller_2_run': { value: false, quality: 'good' },
        'chiller_plant.chiller_2_fault': { value: false, quality: 'good' },
      },
    }
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(AnalyticsSidebar, {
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
    try {
      const rows = [...host.querySelectorAll('.heat-row')]
      const runRow = rows.find(
        (row) => row.querySelector('.heat-name')?.textContent?.trim() === '冷水机组运行',
      )!
      expect(runRow).toBeTruthy()
      const now = runRow.querySelector('.heat-now')!
      expect(now.textContent?.trim()).toBe('异常')
      expect(now.classList.contains('is-bad')).toBe(true)
      const heatCells = [...runRow.querySelectorAll('.heat-cell')]
      const cell = heatCells[heatCells.length - 1]!
      expect(cell.classList.contains('heat-bad')).toBe(true)
      expect(cell.classList.contains('heat-empty')).toBe(false)
      expect(cell.getAttribute('title')).toContain('stale')

      // 同卡片里的设备汇总也应标出陈旧台数
      const summary = host.querySelector('.device-summary')!
      expect(summary.textContent).toContain('1 台陈旧')
      expect(summary.querySelector('.is-bad')).not.toBeNull()
      const groupStat = host.querySelector('.group-summary .group-stat')!
      expect(groupStat.textContent).toContain('1 台陈旧')
      expect(groupStat.classList.contains('is-bad')).toBe(true)
    } finally {
      app.unmount()
      host.remove()
    }
  })

  it('groupPoints/summarizeGroups 统计质量异常的台数', () => {
    const groups = groupPoints(roomDevice, { chiller: '冷水机组' })
    expect(groups[0].stale).toBe(1)
    expect(summarizeGroups(groups)).toEqual({ units: 2, running: 1, faults: 0, stale: 1 })
  })
})

describe('/api/state 合并（修复：轮询覆盖更新的 SSE 状态）', () => {
  it('响应在途期间 SSE 已推来更新读数时，保留更新的值只更新其它字段', () => {
    const staleDevice = (value: boolean, readAt: string): Device => ({
      id: 'board_1',
      name: '继电器板',
      transport: 'mock',
      mock: true,
      connected: true,
      points: [
        {
          name: 'relay_1',
          label: '1号回路',
          kind: 'coil',
          writable: true,
          unit: null,
          value,
          quality: 'good',
          read_at: readAt,
          seconds_ago: 0.1,
        },
      ],
    })

    const merged = mergeStateSnapshot(
      [staleDevice(true, '2026-12-14T00:00:02Z')],
      [staleDevice(false, '2026-12-14T00:00:01Z')],
    )
    expect(merged[0].points[0].value).toBe(true)
    expect(merged[0].points[0].read_at).toBe('2026-12-14T00:00:02Z')

    // 情况下反过来：轮询读数更新则采用轮询值
    const newer = mergeStateSnapshot(
      [staleDevice(true, '2026-12-14T00:00:01Z')],
      [staleDevice(false, '2026-12-14T00:00:02Z')],
    )
    expect(newer[0].points[0].value).toBe(false)
  })

  it('useSwitchboard 在迟到的 /api/state 响应到达后不覆盖较新的 SSE 值', async () => {
    const encoder = new TextEncoder()
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        streamController = controller
        controller.enqueue(encoder.encode('event: hello\ndata: {"ok":true}\n\n'))
      },
    })
    const device = (value: boolean, readAt: string): Device => ({
      id: 'board_1',
      name: '继电器板',
      transport: 'mock',
      mock: true,
      connected: true,
      points: [
        {
          name: 'relay_1',
          label: '1号回路',
          kind: 'coil',
          writable: true,
          unit: null,
          value,
          quality: 'good',
          read_at: readAt,
          seconds_ago: 0.1,
        },
      ],
    })
    const stateWith = (value: boolean, readAt: string, halted: boolean): StateResponse => ({
      devices: [device(value, readAt)],
      halted,
      audit_degraded: false,
      audit_error: null,
      poller: null,
    })
    let resolveDeferred: ((value: Response) => void) | undefined
    let stateCount = 0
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
        return Promise.resolve(response({ enabled: false, sessions: [] }))
      }
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      if (path === '/api/state') {
        stateCount += 1
        if (stateCount === 1) {
          return Promise.resolve(
            response(stateWith(false, '2026-12-14T00:00:00Z', false)),
          )
        }
        return new Promise<Response>((resolve) => {
          resolveDeferred = resolve
        })
      }
      if (path === '/api/events') {
        return Promise.resolve({ ok: true, status: 200, body } as unknown as Response)
      }
      return Promise.resolve(response({}, 500))
    })

    const board = useSwitchboard()
    await board.start()
    await vi.waitFor(() => expect(board.devices.value.length).toBe(1))

    const pending = board.refreshState()
    await vi.waitFor(() => expect(resolveDeferred).toBeDefined())
    streamController!.enqueue(
      encoder.encode(
        'event: state\ndata: {"device_id":"board_1","point":"relay_1","value":true,' +
          '"unit":null,"quality":"good","read_at":"2026-12-14T00:00:02Z","seconds_ago":0.1}\n\n',
      ),
    )
    await vi.waitFor(() => expect(board.devices.value[0].points[0].value).toBe(true))

    resolveDeferred!(response(stateWith(false, '2026-12-14T00:00:01Z', true)))
    await pending

    expect(board.devices.value[0].points[0].value).toBe(true)
    expect(board.halted.value).toBe(true)
    board.stop()
  })
})

describe('LOW 收口（未保存 provider 删除、历史下拉失败复原、启动中止定时器泄漏）', () => {
  it('未保存的新 provider 删除只清本地状态，不发 DELETE，不出错', async () => {
    const calls: Array<{ path: string; method: string }> = []
    fetchMock.mockImplementation((path: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      calls.push({ path, method })
      if (method === 'GET' && path === '/api/settings/providers') {
        return Promise.resolve(
          response({ providers: [{ ...provider() }], default: 'gw', local_file: '' }),
        )
      }
      return Promise.resolve(response({}, 404))
    })
    const toasts: Array<[string, boolean | undefined]> = []
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(SettingsDialog, {
      onToast: (text: string, bad?: boolean) => toasts.push([text, bad]),
    })
    app.mount(host)
    try {
      await vi.waitFor(() => expect(host.querySelector('.settings-body')).not.toBeNull())
      const toolbarInput = host.querySelector('.settings-toolbar input') as HTMLInputElement
      toolbarInput.value = 'fresh'
      toolbarInput.dispatchEvent(new Event('input'))
      await nextTick()
      const addButton = [...host.querySelectorAll('button')].find(
        (item) => item.textContent?.trim() === '添加',
      )!
      addButton.click()
      await nextTick()

      // 未保存占位项不出现在默认模型下拉里
      const defaultSelect = host.querySelector('.settings-toolbar select') as HTMLSelectElement
      const optionValues = [...defaultSelect.options].map((option) => option.value)
      expect(optionValues).not.toContain('fresh')

      vi.spyOn(window, 'confirm').mockReturnValue(true)
      const fresh = [...host.querySelectorAll('.settings-item')].find((item) =>
        item.textContent?.includes('fresh'),
      )!
      const del = [...fresh.querySelectorAll('button')].find(
        (item) => item.textContent?.trim() === '删除',
      )!
      del.click()
      await nextTick()
      await nextTick()

      expect(calls.some((call) => call.method === 'DELETE')).toBe(false)
      expect(
        [...host.querySelectorAll('.settings-item')].some((item) =>
          item.textContent?.includes('fresh'),
        ),
      ).toBe(false)
      expect(host.querySelector('.settings-error')).toBeNull()
      expect(toasts.at(-1)?.[0]).toContain('已移除未保存')
    } finally {
      app.unmount()
      host.remove()
    }
  })

  it('ChatPanel 历史下拉选择失败后回到当前会话，不滞留失败项', async () => {
    const history = [
      {
        session_id: 'A',
        title: '会话 A',
        created_at: '2026-12-14T08:00:00Z',
        updated_at: '2026-12-14T08:05:00Z',
        provider: 'p',
        model: 'm',
        message_count: 1,
      },
      {
        session_id: 'B',
        title: '会话 B',
        created_at: '2026-12-14T09:00:00Z',
        updated_at: '2026-12-14T09:05:00Z',
        provider: 'p',
        model: 'm',
        message_count: 1,
      },
    ]
    const opened: string[] = []
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(ChatPanel, {
      messages: [],
      emptyMessage: '',
      scenes: {},
      providers: [{ name: 'p', kind: 'openai_compat', model: 'm', key_set: true }],
      provider: 'p',
      modelLabel: 'm',
      history,
      sessionId: 'A',
      busy: false,
      onOpenHistory: (id: string) => opened.push(id),
    })
    app.mount(host)
    try {
      const select = host.querySelector('#history') as HTMLSelectElement
      expect(select.value).toBe('A')
      select.value = 'B'
      select.dispatchEvent(new Event('change'))
      await nextTick()
      expect(opened).toEqual(['B'])
      expect(select.value).toBe('A')
    } finally {
      app.unmount()
      host.remove()
    }
  })

  it('start() 等待初始化时 stop() 不会留下审计定时器', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let resolveModels: ((value: Response) => void) | undefined
    const auditPaths: string[] = []
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/models') {
        return new Promise<Response>((resolve) => {
          resolveModels = resolve
        })
      }
      if (path.startsWith('/api/audit')) {
        auditPaths.push(path)
        return Promise.resolve(response({ records: [] }))
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path === '/api/events') {
        return new Promise<Response>(() => {})
      }
      return Promise.resolve(response({ enabled: false, sessions: [], devices: [] }))
    })

    const board = useSwitchboard()
    const starting = board.start()
    await vi.waitFor(() => expect(resolveModels).toBeDefined())
    board.stop()
    resolveModels!(response({ default: '', providers: [] }))
    await starting
    await vi.advanceTimersByTimeAsync(10_000)

    expect(auditPaths).toEqual([])
  })
})
