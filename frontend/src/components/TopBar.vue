<script setup lang="ts">
import type { Provider } from '../types'

defineProps<{
  providers: Provider[]
  provider: string | null
  modelLabel: string
  token: string
  connectionText: string
  connectionState: 'idle' | 'ok' | 'bad'
  halted: boolean
}>()

const emit = defineEmits<{
  selectProvider: [name: string]
  updateToken: [value: string]
  openSettings: []
  estop: []
  resume: []
}>()

function selectProvider(event: Event): void {
  emit('selectProvider', (event.target as HTMLSelectElement).value)
}

function updateToken(event: Event): void {
  emit('updateToken', (event.target as HTMLInputElement).value)
}
</script>

<template>
  <header class="topbar">
    <div class="brand">
      <span class="mark"></span>
      <h1>switchboard</h1>
      <span class="sub">电控智能体 harness</span>
    </div>
    <div class="controls">
      <label class="field">
        <span>模型</span>
        <select id="provider" :value="provider" @change="selectProvider">
          <option v-for="item in providers" :key="item.name" :value="item.name">
            {{ item.name }}
          </option>
        </select>
      </label>
      <span id="model-name" class="muted">{{ modelLabel }}</span>
      <label class="field">
        <span>Token</span>
        <input
          id="token"
          type="password"
          placeholder="本机无需"
          autocomplete="off"
          :value="token"
          @input="updateToken"
        />
      </label>
      <span id="conn" class="chip" :class="`chip-${connectionState}`">{{ connectionText }}</span>
      <button
        id="open-settings"
        class="ghost"
        title="模型厂商、密钥与兼容能力"
        @click="emit('openSettings')"
      >
        设置
      </button>
      <button
        v-if="halted"
        id="resume"
        class="ghost"
        title="现场确认安全后恢复普通写入"
        @click="emit('resume')"
      >
        复位
      </button>
      <button id="estop" class="estop" title="断开全部可写输出" @click="emit('estop')">
        急停
      </button>
    </div>
  </header>
</template>
