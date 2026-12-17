import { createApp, nextTick, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setApiToken } from '../src/api'
import ChatPanel from '../src/components/ChatPanel.vue'
import ModalDialog from '../src/components/ModalDialog.vue'
import SettingsDialog from '../src/components/SettingsDialog.vue'

let app: VueApp | null = null
let host: HTMLElement | null = null

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

beforeEach(() => {
  setApiToken('')
  localStorage.clear()
})

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('ChatPanel 场景按钮随 busy 禁用', () => {
  it('busy 时场景按钮禁用，非 busy 可点击', async () => {
    const onRunScene = vi.fn()
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(ChatPanel, {
      messages: [],
      emptyMessage: '',
      scenes: { calm: { label: '夜间', description: '', steps: [] } },
      providers: [],
      provider: null,
      modelLabel: '',
      history: [],
      sessionId: null,
      busy: true,
      onRunScene,
    })
    app.mount(host)
    const button = host.querySelector('#scenes button') as HTMLButtonElement
    expect(button.disabled).toBe(true)
    button.click()
    expect(onRunScene).not.toHaveBeenCalled()
    app.unmount()
    app = createApp(ChatPanel, {
      messages: [],
      emptyMessage: '',
      scenes: { calm: { label: '夜间', description: '', steps: [] } },
      providers: [],
      provider: null,
      modelLabel: '',
      history: [],
      sessionId: null,
      busy: false,
      onRunScene,
    })
    app.mount(host)
    const enabled = host.querySelector('#scenes button') as HTMLButtonElement
    expect(enabled.disabled).toBe(false)
    enabled.click()
    expect(onRunScene).toHaveBeenCalledWith('calm')
  })
})

describe('ModalDialog 可访问性', () => {
  it('打开时聚焦确认按钮，Esc 触发取消，Tab 在按钮间循环', async () => {
    const onOk = vi.fn()
    const onCancel = vi.fn()
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(ModalDialog, {
      title: '确认操作',
      okText: '确认执行',
      onOk,
      onCancel,
    })
    app.mount(host)
    await nextTick()
    const modal = host.querySelector('#modal') as HTMLElement
    const ok = host.querySelector('#modal-ok') as HTMLButtonElement
    const cancel = host.querySelector('#modal-cancel') as HTMLButtonElement
    const titleId = modal.getAttribute('aria-labelledby')
    expect(titleId).toBeTruthy()
    expect(modal.querySelector(`#${titleId}`)?.textContent).toBe('确认操作')
    expect(document.activeElement).toBe(ok)

    // Tab 从最后一个按钮回绕到第一个（取消），Shift+Tab 反向回绕
    ok.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }))
    expect(document.activeElement).toBe(cancel)
    cancel.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true }),
    )
    expect(document.activeElement).toBe(ok)

    modal.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    expect(onCancel).toHaveBeenCalledTimes(1)
    expect(onOk).not.toHaveBeenCalled()
  })
})

describe('SettingsDialog 访问 token 入口', () => {
  it('填写 token 点击应用后发出 updateToken 并用新 token 重拉设置', async () => {
    const fetchMock = vi.fn().mockImplementation(() => {
      return Promise.resolve(
        response({ providers: [], default: 'p1', local_file: '' }),
      )
    })
    vi.stubGlobal('fetch', fetchMock)
    const updates: string[] = []
    host = document.createElement('div')
    document.body.appendChild(host)
    app = createApp(SettingsDialog, {
      authToken: 'old-token',
      onUpdateToken: (value: string) => {
        updates.push(value)
        setApiToken(value)
      },
      onToast: () => undefined,
    })
    app.mount(host)
    await nextTick()
    const input = host.querySelector('.settings-auth input') as HTMLInputElement
    expect(input.type).toBe('password')
    expect(input.value).toBe('old-token')
    input.value = 'new-token'
    input.dispatchEvent(new Event('input'))
    await nextTick()
    const apply = [...host.querySelectorAll('.settings-auth button')].find(
      (button) => button.textContent?.trim() === '应用 token',
    ) as HTMLButtonElement
    apply.click()
    await vi.waitFor(() => expect(updates).toContain('new-token'))
    await vi.waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(2))
    const lastInit = fetchMock.mock.calls[fetchMock.mock.calls.length - 1][1] as RequestInit
    expect((lastInit.headers as Headers).get('Authorization')).toBe('Bearer new-token')
  })
})
