let authToken = ''

export function setApiToken(token: string): void {
  authToken = token
}

function responseDetail(data: unknown): string {
  if (typeof data === 'object' && data !== null && 'detail' in data) {
    const detail = (data as { detail: unknown }).detail
    if (typeof detail === 'string') return detail
  }
  return JSON.stringify(data) || ''
}

/** 读接口（尤其 `/api/state` 轮询）的默认超时（毫秒）。 */
export const DEFAULT_TIMEOUT_MS = 20000
/**
 * 连通性探测超时（毫秒）。服务端单次探测上限 45s，客户端留出余量，
 * 避免服务端还在等模型回复时浏览器先中止并把成功探测报成失败。
 */
export const PROBE_TIMEOUT_MS = 60000

export interface ApiOptions extends RequestInit {
  /**
   * 请求超时（毫秒）。缺省用 `DEFAULT_TIMEOUT_MS`（保护轮询）；
   * `0` 表示不设客户端超时（长对话、场景执行等可能包含多次写操作与回读）。
   * 调用方显式传入 `signal` 时以调用方为准。
   */
  timeoutMs?: number
}

/** 请求是否因超时/主动中止而失败（结果未知，不能当作「没执行」）。 */
export function isAbortError(error: unknown): boolean {
  const name = (error as { name?: string } | null | undefined)?.name
  return name === 'AbortError' || name === 'TimeoutError'
}

export async function api<T>(path: string, options: ApiOptions = {}): Promise<T> {
  const { timeoutMs = DEFAULT_TIMEOUT_MS, ...init } = options
  const headers = new Headers({ 'Content-Type': 'application/json' })
  if (authToken) headers.set('Authorization', `Bearer ${authToken}`)
  new Headers(init.headers).forEach((value, key) => headers.set(key, value))

  // 没有超时的话，一次永不返回的 /api/state 会让后续定时刷新全部静默跳过；
  // 但写操作（chat/scene/confirm）可能已执行，不能沿用 20s 轮询超时。
  const signal = init.signal ?? (timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : undefined)
  const response = await fetch(path, {
    ...init,
    ...(signal ? { signal } : {}),
    headers,
  })
  const data: unknown = await response.json().catch(() => ({}))
  if (!response.ok) {
    throw new Error(responseDetail(data) || `HTTP ${response.status}`)
  }
  return data as T
}

/**
 * 打开一条 SSE 流。`EventSource` 无法携带 Authorization 头，所以这里用
 * `fetch` + `response.body.getReader()` 读原始帧。
 *
 * 契约：不做 JSON 内容协商、不设超时（长连接），错误状态由调用方检查
 * `response.ok`；调用方负责在 `signal` 上中止以释放连接。
 */
export function fetchEventStream(path: string, signal: AbortSignal): Promise<Response> {
  const headers = new Headers({ Accept: 'text/event-stream' })
  if (authToken) headers.set('Authorization', `Bearer ${authToken}`)
  return fetch(path, { headers, signal })
}
