<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, useId } from 'vue'

defineProps<{
  title: string
  okText: string
}>()

const emit = defineEmits<{
  ok: []
  cancel: []
}>()

const titleId = useId()
const card = ref<HTMLElement | null>(null)
const okButton = ref<HTMLButtonElement | null>(null)
let previousFocus: HTMLElement | null = null

function focusable(): HTMLElement[] {
  if (!card.value) return []
  return Array.from(
    card.value.querySelectorAll<HTMLElement>(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ),
  )
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    emit('cancel')
    return
  }
  if (event.key !== 'Tab') return
  const items = focusable()
  if (!items.length) return
  const first = items[0]
  const last = items[items.length - 1]
  const active = document.activeElement as HTMLElement | null
  if (event.shiftKey && (active === first || !card.value?.contains(active))) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && (active === last || !card.value?.contains(active))) {
    event.preventDefault()
    first.focus()
  }
}

onMounted(async () => {
  previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  await nextTick()
  ;(okButton.value ?? focusable()[0])?.focus()
})

onBeforeUnmount(() => {
  previousFocus?.focus?.()
})
</script>

<template>
  <div
    id="modal"
    class="modal"
    role="dialog"
    aria-modal="true"
    :aria-labelledby="titleId"
    @keydown="onKeydown"
  >
    <div ref="card" class="modal-card" tabindex="-1">
      <h3 :id="titleId">{{ title }}</h3>
      <div id="modal-body"><slot /></div>
      <div class="modal-actions">
        <button id="modal-cancel" class="ghost" @click="emit('cancel')">取消</button>
        <button id="modal-ok" ref="okButton" @click="emit('ok')">{{ okText }}</button>
      </div>
    </div>
  </div>
</template>
