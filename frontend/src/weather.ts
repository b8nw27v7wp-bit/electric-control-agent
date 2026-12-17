import type { WeatherSnapshotView } from './types'

/** 无符号数值格式化：整数不带小数点，其余保留 1 位。 */
export function formatTemperature(value: number): string {
  if (!Number.isFinite(value)) return '--'
  const rounded = Math.round(value * 10) / 10
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)
}

/** WMO 天气代码 → 简短图标；未知代码按中文状况兜底。 */
export function weatherIcon(
  weather: Pick<WeatherSnapshotView, 'condition' | 'weather_code'> | null | undefined,
): string {
  if (!weather) return '🌡️'
  const code = weather.weather_code
  if (typeof code === 'number' && Number.isFinite(code)) {
    if (code === 0) return '☀️'
    if (code === 1 || code === 2) return '⛅'
    if (code === 3) return '☁️'
    if (code === 45 || code === 48) return '🌫️'
    if (code >= 51 && code <= 57) return '🌦️'
    if (code >= 61 && code <= 67) return '🌧️'
    if (code >= 71 && code <= 77) return '❄️'
    if (code >= 80 && code <= 82) return '🌧️'
    if (code === 85 || code === 86) return '❄️'
    if (code >= 95 && code <= 99) return '⛈️'
  }
  switch (weather.condition) {
    case '晴':
      return '☀️'
    case '多云':
      return '⛅'
    case '阴':
      return '☁️'
    case '雾':
      return '🌫️'
    case '毛毛雨':
      return '🌦️'
    case '雨':
      return '🌧️'
    case '雪':
      return '❄️'
    case '雷雨':
      return '⛈️'
    default:
      return '🌡️'
  }
}

/** 对话框右上角的主文案，例如「多云 28℃」。 */
export function weatherHeadline(weather: WeatherSnapshotView): string {
  return `${weather.condition} ${formatTemperature(weather.temperature_c)}℃`
}

function formatTime(iso: string): string {
  const stamp = new Date(iso)
  if (Number.isNaN(stamp.getTime())) return iso
  return stamp.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

/** 悬停提示：地点、体感、高低温、湿度、数据时间与来源（含缓存标记）。 */
export function weatherTooltip(weather: WeatherSnapshotView): string {
  const parts = [
    weather.location,
    weather.condition,
    `当前 ${formatTemperature(weather.temperature_c)}℃`,
  ]
  if (weather.feels_like_c !== null && Number.isFinite(weather.feels_like_c)) {
    parts.push(`体感 ${formatTemperature(weather.feels_like_c)}℃`)
  }
  parts.push(
    `今天 ${formatTemperature(weather.today_min_c)}~${formatTemperature(weather.today_max_c)}℃`,
  )
  if (
    weather.humidity_percent !== null &&
    Number.isFinite(weather.humidity_percent)
  ) {
    parts.push(`湿度 ${formatTemperature(weather.humidity_percent)}%`)
  }
  parts.push(`更新 ${formatTime(weather.fetched_at)}`)
  parts.push(`来源 ${weather.source}${weather.cached ? '（缓存）' : ''}`)
  parts.push('点击刷新')
  return parts.join(' · ')
}
