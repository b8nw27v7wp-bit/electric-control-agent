import { createApp, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ChatPanel from '../src/components/ChatPanel.vue'
import {
  clampWeatherRefreshS,
  useWeather,
} from '../src/composables/useWeather'
import type { WeatherResponse, WeatherSnapshotView } from '../src/types'
import {
  formatTemperature,
  weatherHeadline,
  weatherIcon,
  weatherTooltip,
} from '../src/weather'

const SNAPSHOT: WeatherSnapshotView = {
  location: '宁波市海曙区',
  temperature_c: 28,
  feels_like_c: 30.5,
  humidity_percent: 65,
  today_max_c: 31,
  today_min_c: 24,
  condition: '多云',
  weather_code: 1,
  forecast_date: '2026-12-17',
  fetched_at: '2026-12-17T00:10:00+00:00',
  source: 'mock',
  cached: false,
}

function weatherPayload(
  overrides: Partial<WeatherResponse> = {},
): WeatherResponse {
  return {
    enabled: true,
    available: true,
    weather: SNAPSHOT,
    error: null,
    display: { show: true, refresh_s: 600 },
    ...overrides,
  }
}

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

let app: VueApp | null = null
let host: HTMLElement | null = null

function mountChat(props: Record<string, unknown> = {}) {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(ChatPanel, {
    messages: [],
    emptyMessage: '',
    scenes: {},
    providers: [],
    provider: null,
    modelLabel: '',
    history: [],
    sessionId: null,
    busy: false,
    ...props,
  })
  app.mount(host)
  return host
}

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

beforeEach(() => {
  localStorage.clear()
})

describe('天气展示辅助函数', () => {
  it('格式化温度、图标、主文案与悬停详情', () => {
    expect(formatTemperature(28)).toBe('28')
    expect(formatTemperature(28.46)).toBe('28.5')
    expect(formatTemperature(Number.NaN)).toBe('--')

    expect(weatherIcon({ condition: '晴', weather_code: 0 })).toBe('☀️')
    expect(weatherIcon({ condition: '多云', weather_code: 1 })).toBe('⛅')
    expect(weatherIcon({ condition: '雨', weather_code: 61 })).toBe('🌧️')
    expect(weatherIcon({ condition: '雷雨', weather_code: 95 })).toBe('⛈️')
    expect(weatherIcon({ condition: '未知天气', weather_code: null })).toBe('🌡️')
    expect(weatherIcon({ condition: '雪', weather_code: 999 })).toBe('❄️')
    expect(weatherIcon(null)).toBe('🌡️')

    expect(weatherHeadline(SNAPSHOT)).toBe('多云 28℃')
    const tooltip = weatherTooltip(SNAPSHOT)
    expect(tooltip).toContain('宁波市海曙区')
    expect(tooltip).toContain('当前 28℃')
    expect(tooltip).toContain('体感 30.5℃')
    expect(tooltip).toContain('今天 24~31℃')
    expect(tooltip).toContain('湿度 65%')
    expect(tooltip).toContain('来源 mock')
    expect(tooltip).toContain('点击刷新')
    expect(weatherTooltip({ ...SNAPSHOT, cached: true })).toContain('（缓存）')
  })

  it('刷新周期夹取到 30..3600 秒', () => {
    expect(clampWeatherRefreshS(undefined)).toBe(600)
    expect(clampWeatherRefreshS(10)).toBe(30)
    expect(clampWeatherRefreshS(99999)).toBe(3600)
    expect(clampWeatherRefreshS(120)).toBe(120)
  })
})

describe('useWeather', () => {
  it('启动即读取天气并按服务端 refresh_s 刷新，stop 后不再请求', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(response(weatherPayload())),
    )
    vi.stubGlobal('fetch', fetchMock)

    const board = useWeather()
    await board.start()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toBe('/api/weather')
    expect(board.weather.value?.temperature_c).toBe(28)
    expect(board.weather.value?.condition).toBe('多云')
    expect(board.available.value).toBe(true)
    expect(board.error.value).toBeNull()

    await vi.advanceTimersByTimeAsync(600_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)

    board.stop()
    await vi.advanceTimersByTimeAsync(1_200_000)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    // stop 幂等
    board.stop()
  })

  it('服务端 display.show=false 时不渲染且不再轮询', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        response(
          weatherPayload({ display: { show: false, refresh_s: 60 } }),
        ),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    const board = useWeather()
    await board.start()
    expect(board.visible.value).toBe(false)
    await vi.advanceTimersByTimeAsync(300_000)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    board.stop()
  })

  it('不可用/失败响应不展示过期数值并给出错误文案', async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve(
        response(
          weatherPayload({
            available: false,
            weather: null,
            error: '天气不可用：上游超时',
          }),
        ),
      ),
    )
    vi.stubGlobal('fetch', fetchMock)
    const board = useWeather()
    await board.start()
    expect(board.weather.value).toBeNull()
    expect(board.available.value).toBe(false)
    expect(board.error.value).toContain('上游超时')
    board.stop()

    vi.stubGlobal(
      'fetch',
      vi.fn().mockRejectedValue(new Error('网络断开')),
    )
    const failed = useWeather()
    await failed.start()
    expect(failed.weather.value).toBeNull()
    expect(failed.error.value).toContain('天气读取失败：网络断开')
    failed.stop()
  })

  it('stop 后在途响应返回也不再写入状态', async () => {
    let resolveFetch: ((value: Response) => void) | null = null
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveFetch = resolve
          }),
      ),
    )
    const board = useWeather()
    const started = board.start()
    board.stop()
    resolveFetch?.(response(weatherPayload()))
    await started
    expect(board.weather.value).toBeNull()
    expect(board.error.value).toBeNull()
    expect(board.loading.value).toBe(false)
  })
})

describe('ChatPanel 右上角天气徽标', () => {
  it('在面板头部右侧显示天气状况与气温，悬停含高低温与来源，点击刷新', () => {
    const refresh = vi.fn()
    const root = mountChat({
      weather: SNAPSHOT,
      weatherError: null,
      weatherShown: true,
      onRefreshWeather: refresh,
    })
    const chip = root.querySelector('#weather-chip') as HTMLButtonElement
    expect(chip).not.toBeNull()
    expect(root.querySelector('.panel-head .chat-head-controls #weather-chip')).toBe(chip)
    // 位于头部控件最右侧
    expect(chip.parentElement?.lastElementChild).toBe(chip)
    expect(chip.textContent).toContain('多云')
    expect(chip.textContent).toContain('28℃')
    expect(chip.textContent).toContain('24~31℃')
    expect(chip.title).toContain('宁波市海曙区')
    expect(chip.title).toContain('今天 24~31℃')
    expect(chip.getAttribute('aria-label')).toContain('天气：多云 28℃')
    chip.click()
    expect(refresh).toHaveBeenCalledTimes(1)
  })

  it('无天气数据时显示不可用；完全未传天气属性时不渲染徽标', () => {
    let root = mountChat({
      weather: null,
      weatherError: '天气不可用：上游超时',
      weatherShown: true,
    })
    let chip = root.querySelector('#weather-chip') as HTMLButtonElement
    expect(chip).not.toBeNull()
    expect(chip.textContent).toContain('天气不可用')
    expect(chip.classList.contains('bad')).toBe(true)
    expect(chip.title).toContain('上游超时')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountChat()
    expect(root.querySelector('#weather-chip')).toBeNull()
  })

  it('有旧天气但刷新失败时保留数值并标记过期', () => {
    const root = mountChat({
      weather: SNAPSHOT,
      weatherError: '天气读取失败：超时',
      weatherShown: true,
    })
    const chip = root.querySelector('#weather-chip') as HTMLButtonElement
    expect(chip.textContent).toContain('多云')
    expect(chip.textContent).toContain('28℃')
    expect(chip.classList.contains('weather-stale')).toBe(true)
    expect(chip.title).toContain('天气读取失败：超时')
  })

  it('weatherShown=false 时不显示', () => {
    const root = mountChat({
      weather: SNAPSHOT,
      weatherError: null,
      weatherShown: false,
    })
    expect(root.querySelector('#weather-chip')).toBeNull()
  })
})
