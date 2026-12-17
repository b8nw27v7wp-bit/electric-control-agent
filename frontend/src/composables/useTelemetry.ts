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
 * - `devices` 每次被状态轮询替换、或 SSE 存活期间被 1s 采样节拍替换引用时
 *   记录一个样本，而不是自己再发请求；SSE 静默超过心跳窗口后采样自动停止。
 * - `stop()` 幂等注销监听并丢弃尚未返回的 `restore()` 结果；返回对象暴露的
 *   `stop` 必须在组件卸载时调用（`useTelemetry` 自身没有定时器）。
 */
export function useTelemetry(devices: Ref<Device[]>, options: TelemetryOptions = {}) {
  const windowMs = options.windowMs ?? TELEMETRY_WINDOW_MS
  const maxSamples = options.maxSamples ?? TELEMETRY_MAX_SAMPLES
  const now = options.now ?? Date.now

  const samples = ref<TelemetrySample[]>([])
  const peak = ref<PeakPoint | null>(null)
  const restoring = ref(false)
  /** 调用 `stop()` 后置位：停止后再到达的异步结果与 watch 回调不得再写状态。 */
  let stopped = false

  /** 合并服务端历史；若实时采样已经先开始，把累计值抬到服务端口径。 */
  function mergeRestored(data: TelemetryHistoryResponse): void {
    if (stopped || !data.enabled) return
    const t = now()
    const cutoff = t - windowMs
    const local = samples.value
    // 本地已实时采样时，以本地样本覆盖的时间段为准：服务端历史只补更早的区间，
    // 同一时刻以带 points 的本地样本替换服务端样本（避免两套口径混在一起）。
    const localStart = local.length ? local[0].t : null
    const restored: TelemetrySample[] = data.samples
      .filter((sample) => sample.t >= cutoff)
      .filter((sample) => localStart === null || sample.t < localStart)
      .map((sample) => ({
        t: sample.t,
        powerKw: sample.power_kw,
        voltageV: sample.voltage_v,
        currentA: sample.current_a,
        energyKwh: sample.energy_kwh,
        points: {},
      }))

    if (local.length) {
      const last = local[local.length - 1]
      const offset = Math.max(
        data.energy_kwh - last.energyKwh,
        -local[0].energyKwh,
      )
      if (offset !== 0) {
        samples.value = local.map((sample) => ({
          ...sample,
          energyKwh: sample.energyKwh + offset,
        }))
      }
    }

    if (restored.length) {
      const byT = new Map<number, TelemetrySample>()
      for (const sample of restored) byT.set(sample.t, sample)
      for (const sample of samples.value) byT.set(sample.t, sample)
      const merged = [...byT.values()]
        .filter((sample) => sample.t >= cutoff)
        .sort((a, b) => a.t - b.t)
      samples.value = merged.slice(-maxSamples)
    }
    if (data.peak_kw !== null && data.peak_at) {
      const restoredPeak = { t: Date.parse(data.peak_at), v: data.peak_kw }
      if (
        Number.isFinite(restoredPeak.t) &&
        (peak.value === null || restoredPeak.v > peak.value.v)
      ) {
        peak.value = restoredPeak
      }
    }
  }

  async function restore(): Promise<void> {
    if (stopped || restoring.value) return
    restoring.value = true
    try {
      const windowS = Math.max(Math.round(windowMs / 1000), 10)
      const data = await api<TelemetryHistoryResponse>(
        `/api/history/telemetry?window_s=${windowS}`,
      )
      if (stopped) return
      mergeRestored(data)
    } catch {
      // 历史不可用时按本次页面会话从 0 开始，不影响实时采样。
    } finally {
      if (!stopped) restoring.value = false
    }
  }

  if (options.restore) {
    void restore()
  }

  const stopWatch = watch(
    devices,
    (list) => {
      if (stopped || !list.length) return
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
      // 同一毫秒的采样只保留最新一条，避免曲线出现重复横坐标。
      const kept = samples.value.filter((item) => item.t >= cutoff && item.t !== t)
      kept.push(sample)
      kept.sort((a, b) => a.t - b.t)
      samples.value = kept.slice(-maxSamples)
    },
    { flush: 'sync' },
  )

  /**
   * 停止遥测：注销 `devices` 监听，并让已发出的 `restore()` 返回后丢弃结果。
   * 幂等；调用后再修改 `devices` 或等待历史返回都不会再改动 `samples`/`peak`。
   */
  function stop(): void {
    if (stopped) return
    stopped = true
    stopWatch()
  }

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
