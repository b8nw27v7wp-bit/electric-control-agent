<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import type { ChatMessage, Scenes } from '../types'

const props = defineProps<{
  messages: ChatMessage[]
  emptyMessage: string
  scenes: Scenes
}>()

const emit = defineEmits<{
  send: [text: string]
  newSession: []
  runScene: [name: string]
}>()

const draft = ref('')
const messageBox = ref<HTMLElement | null>(null)

watch(
  () => props.messages.length,
  async () => {
    await nextTick()
    if (messageBox.value) messageBox.value.scrollTop = messageBox.value.scrollHeight
  },
)

function submit(): void {
  if (!draft.value.trim()) return
  emit('send', draft.value)
  draft.value = ''
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h2>对话</h2>
      <button id="new-session" class="ghost" @click="emit('newSession')">新会话</button>
    </div>
    <div id="messages" ref="messageBox" class="messages">
      <div v-if="!messages.length" class="empty">{{ emptyMessage }}</div>
      <div v-for="message in messages" :key="message.id" class="msg" :class="message.role">
        <div class="who">
          {{ message.role === 'user' ? '你' : message.role === 'error' ? '错误' : 'switchboard' }}
        </div>
        <div class="text">{{ message.text }}</div>
      </div>
    </div>
    <div id="scenes" class="scenes">
      <button
        v-for="(scene, name) in scenes"
        :key="name"
        type="button"
        class="scene"
        :title="scene.description || name"
        @click="emit('runScene', String(name))"
      >
        {{ scene.label }}
      </button>
    </div>
    <form id="chat-form" class="composer" @submit.prevent="submit">
      <input
        id="chat-input"
        v-model="draft"
        autocomplete="off"
        placeholder="例如：把客厅灯打开 / 主灯调到 60%"
      />
      <button type="submit">发送</button>
    </form>
  </section>
</template>
