<script setup lang="ts">
import { computed } from 'vue'
import { heatColor, normalize } from '../charts'
import { fmtValue } from '../format'
import type { HeatRow, PointCell, TelemetrySample } from '../types'

const props = withDefaults(
  defineProps<{
    rows: HeatRow[]
    samples: TelemetrySample[]
    columns?: number
  }>(),
  { columns: 24 },
)

/** 右侧补空列，保证样本不足时时间仍从右往左推进。 */
const cells = computed<(TelemetrySample | null)[]>(() => {
  const recent = props.samples.slice(-props.columns)
  const padding = Math.max(0, props.columns - recent.length)
  return [
    ...Array.from({ length: padding }, () => null as TelemetrySample | null),
    ...recent,
  ]
})

function cellOf(row: HeatRow, sample: TelemetrySample | null): PointCell | undefined {
  return sample ? sample.points[row.key] : undefined
}

function cellClass(row: HeatRow, sample: TelemetrySample | null): string {
  const cell = cellOf(row, sample)
  if (!cell || cell.value === null || cell.value === undefined) return 'heat-empty'
  if (cell.quality !== 'good') return 'heat-bad'
  if (row.kind === 'bool') return cell.value === true ? 'heat-on' : 'heat-off'
  return 'heat-num'
}

function cellStyle(row: HeatRow, sample: TelemetrySample | null): Record<string, string> | undefined {
  const cell = cellOf(row, sample)
  if (!cell || cell.quality !== 'good' || row.kind === 'bool' || !row.domain) return undefined
  const value = typeof cell.value === 'number' ? cell.value : Number(cell.value)
  if (!Number.isFinite(value)) return undefined
  return { background: heatColor(normalize(value, row.domain[0], row.domain[1])) }
}

function cellTitle(row: HeatRow, sample: TelemetrySample | null): string {
  if (!sample) return `${row.label} · 等待采样`
  const time = new Date(sample.t).toLocaleTimeString('zh-CN', { hour12: false })
  const cell = cellOf(row, sample)
  if (!cell || cell.value === null || cell.value === undefined) {
    return `${row.label} · ${time} · 无读数`
  }
  const quality = cell.quality === 'good' ? '' : `（${cell.quality}）`
  const text =
    row.kind === 'bool'
      ? cell.value
        ? '开'
        : '关'
      : `${fmtValue(cell.value)}${row.unit ? ` ${row.unit}` : ''}`
  return `${row.label} · ${time} · ${text}${quality}`
}
</script>

<template>
  <div class="heatmap">
    <div
      class="heat-grid"
      :style="{ gridTemplateColumns: `76px repeat(${columns}, minmax(2px, 1fr))` }"
    >
      <template v-for="row in rows" :key="row.key">
        <div v-if="row.groupLabel" class="heat-group">{{ row.groupLabel }}</div>
        <div class="heat-label" :title="row.label">{{ row.label }}</div>
        <div
          v-for="(sample, index) in cells"
          :key="index"
          class="heat-cell"
          :class="cellClass(row, sample)"
          :style="cellStyle(row, sample)"
          :title="cellTitle(row, sample)"
        />
      </template>
    </div>
    <div class="heat-axis">
      <span>-{{ columns }}s</span>
      <span>-{{ Math.round(columns / 2) }}s</span>
      <span>现在</span>
    </div>
    <div class="heat-legend">
      <span class="heat-scale">低<i class="heat-legend-bar"></i>高</span>
      <span class="heat-key"><i class="heat-swatch heat-empty"></i>无读数</span>
      <span class="heat-key"><i class="heat-swatch heat-bad"></i>读取失败</span>
    </div>
  </div>
</template>
