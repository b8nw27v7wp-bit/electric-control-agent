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
  { columns: 16 },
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

const legendColors = computed<string[]>(() => [0, 0.25, 0.5, 0.75, 1].map((v) => heatColor(v)))

function cellOf(row: HeatRow, sample: TelemetrySample | null): PointCell | undefined {
  if (row.cell) return sample ? row.cell(sample) : undefined
  return sample ? sample.points[row.key] : undefined
}

function cellClass(row: HeatRow, sample: TelemetrySample | null): string {
  const cell = cellOf(row, sample)
  if (!cell) return 'heat-empty'
  const hasValue = cell.value !== null && cell.value !== undefined
  if (cell.quality !== 'good') {
    // 从未读过的点（unknown 且无值）显示「无读数」；陈旧/失败即使没有值也标异常。
    if (!hasValue && (cell.quality === 'unknown' || !cell.quality)) return 'heat-empty'
    return 'heat-bad'
  }
  if (!hasValue) return 'heat-empty'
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
  const quality = !cell || cell.quality === 'good' ? '' : `（${cell.quality}）`
  if (!cell || cell.value === null || cell.value === undefined) {
    return `${row.label} · ${time} · 无读数${quality}`
  }
  const text =
    row.kind === 'bool'
      ? cell.value
        ? '开'
        : '关'
      : `${fmtValue(cell.value)}${row.unit ? ` ${row.unit}` : ''}`
  return `${row.label} · ${time} · ${text}${quality}`
}

function qualityAbnormal(cell: PointCell | undefined): boolean {
  if (!cell || cell.quality === 'good') return false
  const hasValue = cell.value !== null && cell.value !== undefined
  if (!hasValue && (cell.quality === 'unknown' || !cell.quality)) return false
  return true
}

/** 最新一格的值，显示在行标签右侧，一眼能读数，不靠颜色猜。 */
function latestText(row: HeatRow): string {
  const last = cells.value[cells.value.length - 1] ?? null
  const cell = cellOf(row, last)
  if (qualityAbnormal(cell)) return '异常'
  if (!cell || cell.value === null || cell.value === undefined) return '—'
  if (row.kind === 'bool') return cell.value ? '开' : '关'
  return `${fmtValue(cell.value)}${row.unit ? ` ${row.unit}` : ''}`
}

function latestBad(row: HeatRow): boolean {
  const last = cells.value[cells.value.length - 1] ?? null
  return qualityAbnormal(cellOf(row, last))
}
</script>

<template>
  <div class="heatmap" :style="{ '--heat-cols': String(columns) }">
    <div class="heat-rows">
      <template v-for="row in rows" :key="row.key">
        <div v-if="row.groupLabel" class="heat-group">{{ row.groupLabel }}</div>
        <div class="heat-row">
          <div class="heat-head">
            <span class="heat-name" :title="row.label">{{ row.label }}</span>
            <span class="heat-now" :class="{ 'is-bad': latestBad(row) }">{{ latestText(row) }}</span>
          </div>
          <div class="heat-cells">
            <div
              v-for="(sample, index) in cells"
              :key="index"
              class="heat-cell"
              :class="cellClass(row, sample)"
              :style="cellStyle(row, sample)"
              :title="cellTitle(row, sample)"
            />
          </div>
        </div>
      </template>
    </div>
    <div class="heat-axis">
      <span>-{{ columns }}s</span>
      <span>-{{ Math.round(columns / 2) }}s</span>
      <span>现在</span>
    </div>
    <div class="heat-legend">
      <span class="heat-scale">
        低
        <i
          v-for="(color, index) in legendColors"
          :key="index"
          class="heat-legend-cell"
          :style="{ background: color }"
        />
        高
      </span>
      <span class="heat-key"><i class="heat-swatch heat-empty"></i>无读数</span>
      <span class="heat-key"><i class="heat-swatch heat-bad"></i>读取失败</span>
    </div>
  </div>
</template>
