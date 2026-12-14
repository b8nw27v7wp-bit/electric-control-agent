import { afterEach, describe, expect, it, vi } from 'vitest'
import { api, setApiToken } from '../src/api'

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

afterEach(() => {
  setApiToken('')
  vi.unstubAllGlobals()
})

describe('api', () => {
  it('携带 Bearer token 并合并调用方请求头', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true }))
    vi.stubGlobal('fetch', fetchMock)
    setApiToken('secret')

    await expect(
      api<{ ok: boolean }>('/api/example', {
        method: 'POST',
        headers: { 'X-Test': 'yes' },
        signal: new AbortController().signal,
      }),
    ).resolves.toEqual({ ok: true })

    const init = fetchMock.mock.calls[0][1] as RequestInit
    const headers = init.headers as Headers
    expect(headers.get('Authorization')).toBe('Bearer secret')
    expect(headers.get('Content-Type')).toBe('application/json')
    expect(headers.get('X-Test')).toBe('yes')
  })

  it('非 2xx 响应提取 detail，不把错误当成功数据', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({ detail: '未授权' }, 401)))

    await expect(
      api('/api/private', { signal: new AbortController().signal }),
    ).rejects.toThrow('未授权')
  })

  it('默认请求带 20 秒超时信号', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({}))
    const timeout = vi.spyOn(AbortSignal, 'timeout')
    vi.stubGlobal('fetch', fetchMock)

    await api('/api/state')

    expect(timeout).toHaveBeenCalledWith(20000)
    expect((fetchMock.mock.calls[0][1] as RequestInit).signal).toBeDefined()
  })
})
