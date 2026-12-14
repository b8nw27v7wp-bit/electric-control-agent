<script setup lang="ts">
defineProps<{
  connectionText: string
  connectionState: 'idle' | 'ok' | 'bad'
  halted: boolean
}>()

const emit = defineEmits<{
  openSettings: []
  estop: []
  resume: []
}>()
</script>

<template>
  <header class="topbar">
    <div class="brand">
      <span class="mark"></span>
      <h1>switchboard</h1>
      <span class="sub">电控智能体</span>
    </div>
    <div class="controls">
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
