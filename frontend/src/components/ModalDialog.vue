<script setup lang="ts">
defineProps<{
  title: string
  okText: string
}>()

const emit = defineEmits<{
  ok: []
  cancel: []
}>()
</script>

<template>
  <div id="modal" class="modal" role="dialog" aria-modal="true">
    <div class="modal-card">
      <h3 id="modal-title">{{ title }}</h3>
      <div id="modal-body"><slot /></div>
      <div class="modal-actions">
        <button id="modal-cancel" class="ghost" @click="emit('cancel')">取消</button>
        <button id="modal-ok" @click="emit('ok')">{{ okText }}</button>
      </div>
    </div>
  </div>
</template>
