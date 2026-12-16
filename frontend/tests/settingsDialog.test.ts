import { createApp, nextTick, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsDialog from '../src/components/SettingsDialog.vue'

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

const providerSettings = {
  name: 'p1',
  kind: 'openai_compat',
  model: 'm1',
  base_url: 'https://api.example.com/v1',
  api_key_env: 'P1_KEY',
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
}

let app: VueApp | null = null
let host: HTMLElement | null = null
let fetchMock: ReturnType<typeof vi.fn>
let calls: Array<{ path: string; method: string; body: unknown }>
let toasts: Array<[string, boolean | undefined]>

beforeEach(() => {
  calls = []
  toasts = []
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  fetchMock.mockImplementation((path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ path, method, body })
    if (method === 'GET' && path === '/api/settings/providers') {
      return Promise.resolve(
        response({ providers: [{ ...providerSettings }], default: 'p1', local_file: '' }),
      )
    }
    if (method === 'PUT' && path.startsWith('/api/settings/providers/')) {
      return Promise.resolve(response({ ok: true }))
    }
    if (method === 'DELETE' && path.startsWith('/api/settings/providers/')) {
      return Promise.resolve(response({ ok: true }))
    }
    if (path.endsWith('/probe')) {
      return Promise.resolve(response({ ok: true, latency_ms: 5, model: 'm1' }))
    }
    return Promise.resolve(response({}, 404))
  })
})

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

async function mountDialog(): Promise<HTMLElement> {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SettingsDialog, {
    onToast: (text: string, bad?: boolean) => toasts.push([text, bad]),
  })
  app.mount(host)
  await vi.waitFor(() => expect(host!.querySelector('.settings-body')).not.toBeNull())
  return host
}

function inputByLabel(root: HTMLElement, labelText: string): HTMLInputElement {
  const label = [...root.querySelectorAll('.settings-body label')].find((item) =>
    item.querySelector('span')?.textContent?.includes(labelText),
  )
  const input = label?.querySelector('input') as HTMLInputElement | null
  if (!input) throw new Error(`未找到输入框: ${labelText}`)
  return input
}

function buttonByText(root: HTMLElement, text: string): HTMLButtonElement {
  const button = [...root.querySelectorAll('button')].find(
    (item) => item.textContent?.trim() === text,
  ) as HTMLButtonElement | undefined
  if (!button) throw new Error(`未找到按钮: ${text}`)
  return button
}

describe('SettingsDialog 校验与确认（回归）', () => {
  it('openai_compat 空 Base URL 被拦下，anthropic 留空可保存', async () => {
    const root = await mountDialog()
    const baseUrl = inputByLabel(root, 'Base URL')
    baseUrl.value = ''
    baseUrl.dispatchEvent(new Event('input'))
    buttonByText(root, '保存').click()
    await nextTick()
    expect(calls.some((call) => call.method === 'PUT')).toBe(false)
    expect(root.querySelector('.settings-error')?.textContent).toContain('Base URL')

    const kindLabel = [...root.querySelectorAll('.settings-body label')].find((item) =>
      item.querySelector('span')?.textContent?.trim() === 'kind',
    )!
    const kindSelect = kindLabel.querySelector('select') as HTMLSelectElement
    kindSelect.value = 'anthropic'
    kindSelect.dispatchEvent(new Event('change'))
    await nextTick()
    buttonByText(root, '保存').click()
    await vi.waitFor(() => expect(calls.some((call) => call.method === 'PUT')).toBe(true))
    const put = calls.find((call) => call.method === 'PUT')!
    expect((put.body as { kind?: string }).kind).toBe('anthropic')
  })

  it('新建未保存的 provider 不能测试连接（按钮禁用，避免 404）', async () => {
    const root = await mountDialog()
    const toolbarInput = root.querySelector('.settings-toolbar input') as HTMLInputElement
    toolbarInput.value = 'fresh'
    toolbarInput.dispatchEvent(new Event('input'))
    await nextTick()
    buttonByText(root, '添加').click()
    await nextTick()
    const items = [...root.querySelectorAll('.settings-item')]
    const fresh = items.find((item) => item.textContent?.includes('fresh'))!
    expect(fresh).toBeTruthy()
    const probe = buttonByText(root as HTMLElement, '测试连接')
    // 找到 fresh 卡片内的测试按钮（新卡片展开并被放在最后）
    const freshProbe = [...fresh.querySelectorAll('button')].find(
      (button) => button.textContent?.trim() === '测试连接',
    ) as HTMLButtonElement
    expect(freshProbe.disabled).toBe(true)
    expect(freshProbe.title).toContain('先保存')
    expect(probe).toBeTruthy()
    expect(calls.some((call) => call.path.endsWith('/probe'))).toBe(false)
  })

  it('删除 provider 需二次确认，取消时不发 DELETE', async () => {
    const root = await mountDialog()
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    buttonByText(root, '删除').click()
    await nextTick()
    expect(confirmSpy).toHaveBeenCalled()
    expect(calls.some((call) => call.method === 'DELETE')).toBe(false)

    confirmSpy.mockReturnValue(true)
    buttonByText(root, '删除').click()
    await vi.waitFor(() => expect(calls.some((call) => call.method === 'DELETE')).toBe(true))
  })
})
