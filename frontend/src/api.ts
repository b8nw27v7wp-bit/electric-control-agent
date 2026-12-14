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

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers({ 'Content-Type': 'application/json' })
  if (authToken) headers.set('Authorization', `Bearer ${authToken}`)
  new Headers(options.headers).forEach((value, key) => headers.set(key, value))

  const response = await fetch(path, {
    ...options,
    // 没有超时的话，一次永不返回的 /api/state 会让后续定时刷新全部静默跳过。
    signal: options.signal || AbortSignal.timeout(20000),
    headers,
  })
  const data: unknown = await response.json().catch(() => ({}))
  if (!response.ok) {
    throw new Error(responseDetail(data) || `HTTP ${response.status}`)
  }
  return data as T
}
