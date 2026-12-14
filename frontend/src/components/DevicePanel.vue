<script setup lang="ts">
import { fmtValue } from '../format'
import type { Device, PollerState } from '../types'

defineProps<{
  devices: Device[]
  poller: PollerState | null
}>()

const emit = defineEmits<{
  openMock: [device: Device]
}>()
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
      <div v-for="device in devices" :key="device.id" class="device">
        <div class="device-head">
          <div>
            <div class="device-title">{{ device.name }}</div>
            <div class="device-meta">
              {{ `${device.id} · ${device.transport} · ${device.connected ? '已连接' : '未连接'}` }}
            </div>
          </div>
          <div class="device-actions">
            <button v-if="device.mock" class="ghost" @click="emit('openMock', device)">
              模拟控制
            </button>
          </div>
        </div>
        <div>
          <div v-for="point in device.points" :key="point.name" class="point">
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
      </div>
    </div>
  </section>
</template>
