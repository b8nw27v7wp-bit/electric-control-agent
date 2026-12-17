<script setup lang="ts">
import { computed } from 'vue'
import { fmtValue } from '../format'
import {
  groupPoints,
  isMonitorGroup,
  summarizeGroups,
  type DeviceGroup,
  type GroupPoint,
} from '../grouping'
import { isRoomDevice } from '../rooms'
import type { Device, DevicePointSpec, DeviceProfile, PollerState } from '../types'

const props = defineProps<{
  devices: Device[]
  profiles: DeviceProfile[]
  poller: PollerState | null
}>()

const emit = defineEmits<{
  openMock: [device: Device]
}>()

interface RoomRow {
  device: Device
  profile: DeviceProfile | null
  groups: DeviceGroup[]
  summary: { units: number; running: number; faults: number; stale: number }
}

/** 实时设备与静态点表按 id 对齐；没有档案的设备只显示实时点，不显示点表。 */
const rows = computed<RoomRow[]>(() => {
  const byId = new Map<string, DeviceProfile>()
  for (const profile of props.profiles) byId.set(profile.id, profile)
  // 设备状态模块只展示医院 8 个机房；机房档案缺失时退回全部设备（兼容旧配置/测试）
  const rooms = props.devices.filter((device) => isRoomDevice(device.id))
  const source = rooms.length ? rooms : props.devices
  return source.map((device) => {
    const profile = byId.get(device.id) ?? null
    const groups = groupPoints(device, profile?.groups)
    return { device, profile, groups, summary: summarizeGroups(groups) }
  })
})

function rangeText(point: DevicePointSpec): string {
  if (point.min === null && point.max === null) return '—'
  return `${point.min ?? '—'}..${point.max ?? '—'}`
}

function scaleText(point: DevicePointSpec): string {
  const sign = point.offset < 0 ? '−' : '+'
  return `${point.scale} ${sign}${Math.abs(point.offset)}`
}

/** 逐台明细里的单元格：布尔量显示开/关，数值量带单位，质量异常标红。 */
function cellText(point: GroupPoint | undefined): string {
  if (!point) return '—'
  const text = fmtValue(point.value)
  return point.pointUnit && typeof point.value === 'number' ? `${text} ${point.pointUnit}` : text
}

function cellBad(point: GroupPoint | undefined): boolean {
  return point !== undefined && point.quality !== 'good'
}

/** 传输层显示名：界面不出现 mock/模拟字样，本地内置通道显示为「本地」。 */
function transportText(device: Device): string {
  return device.transport === 'mock' ? '本地' : device.transport
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h2>设备状态</h2>
      <span id="poll-info" class="muted">
        {{ poller ? `刷新 ${poller.interval_s}s · ${poller.running ? '运行中' : '已停止'}` : '按需刷新' }}
      </span>
    </div>
    <div id="devices" class="devices">
      <div v-for="row in rows" :key="row.device.id" class="device">
        <div class="device-head">
          <div>
            <div class="device-title">{{ row.device.name }}</div>
            <div class="device-meta">
              {{ `${row.device.id} · ${transportText(row.device)} · ${row.device.connected ? '已连接' : '未连接'}` }}
            </div>
          </div>
          <div class="device-actions">
            <button
              v-if="row.device.mock"
              class="ghost"
              data-testid="open-mock"
              @click="emit('openMock', row.device)"
            >
              设备调试
            </button>
          </div>
        </div>

        <!-- 有分组元数据（医院机房档案）：按「设备类别 → 逐台」显示数量，展开看单台 -->
        <template v-if="row.groups.length">
          <div class="device-summary">
            <span>{{ `${row.summary.units} 台设备` }}</span>
            <span class="summary-sep">·</span>
            <span :class="{ 'is-bad': row.summary.stale > 0 }">
              运行 {{ row.summary.running }}<template v-if="row.summary.stale > 0">（{{ row.summary.stale }} 台陈旧）</template>
            </span>
            <span class="summary-sep">·</span>
            <span :class="{ 'is-bad': row.summary.faults > 0 || row.summary.stale > 0 }">
              故障 {{ row.summary.faults }}
            </span>
          </div>
          <div class="groups">
            <details v-for="group in row.groups" :key="group.key" class="group-row">
              <summary class="group-summary">
                <span class="group-name">{{ group.label }}</span>
                <span v-if="!isMonitorGroup(group)" class="group-num">{{ group.unitCount }} 台</span>
                <span
                  v-if="group.hasRun"
                  class="group-stat"
                  :class="{ 'is-bad': group.stale > 0 }"
                >
                  运行 {{ group.running }}<template v-if="group.stale > 0">（{{ group.stale }} 台陈旧）</template>
                </span>
                <span
                  v-if="group.hasFault"
                  class="group-stat"
                  :class="{ 'is-bad': group.faults > 0 || group.stale > 0 }"
                >
                  故障 {{ group.faults }}<template v-if="group.stale > 0">（{{ group.stale }} 台陈旧）</template>
                </span>
              </summary>
              <div class="group-units">
                <div v-for="unit in group.units" :key="unit.unit || 'single'" class="unit-row">
                  <span class="unit-name" :title="unit.unit || group.label">{{ unit.label }}</span>
                  <span
                    v-for="role in group.roles"
                    :key="role"
                    class="unit-cell"
                    :class="{ 'is-bad': cellBad(unit.roles[role]) }"
                  >
                    <span class="cell-k">{{ unit.roles[role]?.roleLabel }}</span>
                    <span class="cell-v">{{ cellText(unit.roles[role]) }}</span>
                  </span>
                </div>
              </div>
            </details>
          </div>
        </template>

        <!-- 档案没有分组信息（通用设备 / 旧配置）：保留逐点平铺 -->
        <div v-else>
          <div v-for="point in row.device.points" :key="point.name" class="point">
            <span class="name">{{ point.label }}</span>
            <span class="value">
              {{ `${fmtValue(point.value)}${point.unit ? ` ${point.unit}` : ''}` }}
            </span>
            <span
              class="q"
              :class="[`q-${point.quality || 'unknown'}`, { 'q-none': point.quality === 'good' }]"
            >
              {{ point.quality === 'good' ? '' : point.quality || 'unknown' }}
            </span>
          </div>
        </div>

        <details v-if="row.profile" class="point-table">
          <summary>点表</summary>
          <div class="point-table-meta">
            <span>字序 {{ row.profile.word_order }}</span>
            <span>独占写 {{ row.profile.exclusive_write ? '开' : '关' }}</span>
            <span>{{ row.profile.points.length }} 点</span>
          </div>
          <div class="point-table-scroll">
            <table>
              <thead>
                <tr>
                  <th>点名</th>
                  <th>地址</th>
                  <th>类型</th>
                  <th>缩放</th>
                  <th>量程</th>
                  <th>可写</th>
                  <th title="超过该秒数未刷新即视为陈旧">陈旧s</th>
                  <th title="两次写入的最小间隔">间隔s</th>
                  <th title="急停时是否自动安全置位">急停</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="point in row.profile.points" :key="point.name">
                  <td class="pt-name" :title="`${point.name} · ${point.kind}`">
                    {{ point.label }}
                  </td>
                  <td>{{ point.address }}</td>
                  <td>
                    {{ point.dtype }}<span v-if="point.register_count > 1" class="pt-extra">
                      ×{{ point.register_count }}</span>
                  </td>
                  <td>{{ scaleText(point) }}</td>
                  <td>{{ rangeText(point) }}</td>
                  <td :class="point.writable ? 'pt-on' : 'pt-off'">
                    {{ point.writable ? '是' : '否' }}
                  </td>
                  <td>{{ point.stale_after_s }}</td>
                  <td>{{ point.min_interval_s }}</td>
                  <td :class="point.emergency_stop ? 'pt-on' : 'pt-off'">
                    {{ point.emergency_stop ? '是' : '否' }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
      </div>
    </div>
  </section>
</template>
