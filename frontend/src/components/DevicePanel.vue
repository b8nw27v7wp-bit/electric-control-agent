<script setup lang="ts">
import { computed } from 'vue'
import { fmtValue } from '../format'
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

/** 实时设备与静态点表按 id 对齐；没有档案的设备只显示实时点，不显示点表。 */
const rows = computed(() => {
  const byId = new Map<string, DeviceProfile>()
  for (const profile of props.profiles) byId.set(profile.id, profile)
  // 设备状态模块只展示医院 8 个机房；机房档案缺失时退回全部设备（兼容旧配置/测试）
  const rooms = props.devices.filter((device) => isRoomDevice(device.id))
  const source = rooms.length ? rooms : props.devices
  return source.map((device) => ({
    device,
    profile: byId.get(device.id) ?? null,
  }))
})

function rangeText(point: DevicePointSpec): string {
  if (point.min === null && point.max === null) return '—'
  return `${point.min ?? '—'}..${point.max ?? '—'}`
}

function scaleText(point: DevicePointSpec): string {
  const sign = point.offset < 0 ? '−' : '+'
  return `${point.scale} ${sign}${Math.abs(point.offset)}`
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
              {{ `${row.device.id} · ${row.device.transport} · ${row.device.connected ? '已连接' : '未连接'}` }}
            </div>
          </div>
          <div class="device-actions">
            <button
              v-if="row.device.mock"
              class="ghost"
              data-testid="open-mock"
              @click="emit('openMock', row.device)"
            >
              模拟控制
            </button>
          </div>
        </div>
        <div>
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
