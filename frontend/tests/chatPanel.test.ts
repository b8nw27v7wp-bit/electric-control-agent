import { createApp, type App as VueApp } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ChatPanel from '../src/components/ChatPanel.vue'

let app: VueApp | null = null
let host: HTMLElement | null = null

function mount(busy: boolean, onSend: (text: string) => void, onSelectProvider = vi.fn()): HTMLElement {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ChatPanel, {
    messages: [],
    emptyMessage: '',
    scenes: {},
    providers: [
      { name: 'deepseek', kind: 'openai_compat', model: 'deepseek-chat', key_set: true },
      { name: 'other', kind: 'openai_compat', model: 'model-x', key_set: true },
    ],
    provider: 'deepseek',
    modelLabel: 'deepseek-chat',
    history: [],
    sessionId: null,
    busy,
    onSend,
    onSelectProvider,
  })
  app.mount(host)
  return host
}

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
})

describe('ChatPanel 请求在途禁止操作（回归）', () => {
  it('busy 时禁用输入、发送、模型切换与新会话，且不触发发送', () => {
    const onSend = vi.fn()
    const root = mount(true, onSend)
    const input = root.querySelector('#chat-input') as HTMLInputElement
    const submit = root.querySelector('#chat-form button[type="submit"]') as HTMLButtonElement
    const provider = root.querySelector('#provider') as HTMLSelectElement
    const newSession = root.querySelector('#new-session') as HTMLButtonElement

    expect(input.disabled).toBe(true)
    expect(submit.disabled).toBe(true)
    expect(provider.disabled).toBe(true)
    expect(newSession.disabled).toBe(true)

    root.querySelector('#chat-form')!.dispatchEvent(new Event('submit', { cancelable: true }))
    expect(onSend).not.toHaveBeenCalled()
  })

  it('非 busy 时可正常发送', () => {
    const onSend = vi.fn()
    const root = mount(false, onSend)
    const input = root.querySelector('#chat-input') as HTMLInputElement
    input.value = '你好'
    input.dispatchEvent(new Event('input'))
    root.querySelector('#chat-form')!.dispatchEvent(new Event('submit', { cancelable: true }))
    expect(onSend).toHaveBeenCalledWith('你好')
  })
})
