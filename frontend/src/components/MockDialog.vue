<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from '../api'
import { parseMockSeedValue } from '../mockForm'
import type { Device, MockState } from '../types'
import ModalDialog from './ModalDialog.vue'

const props = defineProps<{
  device: Device
}>()

const emit = defineEmits<{
  close: []
  refresh: []
  toast: [text: string, bad?: boolean]
}>()

const status = ref('读取中…')
const valueInput = ref('')
const selectedPoint = ref(props.device.points.find((point) => point.writable)?.name || '')
const writable = computed(() => props.device.points.filter((point) => point.writable))

async function refreshMock(): Promise<void> {
  try {
    const data = await api<MockState>(`/api/mock/${props.device.id}`)
    const parts = [
      data.offline ? '离线' : '在线',
      data.fail_next_write ? '下一次回读不变' : null,
      data.exception_code ? `异常码 ${data.exception_code}` : null,
      `${data.writes} 次写入`,
    ].filter(Boolean)
    status.value = parts.join(' · ')
  } catch (error) {
    status.value = (error as Error).message
  }
}

const seedError = ref('')

async function seed(): Promise<void> {
  const point = writable.value.find((item) => item.name === selectedPoint.value)
  if (!point) return
  const parsed = parseMockSeedValue(point.kind, valueInput.value)
  if (!parsed.ok) {
    seedError.value = parsed.error
    emit('toast', parsed.error, true)
    return
  }
  seedError.value = ''
  try {
    await api('/api/mock/seed', {
      method: 'POST',
      body: JSON.stringify({ device: props.device.id, point: point.name, value: parsed.value }),
    })
    emit('toast', '初值已写入')
    emit('refresh')
  } catch (error) {
    emit('toast', (error as Error).message, true)
  }
}

async function toggleOffline(): Promise<void> {
  try {
    const current = await api<MockState>(`/api/mock/${props.device.id}`)
    await api('/api/mock/fault', {
      method: 'POST',
      body: JSON.stringify({
        device: props.device.id,
        mode: 'offline',
        enabled: !current.offline,
      }),
    })
    emit('toast', current.offline ? '设备已恢复' : '设备已标为离线')
    await refreshMock()
    emit('refresh')
  } catch (error) {
    emit('toast', `切换离线失败：${(error as Error).message}`, true)
  }
}

async function failNextWrite(): Promise<void> {
  try {
    await api('/api/mock/fault', {
      method: 'POST',
      body: JSON.stringify({
        device: props.device.id,
        mode: 'fail_next_write',
        enabled: true,
      }),
    })
    emit('toast', '下一次写入会成功但回读不变')
    await refreshMock()
  } catch (error) {
    emit('toast', `设置失败：${(error as Error).message}`, true)
  }
}

async function toggleException(): Promise<void> {
  try {
    const current = await api<MockState>(`/api/mock/${props.device.id}`)
    await api('/api/mock/fault', {
      method: 'POST',
      body: JSON.stringify({
        device: props.device.id,
        mode: 'exception_code',
        enabled: current.exception_code === null,
        code: 2,
      }),
    })
    emit('toast', current.exception_code === null ? '已注入异常码 2' : '异常码已清除')
    await refreshMock()
    emit('refresh')
  } catch (error) {
    emit('toast', `切换异常码失败：${(error as Error).message}`, true)
  }
}

onMounted(() => {
  void refreshMock()
})
</script>

<template>
  <ModalDialog
    :title="`设备调试 · ${device.name}`"
    ok-text="关闭"
    @ok="emit('close')"
    @cancel="emit('close')"
  >
    <p class="muted">{{ status }}</p>
    <div class="form-row">
      <label>点位</label>
      <select v-model="selectedPoint">
        <option v-for="point in writable" :key="point.name" :value="point.name">
          {{ `${point.label}（${point.kind}）` }}
        </option>
      </select>
    </div>
    <div class="form-row">
      <label>值</label>
      <input v-model="valueInput" placeholder="true/false 或数字" @input="seedError = ''" />
    </div>
    <p v-if="seedError" class="settings-error">{{ seedError }}</p>
    <button type="button" @click="seed">写入初值</button>
    <div class="faults">
      <button type="button" class="ghost" @click="toggleOffline">切换离线</button>
      <button type="button" class="ghost" @click="failNextWrite">下一次写回读不变</button>
      <button type="button" class="ghost" @click="toggleException">切换从站异常码</button>
    </div>
  </ModalDialog>
</template>
