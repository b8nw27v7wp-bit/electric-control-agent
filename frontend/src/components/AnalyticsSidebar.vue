<script setup lang="ts">
import { computed } from 'vue'
import { formatNumber } from '../charts'
import { isRoomDevice } from '../rooms'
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

const HEAT_COLUMNS = 24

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

const heatRows = computed<HeatRow[]>(() => {
  const rows: HeatRow[] = []
  // 热力图保持原有演示回路（继电器板/电表）；医院机房只在设备状态模块展示
  const rooms = props.devices.filter((device) => isRoomDevice(device.id))
  const source = rooms.length === props.devices.length ? props.devices : props.devices.filter((d) => !isRoomDevice(d.id))
  for (const device of source) {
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
