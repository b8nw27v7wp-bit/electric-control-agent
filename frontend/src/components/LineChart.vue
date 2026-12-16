<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, useId } from 'vue'
import { areaPath, formatAxis, formatNumber, linePath, splitGaps } from '../charts'
import type { PeakPoint, SeriesPoint } from '../types'

const props = withDefaults(
  defineProps<{
    title: string
    unit: string
    series: SeriesPoint[]
    color?: string
    height?: number
    windowMs?: number
    baseline?: 'zero' | 'auto'
    compact?: boolean
    digits?: number
    peak?: PeakPoint | null
  }>(),
  {
    color: '#1d1d1f',
    height: 112,
    windowMs: 120_000,
    baseline: 'auto',
    compact: false,
    digits: 2,
    peak: null,
  },
)

const MARGIN = { left: 34, right: 8, top: 10, bottom: 16 }
const gradientId = `chart-fill-${useId()}`

const box = ref<HTMLElement | null>(null)
const width = ref(300)
const marginLeft = computed(() => (props.compact ? 8 : MARGIN.left))
let observer: ResizeObserver | null = null
let frame = 0

onMounted(() => {
  const measure = (): void => {
    if (box.value) width.value = Math.max(120, box.value.clientWidth)
  }
  // ResizeObserver 回调里直接改尺寸会触发浏览器「undelivered notifications」循环警告；
  // 放到下一帧测量，DOM 稳定后再更新图表宽度。
  const schedule = (): void => {
    cancelAnimationFrame(frame)
    frame = requestAnimationFrame(measure)
  }
  measure()
  if (typeof ResizeObserver !== 'undefined' && box.value) {
    observer = new ResizeObserver(schedule)
    observer.observe(box.value)
  }
})

onBeforeUnmount(() => {
  observer?.disconnect()
  cancelAnimationFrame(frame)
})

const current = computed<number | null>(() => {
  const last = props.series[props.series.length - 1]
  return last ? last.v : null
})

const currentText = computed(() =>
  current.value === null ? '—' : formatNumber(current.value, props.digits),
)

const view = computed(() => {
  const points = props.series.filter((point) => Number.isFinite(point.v))
  if (points.length < 2) return null

  const end = points[points.length - 1].t
  // 历史不足一个窗口时从第一个样本开始，避免整条线挤在右端。
  const start = Math.max(end - props.windowMs, points[0].t)
  const visible = points.filter((point) => point.t >= start)
  if (visible.length < 2) return null

  const values = visible.map((point) => point.v)
  let lo = Math.min(...values)
  let hi = Math.max(...values)
  if (props.baseline === 'zero') lo = Math.min(0, lo)

  if (hi - lo < 1e-9) {
    const padding = Math.abs(hi) * 0.2 || 1
    lo -= padding
    hi += padding
  } else {
    const padding = (hi - lo) * 0.12
    lo -= padding
    hi += padding
    if (props.baseline === 'zero') lo = Math.min(0, lo)
  }

  const plotWidth = Math.max(1, width.value - marginLeft.value - MARGIN.right)
  const plotHeight = Math.max(1, props.height - MARGIN.top - MARGIN.bottom)
  // 同一毫秒内的两次刷新会让 end === start；用 1ms 兜底避免除零。
  const spanMs = Math.max(1, end - start)
  const x = (t: number): number => marginLeft.value + ((t - start) / spanMs) * plotWidth
  const y = (value: number): number =>
    MARGIN.top + (1 - (value - lo) / (hi - lo)) * plotHeight

  const segments = splitGaps(visible, 5000)
    .map((segment) => segment.map((point) => ({ x: x(point.t), y: y(point.v) })))
    .filter((segment) => segment.length > 0)

  const last = visible[visible.length - 1]
  const peakPoint =
    props.peak && props.peak.t >= start && props.peak.t <= end
      ? { x: x(props.peak.t), y: y(props.peak.v), value: props.peak.v }
      : null

  const grid = [0, 0.5, 1].map((ratio) => ({
    y: MARGIN.top + ratio * plotHeight,
    value: hi - ratio * (hi - lo),
  }))

  const seconds = Math.max(1, Math.round(spanMs / 1000))
  const xLabels = [
    { x: marginLeft.value, text: `-${seconds}s`, anchor: 'start' as const },
    {
      x: marginLeft.value + plotWidth / 2,
      text: `-${Math.round(seconds / 2)}s`,
      anchor: 'middle' as const,
    },
    { x: marginLeft.value + plotWidth, text: '现在', anchor: 'end' as const },
  ]

  return {
    linePaths: segments.map(linePath),
    areaPaths: segments.map((segment) => areaPath(segment, y(lo))),
    last: { x: x(last.t), y: y(last.v) },
    peakPoint,
    grid,
    xLabels,
    span: hi - lo,
  }
})
</script>

<template>
  <div class="chart" :class="{ compact }">
    <div class="chart-head">
      <span class="chart-title">
        <i class="chart-dot" :style="{ background: color }"></i>{{ title }}
      </span>
      <span class="chart-value">
        <strong>{{ currentText }}</strong>
        <em>{{ unit }}</em>
      </span>
    </div>
    <div ref="box" class="chart-body">
      <svg
        v-if="view"
        class="chart-svg"
        :viewBox="`0 0 ${width} ${height}`"
        :width="width"
        :height="height"
        role="img"
        :aria-label="`${title}折线图`"
      >
        <defs>
          <linearGradient :id="gradientId" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" :stop-color="color" stop-opacity="0.16" />
            <stop offset="100%" :stop-color="color" stop-opacity="0.01" />
          </linearGradient>
        </defs>
        <line
          v-for="(line, index) in view.grid"
          :key="`grid-${index}`"
          class="chart-grid"
          :x1="marginLeft"
          :x2="width - MARGIN.right"
          :y1="line.y"
          :y2="line.y"
        />
        <template v-if="!compact">
          <text
            v-for="(line, index) in view.grid"
            :key="`axis-${index}`"
            class="chart-axis"
            :x="marginLeft - 4"
            :y="line.y + 3"
            text-anchor="end"
          >
            {{ formatAxis(line.value, view.span) }}
          </text>
        </template>
        <path
          v-for="(path, index) in view.areaPaths"
          :key="`area-${index}`"
          :d="path"
          :fill="`url(#${gradientId})`"
          stroke="none"
        />
        <path
          v-for="(path, index) in view.linePaths"
          :key="`line-${index}`"
          :d="path"
          fill="none"
          :stroke="color"
          stroke-width="1.6"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
        <circle
          v-if="view.peakPoint"
          class="chart-peak"
          :cx="view.peakPoint.x"
          :cy="view.peakPoint.y"
          r="3"
        >
          <title>{{ `峰值 ${formatNumber(view.peakPoint.value, digits)} ${unit}` }}</title>
        </circle>
        <circle :cx="view.last.x" :cy="view.last.y" r="2.6" :fill="color" />
        <text
          v-for="(label, index) in view.xLabels"
          :key="`x-${index}`"
          class="chart-axis"
          :x="label.x"
          :y="height - 3"
          :text-anchor="label.anchor"
        >
          {{ label.text }}
        </text>
      </svg>
      <div v-else class="chart-empty">采集数据中…</div>
    </div>
  </div>
</template>
