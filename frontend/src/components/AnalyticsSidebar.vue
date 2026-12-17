<script setup lang="ts">
import { computed } from 'vue'
import { formatNumber } from '../charts'
import { groupPoints, roleLabel, type DeviceGroup } from '../grouping'
import { HEAT_PICKS, type HeatPick } from '../heatPicks'
import type {
  Device,
  DevicePoint,
  DeviceProfile,
  HeatRow,
  PeakPoint,
  PointCell,
  PollerState,
  SeriesPoint,
  TelemetrySample,
} from '../types'
import DevicePanel from './DevicePanel.vue'
import HeatmapPanel from './HeatmapPanel.vue'
import LineChart from './LineChart.vue'

// 热力图方块总数：18 行 × 16 列 = 288 格（比 18×24=432 少 1/3）。
const HEAT_COLUMNS = 16

const props = defineProps<{
  devices: Device[]
  profiles: DeviceProfile[]
  poller: PollerState | null
  samples: TelemetrySample[]
  powerSeries: SeriesPoint[]
  energySeries: SeriesPoint[]
  voltageSeries: SeriesPoint[]
  currentSeries: SeriesPoint[]
  latestPower: number | null
  peak: PeakPoint | null
  energyKwh: number
  hasPower: boolean
}>()

const emit = defineEmits<{
  openMock: [device: Device]
}>()

function openMock(device: Device): void {
  emit('openMock', device)
}

function numericValues(key: string): number[] {
  const values: number[] = []
  for (const sample of props.samples) {
    const cell: PointCell | undefined = sample.points[key]
    if (!cell || cell.quality !== 'good') continue
    const value = typeof cell.value === 'number' ? cell.value : Number(cell.value)
    if (Number.isFinite(value)) values.push(value)
  }
  return values
}

function domainForValues(unit: string | null, values: number[]): [number, number] | null {
  if (unit === '%') return [0, 100]
  if (!values.length) return null

  const min = Math.min(...values)
  const max = Math.max(...values)
  if (max - min < 1e-9) {
    const padding = Math.abs(max) * 0.1 || 1
    return [max - padding, max + padding]
  }
  const padding = (max - min) * 0.1
  return [min - padding, max + padding]
}

function domainFor(point: DevicePoint, values: number[]): [number, number] | null {
  if (point.unit === '%') return [0, 100]
  if (!values.length) return null

  const min = Math.min(...values)
  const max = Math.max(...values)
  // 功率和电流从 0 起算，热力图才能反映负载率而不是窗口内的相对波动。
  if (point.unit === 'kW' || point.unit === 'A') {
    return [0, Math.max(max, 1e-6)]
  }
  if (max - min < 1e-9) {
    const padding = Math.abs(max) * 0.1 || 1
    return [max - padding, max + padding]
  }
  const padding = (max - min) * 0.1
  return [min - padding, max + padding]
}

/** 逐台布尔量聚合为「台数」：任一台读数异常时该格标为异常，不假装全部正常。 */
function countCell(deviceId: string, group: DeviceGroup, role: 'run' | 'fault') {
  return (sample: TelemetrySample): PointCell | undefined => {
    let total = 0
    let seen = false
    for (const unit of group.units) {
      const member = unit.roles[role]
      if (!member) continue
      const cell = sample.points[`${deviceId}.${member.name}`]
      if (!cell) continue
      seen = true
      // 保留真实质量（stale/error/…），不统一抹成 stale。
      if (cell.quality !== 'good') return { value: null, quality: cell.quality || 'stale' }
      if (cell.value === true) total += 1
    }
    return seen ? { value: total, quality: 'good' } : undefined
  }
}

/** 逐台数值量取均值（设定值/实际开度），单台组等于它自己。 */
function meanCell(deviceId: string, group: DeviceGroup, role: string) {
  return (sample: TelemetrySample): PointCell | undefined => {
    let sum = 0
    let count = 0
    let seen = false
    for (const unit of group.units) {
      const member = unit.roles[role]
      if (!member) continue
      const cell = sample.points[`${deviceId}.${member.name}`]
      if (!cell) continue
      seen = true
      if (cell.quality !== 'good') return { value: null, quality: cell.quality || 'stale' }
      const value = typeof cell.value === 'number' ? cell.value : Number(cell.value)
      if (Number.isFinite(value)) {
        sum += value
        count += 1
      }
    }
    if (!seen) return undefined
    return count ? { value: sum / count, quality: 'good' } : { value: null, quality: 'stale' }
  }
}

function valuesFromCell(cell: (sample: TelemetrySample) => PointCell | undefined): number[] {
  const values: number[] = []
  for (const sample of props.samples) {
    const current = cell(sample)
    if (!current || current.quality !== 'good') continue
    const value = typeof current.value === 'number' ? current.value : Number(current.value)
    if (Number.isFinite(value)) values.push(value)
  }
  return values
}

const heatRows = computed<HeatRow[]>(() => {
  const rows: HeatRow[] = []
  const profileById = new Map<string, DeviceProfile>()
  for (const profile of props.profiles) profileById.set(profile.id, profile)

  // 机房设备：只画手选的关键行（frontend/src/heatPicks.ts，18 行 ≤ 原 56 行的 1/3）。
  // 每行仍是「设备类别 → 数量/均值」聚合：运行台数、故障台数、设定量均值。
  for (const device of props.devices) {
    const groups = groupPoints(device, profileById.get(device.id)?.groups)
    if (groups.length) {
      let first = true
      for (const pick of HEAT_PICKS.filter((item: HeatPick) => item.device === device.id)) {
        const group = groups.find((item) => item.key === pick.group)
        if (!group) continue
        let row: HeatRow | null = null
        if (pick.metric === 'run' && group.hasRun) {
          row = {
            key: `${device.id}.${group.key}.run_count`,
            label: `${group.label}运行`,
            unit: '台',
            kind: 'number',
            domain: [0, Math.max(group.unitCount, 1)],
            cell: countCell(device.id, group, 'run'),
          }
        } else if (pick.metric === 'fault' && group.hasFault) {
          row = {
            key: `${device.id}.${group.key}.fault_count`,
            label: `${group.label}故障`,
            unit: '台',
            kind: 'number',
            domain: [0, Math.max(group.unitCount, 1)],
            cell: countCell(device.id, group, 'fault'),
          }
        } else if (group.analogRoles.includes(pick.metric)) {
          const sampleMember = group.units.find((unit) => unit.roles[pick.metric])?.roles[pick.metric]
          const unit = sampleMember?.pointUnit ?? null
          const cell = meanCell(device.id, group, pick.metric)
          row = {
            key: `${device.id}.${group.key}.${pick.metric}`,
            label: `${group.label}${roleLabel(group.key, pick.metric)}`,
            unit,
            kind: 'number',
            domain: domainForValues(unit, valuesFromCell(cell)),
            cell,
          }
        }
        if (!row) continue
        if (first) {
          row.groupLabel = device.name
          first = false
        }
        rows.push(row)
      }
      continue
    }

    // 通用设备/旧配置：保留逐点平铺，行为与之前一致。
    device.points.forEach((point, index) => {
      const key = `${device.id}.${point.name}`
      const isBool =
        point.kind === 'coil' ||
        point.kind === 'discrete_input' ||
        typeof point.value === 'boolean'
      const values = isBool ? [] : numericValues(key)
      rows.push({
        key,
        label: point.label,
        unit: point.unit,
        kind: isBool ? 'bool' : 'number',
        domain: isBool ? null : domainFor(point, values),
        groupLabel: index === 0 ? device.name : undefined,
      })
    })
  }
  return rows
})

const peakTime = computed(() =>
  props.peak
    ? new Date(props.peak.t).toLocaleTimeString('zh-CN', { hour12: false })
    : '',
)
</script>

<template>
  <aside class="analytics">
    <section class="panel analytics-panel">
      <div class="panel-head">
        <h2>实时用电</h2>
        <span class="live-tag"><i class="live-dot"></i>1s 采样 · 2 分钟窗口</span>
      </div>
      <div class="stat-grid">
        <div class="stat stat-primary">
          <span class="stat-k">当前功率</span>
          <span class="stat-v">{{ latestPower === null ? '—' : formatNumber(latestPower) }}</span>
          <span class="stat-u">kW</span>
        </div>
        <div class="stat stat-secondary stat-peak">
          <span class="stat-k">峰值</span>
          <span class="stat-v">{{ peak ? formatNumber(peak.v) : '—' }}</span>
          <span class="stat-u">kW</span>
        </div>
        <div
          class="stat stat-secondary stat-energy"
          title="服务端按功率对时间积分并持久化；刷新页面或重启服务后继续累计。"
        >
          <span class="stat-k">累计用电</span>
          <span class="stat-v">{{ hasPower ? formatNumber(energyKwh, 3) : '—' }}</span>
          <span class="stat-u">kWh</span>
        </div>
      </div>
      <div class="stat-note">
        <span v-if="peak">峰值出现于 {{ peakTime }}</span>
        <span v-if="peak" class="stat-sep">·</span>
        <span title="服务端按功率对时间积分并持久化；刷新页面或重启服务后继续累计。">
          累计用电为积分估算，已接上历史
        </span>
      </div>

      <LineChart
        title="有功功率"
        unit="kW"
        :series="powerSeries"
        :peak="peak"
        color="#1d1d1f"
      />
      <LineChart
        title="累计用电"
        unit="kWh"
        :series="energySeries"
        :digits="3"
        baseline="zero"
        color="#1d7a3c"
      />
      <div class="spark-grid">
        <LineChart
          title="电压"
          unit="V"
          :series="voltageSeries"
          :height="64"
          compact
          color="#b25000"
        />
        <LineChart
          title="电流"
          unit="A"
          :series="currentSeries"
          :height="64"
          compact
          color="#0b6e99"
        />
      </div>
    </section>

    <section class="panel analytics-panel">
      <div class="panel-head">
        <h2>实时热力图</h2>
        <span class="muted">最近 {{ HEAT_COLUMNS }}s</span>
      </div>
      <HeatmapPanel :rows="heatRows" :samples="samples" :columns="HEAT_COLUMNS" />
    </section>

    <DevicePanel
      :devices="devices"
      :profiles="profiles"
      :poller="poller"
      @open-mock="openMock"
    />
  </aside>
</template>
