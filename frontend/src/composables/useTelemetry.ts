import { computed, ref, watch, type Ref } from 'vue'
import { api } from '../api'
import {
  TELEMETRY_MAX_SAMPLES,
  TELEMETRY_WINDOW_MS,
  sampleDevices,
} from '../telemetry'
import type {
  Device,
  PeakPoint,
  SeriesPoint,
  TelemetryHistoryResponse,
  TelemetrySample,
} from '../types'

export interface TelemetryOptions {
  windowMs?: number
  maxSamples?: number
  now?: () => number
  /** 启动时从服务端 `/api/history/telemetry` 接上累计用电与最近采样。 */
  restore?: boolean
}

/**
 * 把每秒一次的 `/api/state` 快照累积成遥测序列。
 *
 * 契约：
 * - 只读：不触发任何设备写入。
 * - `restore` 打开时，先用服务端持久化的累计电量与最近采样垫底，页面刷新或
 *   服务重启后曲线与累计值接着上次，而不是从 0 重新积分。
 * - `devices` 每次被状态轮询替换时记录一个样本，而不是自己再发请求。
 */
export function useTelemetry(devices: Ref<Device[]>, options: TelemetryOptions = {}) {
  const windowMs = options.windowMs ?? TELEMETRY_WINDOW_MS
  const maxSamples = options.maxSamples ?? TELEMETRY_MAX_SAMPLES
  const now = options.now ?? Date.now

  const samples = ref<TelemetrySample[]>([])
  const peak = ref<PeakPoint | null>(null)
  const restoring = ref(false)

  /** 合并服务端历史；若实时采样已经先开始，把累计值抬到服务端口径。 */
  function mergeRestored(data: TelemetryHistoryResponse): void {
    if (!data.enabled) return
    const t = now()
    const restored: TelemetrySample[] = data.samples
      .filter((sample) => sample.t >= t - windowMs)
      .map((sample) => ({
        t: sample.t,
        powerKw: sample.power_kw,
        voltageV: sample.voltage_v,
        currentA: sample.current_a,
        energyKwh: sample.energy_kwh,
        points: {},
      }))

    if (samples.value.length) {
      const last = samples.value[samples.value.length - 1]
      const offset = Math.max(
        data.energy_kwh - last.energyKwh,
        -samples.value[0].energyKwh,
      )
      if (offset !== 0) {
        samples.value = samples.value.map((sample) => ({
          ...sample,
          energyKwh: sample.energyKwh + offset,
        }))
      }
    }

    if (restored.length) {
      const merged = [...restored, ...samples.value].sort((a, b) => a.t - b.t)
      samples.value = merged.slice(-maxSamples)
    }
    if (data.peak_kw !== null && data.peak_at) {
      peak.value = { t: Date.parse(data.peak_at), v: data.peak_kw }
    }
  }

  async function restore(): Promise<void> {
    if (restoring.value) return
    restoring.value = true
    try {
      const windowS = Math.max(Math.round(windowMs / 1000), 10)
      const data = await api<TelemetryHistoryResponse>(
        `/api/history/telemetry?window_s=${windowS}`,
      )
      mergeRestored(data)
    } catch {
      // 历史不可用时按本次页面会话从 0 开始，不影响实时采样。
    } finally {
      restoring.value = false
    }
  }

  if (options.restore) {
    void restore()
  }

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
    restoring,
    restore,
    stop,
  }
}
