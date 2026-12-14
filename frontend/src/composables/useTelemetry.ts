import { computed, ref, watch, type Ref } from 'vue'
import {
  TELEMETRY_MAX_SAMPLES,
  TELEMETRY_WINDOW_MS,
  sampleDevices,
} from '../telemetry'
import type { Device, PeakPoint, SeriesPoint, TelemetrySample } from '../types'

export interface TelemetryOptions {
  windowMs?: number
  maxSamples?: number
  now?: () => number
}

/**
 * 把每秒一次的 `/api/state` 快照累积成会话内的遥测序列。
 *
 * 契约：
 * - 只读：不触发任何设备写入，也不新增后端接口。
 * - 页面刷新或重新进入后历史归零；数据仅存在于当前标签页内存。
 * - `devices` 每次被状态轮询替换时记录一个样本，而不是自己再发请求。
 */
export function useTelemetry(devices: Ref<Device[]>, options: TelemetryOptions = {}) {
  const windowMs = options.windowMs ?? TELEMETRY_WINDOW_MS
  const maxSamples = options.maxSamples ?? TELEMETRY_MAX_SAMPLES
  const now = options.now ?? Date.now

  const samples = ref<TelemetrySample[]>([])
  const peak = ref<PeakPoint | null>(null)

  const stop = watch(
    devices,
    (list) => {
      if (!list.length) return
      const t = now()
      const previous = samples.value.length ? samples.value[samples.value.length - 1] : null
      const sample = sampleDevices(list, t, previous)

      if (
        sample.powerKw !== null &&
        (peak.value === null || sample.powerKw > peak.value.v)
      ) {
        peak.value = { t, v: sample.powerKw }
      }

      const cutoff = t - windowMs
      const kept = samples.value.filter((item) => item.t >= cutoff)
      kept.push(sample)
      samples.value = kept.slice(-maxSamples)
    },
    { flush: 'sync' },
  )

  const latest = computed<TelemetrySample | null>(
    () => samples.value[samples.value.length - 1] ?? null,
  )

  function numericSeries(key: 'powerKw' | 'voltageV' | 'currentA'): SeriesPoint[] {
    const series: SeriesPoint[] = []
    for (const sample of samples.value) {
      const value = sample[key]
      if (value !== null) series.push({ t: sample.t, v: value })
    }
    return series
  }

  const powerSeries = computed(() => numericSeries('powerKw'))
  const voltageSeries = computed(() => numericSeries('voltageV'))
  const currentSeries = computed(() => numericSeries('currentA'))
  const energySeries = computed<SeriesPoint[]>(() =>
    samples.value.map((sample) => ({ t: sample.t, v: sample.energyKwh })),
  )

  const energyKwh = computed(() => latest.value?.energyKwh ?? 0)
  const hasPower = computed(() => samples.value.some((sample) => sample.powerKw !== null))

  return {
    samples,
    peak,
    latest,
    powerSeries,
    voltageSeries,
    currentSeries,
    energySeries,
    energyKwh,
    hasPower,
    stop,
  }
}
