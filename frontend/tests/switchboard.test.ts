import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useSwitchboard } from '../src/composables/useSwitchboard'
import type { PendingConfirmation, StateResponse } from '../src/types'

const emptyState: StateResponse = {
  devices: [],
  halted: false,
  audit_degraded: false,
  audit_error: null,
  poller: null,
}

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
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
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('useSwitchboard', () => {
  it('切换模型清空会话，并保留下一条消息新开会话的提示', () => {
    const board = useSwitchboard()
    board.providers.value = [
      { name: 'deepseek', kind: 'openai_compat', model: 'deepseek-chat', key_set: true },
      { name: 'other', kind: 'openai_compat', model: 'model-x', key_set: false },
    ]
    board.sessionId.value = 'old-session'

    board.selectProvider('other')

    expect(board.provider.value).toBe('other')
    expect(board.modelLabel.value).toBe('model-x（未设置 key）')
    expect(board.sessionId.value).toBeNull()
    expect(board.messages.value.at(-1)?.text).toContain('下一条消息会新开会话')
    board.stop()
  })

  it('发送对话后保存 session，并按真实回复生成消息', async () => {
    const board = useSwitchboard()
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/chat') {
        return Promise.resolve(
          response({
            session_id: 'session-1',
            provider: 'deepseek',
            model: 'deepseek-chat',
            reset: false,
            reply: '灯已打开，回读确认。',
            pending: [],
          }),
        )
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({}, 500))
    })

    await board.sendChat('  你好  ')

    expect(board.sessionId.value).toBe('session-1')
    expect(board.messages.value.map((item) => [item.role, item.text])).toEqual([
      ['user', '你好'],
      ['assistant', '灯已打开，回读确认。'],
    ])
    const init = fetchMock.mock.calls[0][1] as RequestInit
    expect(JSON.parse(String(init.body))).toEqual({
      message: '你好',
      session_id: null,
      provider: null,
    })
    board.stop()
  })

  it('确认 token 顺序提交，逐条展示回执并关闭弹窗', async () => {
    const board = useSwitchboard()
    const items: PendingConfirmation[] = [
      { token: 'token-1', device: 'relay', point: 'r1', requested: true },
      { token: 'token-2', device: 'relay', point: 'r2', requested: false },
    ]
    const confirmed: string[] = []
    fetchMock.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/confirm') {
        const token = JSON.parse(String(init?.body)).token as string
        confirmed.push(token)
        const item = items.find((entry) => entry.token === token)!
        return Promise.resolve(
          response({
            receipt: {
              status: 'applied',
              device: item.device,
              point: item.point,
              requested: item.requested,
              final: item.requested,
              verified: true,
            },
          }),
        )
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({}, 500))
    })
    board.pending.value = items
    board.confirmVisible.value = true

    await board.confirmPending()

    expect(confirmed).toEqual(['token-1', 'token-2'])
    expect(board.confirmVisible.value).toBe(false)
    expect(board.messages.value.map((item) => item.text)).toEqual([
      'relay.r1：applied',
      'relay.r2：applied',
    ])
    board.stop()
  })

  it('状态请求未完成时跳过重复轮询，完成后可再次刷新', async () => {
    const board = useSwitchboard()
    let resolveState: (() => void) | undefined
    fetchMock.mockImplementation((path: string) => {
      if (path !== '/api/state') return Promise.resolve(response({}))
      return new Promise((resolve) => {
        resolveState = () => resolve(response(emptyState))
      })
    })

    const first = board.refreshState()
    await board.refreshState()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    resolveState!()
    await first
    expect(board.connectionText.value).toBe('已连接')
    board.stop()
  })

  it('急停直接请求 estop，按回执报告部分失败且不打开确认框', async () => {
    const board = useSwitchboard()
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/estop') {
        return Promise.resolve(
          response({
            count: 2,
            halted: true,
            receipts: [
              { status: 'applied', device: 'relay', point: 'r1' },
              { status: 'failed', device: 'relay', point: 'r2' },
            ],
          }),
        )
      }
      if (path === '/api/state') return Promise.resolve(response({ ...emptyState, halted: true }))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({}, 500))
    })

    await board.emergencyStop()

    expect(fetchMock.mock.calls[0][0]).toBe('/api/estop')
    expect(board.confirmVisible.value).toBe(false)
    expect(board.halted.value).toBe(true)
    expect(board.toast.value.bad).toBe(true)
    expect(board.messages.value.at(-1)?.text).toContain('急停仅确认 1/2 个回路断开')
    expect(board.messages.value.at(-1)?.text).toContain('relay.r2（failed）')
    board.stop()
  })

  it('急停请求失败明确提示物理急停或 CLI，不能显示已急停', async () => {
    const board = useSwitchboard()
    fetchMock.mockResolvedValue(response({ detail: '连接中断' }, 503))

    await board.emergencyStop()

    expect(board.toast.value.text).toBe('急停请求失败：连接中断')
    expect(board.messages.value.at(-1)?.text).toContain('请使用物理急停或 switchboard stop')
    expect(board.messages.value.at(-1)?.text).not.toContain('急停已执行')
    board.stop()
  })

  it('启动时接上最近一段历史对话，下一条消息沿用原 session', async () => {
    const board = useSwitchboard()
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/models') {
        return Promise.resolve(
          response({
            default: 'deepseek',
            providers: [
              {
                name: 'deepseek',
                kind: 'openai_compat',
                model: 'deepseek-chat',
                key_set: true,
              },
            ],
          }),
        )
      }
      if (path === '/api/scenes') return Promise.resolve(response({}))
      if (path === '/api/history/sessions?limit=100') {
        return Promise.resolve(
          response({
            enabled: true,
            sessions: [
              {
                session_id: 'session-old',
                title: '上次的灯',
                created_at: '2026-12-14T08:00:00Z',
                updated_at: '2026-12-14T08:05:00Z',
                provider: 'deepseek',
                model: 'deepseek-chat',
                message_count: 2,
              },
            ],
          }),
        )
      }
      if (path === '/api/history/sessions/session-old') {
        return Promise.resolve(
          response({
            session_id: 'session-old',
            title: '上次的灯',
            created_at: '2026-12-14T08:00:00Z',
            updated_at: '2026-12-14T08:05:00Z',
            provider: 'deepseek',
            model: 'deepseek-chat',
            messages: [
              { role: 'user', text: '把灯打开', ts: '2026-12-14T08:00:00Z' },
              { role: 'assistant', text: '已打开', ts: '2026-12-14T08:01:00Z' },
            ],
          }),
        )
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      return Promise.resolve(response({}, 500))
    })

    await board.start()

    expect(board.sessionId.value).toBe('session-old')
    expect(board.messages.value.map((item) => [item.role, item.text])).toEqual([
      ['user', '把灯打开'],
      ['assistant', '已打开'],
    ])
    board.stop()
  })

  it('重命名与删除历史会话调用对应接口，删除当前会话后清空面板', async () => {
    const board = useSwitchboard()
    const calls: string[] = []
    fetchMock.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/history/sessions?limit=100') {
        return Promise.resolve(response({ enabled: true, sessions: [] }))
      }
      if (path === '/api/history/sessions/session-1') {
        calls.push(`${init?.method} ${String(init?.body ?? '')}`)
        return Promise.resolve(response({ ok: true }))
      }
      return Promise.resolve(response({}, 500))
    })
    board.sessionId.value = 'session-1'
    board.messages.value = [{ id: 1, role: 'user', text: '旧消息' }]

    await board.renameHistorySession('session-1', '新标题')
    await board.deleteHistorySession('session-1')

    expect(calls[0]).toBe('PATCH {"title":"新标题"}')
    expect(calls[1]).toBe('DELETE ')
    expect(board.sessionId.value).toBeNull()
    expect(board.messages.value).toEqual([])
    expect(board.toast.value.text).toBe('已删除会话记录')
    board.stop()
  })

  it('/sql 在输入框直接执行查询并以 SQL 消息展示结果', async () => {
    const board = useSwitchboard()
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/history/sql') {
        return Promise.resolve(
          response({
            ok: true,
            statements: [
              {
                sql: 'SELECT 1 AS n',
                kind: 'rows',
                columns: ['n'],
                rows: [[1]],
                row_count: 1,
                truncated: false,
              },
            ],
            elapsed_ms: 1,
          }),
        )
      }
      if (path === '/api/history/sessions?limit=100') {
        return Promise.resolve(response({ enabled: true, sessions: [] }))
      }
      return Promise.resolve(response({}, 500))
    })

    await board.sendChat('/sql SELECT 1 AS n')

    expect(board.messages.value.map((item) => [item.role, item.text])).toEqual([
      ['user', '/sql SELECT 1 AS n'],
      ['sql', 'SELECT 1 AS n'],
    ])
    expect(board.messages.value[1].sql?.blocks[0]).toMatchObject({
      kind: 'rows',
      columns: ['n'],
      rows: [[1]],
      row_count: 1,
    })
    const call = fetchMock.mock.calls.find((entry) => entry[0] === '/api/history/sql')!
    expect(JSON.parse(String((call[1] as RequestInit).body))).toEqual({
      sql: 'SELECT 1 AS n',
      confirm_write: false,
    })
    board.stop()
  })

  it('/sql 写语句经确认后才执行，取消则保持原状', async () => {
    const board = useSwitchboard()
    const submitted: boolean[] = []
    fetchMock.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/history/sql') {
        const body = JSON.parse(String(init?.body)) as {
          sql: string
          confirm_write: boolean
        }
        submitted.push(body.confirm_write)
        if (!body.confirm_write) {
          return Promise.resolve(
            response({
              ok: false,
              requires_confirmation: true,
              kind: 'write',
              message: '需要确认',
            }),
          )
        }
        return Promise.resolve(
          response({
            ok: true,
            statements: [
              {
                sql: body.sql,
                kind: 'changes',
                columns: [],
                rows: [],
                row_count: 1,
                truncated: false,
              },
            ],
          }),
        )
      }
      if (path === '/api/history/sessions?limit=100') {
        return Promise.resolve(response({ enabled: true, sessions: [] }))
      }
      return Promise.resolve(response({}, 500))
    })
    const confirm = vi
      .spyOn(window, 'confirm')
      .mockReturnValueOnce(false)
      .mockReturnValueOnce(true)

    await board.sendChat('/sql DELETE FROM chat_sessions')
    expect(submitted).toEqual([false])
    expect(board.messages.value.at(-1)?.text).toBe('已取消 SQL 执行。')

    await board.sendChat('/sql DELETE FROM chat_sessions')
    expect(submitted).toEqual([false, false, true])
    expect(board.messages.value.at(-1)?.text).toBe('DELETE FROM chat_sessions')
    expect(board.messages.value.at(-1)?.sql?.blocks[0]).toMatchObject({
      kind: 'changes',
      row_count: 1,
    })

    confirm.mockRestore()
    board.stop()
  })

  it('对话请求在途时拒绝切换历史，避免展示与会话错位', async () => {
    const board = useSwitchboard()
    let finish: ((value: Response) => void) | undefined
    fetchMock.mockImplementation((path: string) => {
      if (path === '/api/chat') {
        return new Promise<Response>((resolve) => {
          finish = resolve
        })
      }
      if (path === '/api/state') return Promise.resolve(response(emptyState))
      if (path.startsWith('/api/audit')) return Promise.resolve(response({ records: [] }))
      if (path.startsWith('/api/history/sessions')) {
        return Promise.resolve(response({ enabled: true, sessions: [] }))
      }
      return Promise.resolve(response({}, 500))
    })

    const pending = board.sendChat('你好')
    await board.openHistorySession('session-old')

    expect(board.toast.value.text).toContain('正在等待模型回复')
    expect(
      fetchMock.mock.calls.some((call) => String(call[0]).includes('session-old')),
    ).toBe(false)

    finish!(
      response({
        session_id: 'session-1',
        provider: 'p',
        model: 'm',
        reset: false,
        reply: '收到',
        pending: [],
      }),
    )
    await pending
    board.stop()
  })

  it('Token 输入同步到 localStorage，清空时移除', () => {
    const board = useSwitchboard()

    board.updateToken('  abc  ')
    expect(board.token.value).toBe('abc')
    expect(localStorage.getItem('switchboard.token')).toBe('abc')
    board.updateToken('')
    expect(localStorage.getItem('switchboard.token')).toBeNull()
    board.stop()
  })
})
