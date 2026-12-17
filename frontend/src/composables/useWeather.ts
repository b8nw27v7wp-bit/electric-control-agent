import { ref } from 'vue'
import { api } from '../api'
import type { WeatherResponse, WeatherSnapshotView } from '../types'

/** 服务端未给 refresh_s 时的默认轮询周期（秒），与服务端天气缓存 10 分钟一致。 */
export const DEFAULT_WEATHER_REFRESH_S = 600
/** 前端轮询周期下限/上限（秒），避免异常配置打爆服务端。 */
export const MIN_WEATHER_REFRESH_S = 30
export const MAX_WEATHER_REFRESH_S = 3600

export function clampWeatherRefreshS(value: unknown): number {
  const seconds =
    typeof value === 'number' && Number.isFinite(value)
      ? value
      : DEFAULT_WEATHER_REFRESH_S
  return Math.min(MAX_WEATHER_REFRESH_S, Math.max(MIN_WEATHER_REFRESH_S, seconds))
}

/**
 * 对话框右上角天气状态：轮询 `/api/weather`，只读，不写设备。
 *
 * `start()` 立即取一次并按服务端 `display.refresh_s` 继续刷新；`stop()` 取消
 * 定时器并使在途响应失效（`stop()` 之后返回的响应不再写入状态）。
 */
export function useWeather() {
  const weather = ref<WeatherSnapshotView | null>(null)
  const available = ref(false)
  const enabled = ref(false)
  const visible = ref(true)
  const error = ref<string | null>(null)
  const loading = ref(false)

  let timer: number | undefined
  let running = false
  let requestSeq = 0

  function clearTimer(): void {
    if (timer !== undefined) {
      window.clearTimeout(timer)
      timer = undefined
    }
  }

  function scheduleNext(refreshS: unknown): void {
    clearTimer()
    if (!running || !visible.value) return
    const delay = clampWeatherRefreshS(refreshS) * 1000
    timer = window.setTimeout(() => {
      timer = undefined
      void refresh()
    }, delay)
  }

  async function refresh(): Promise<void> {
    if (!running) return
    const seq = ++requestSeq
    loading.value = true
    try {
      const data = await api<WeatherResponse>('/api/weather')
      if (!running || seq !== requestSeq) return
      enabled.value = Boolean(data.enabled)
      const display = data.display ?? { show: true, refresh_s: DEFAULT_WEATHER_REFRESH_S }
      visible.value = display.show !== false
      if (data.available && data.weather) {
        weather.value = data.weather
        available.value = true
        error.value = null
        scheduleNext(display.refresh_s)
        return
      }
      // 服务端明确报告不可用（无配置/上游失败且无可用缓存）：不展示过期数值。
      available.value = false
      weather.value = null
      error.value = data.error || (data.enabled ? '天气暂不可用' : '未配置天气')
      scheduleNext(display.refresh_s)
    } catch (err) {
      if (!running || seq !== requestSeq) return
      available.value = false
      error.value = `天气读取失败：${(err as Error).message}`
      scheduleNext(DEFAULT_WEATHER_REFRESH_S)
    } finally {
      if (running && seq === requestSeq) loading.value = false
    }
  }

  async function start(): Promise<void> {
    if (running) return
    running = true
    await refresh()
  }

  function stop(): void {
    running = false
    requestSeq += 1
    clearTimer()
    loading.value = false
  }

  return {
    weather,
    available,
    enabled,
    visible,
    error,
    loading,
    refresh,
    start,
    stop,
  }
}
