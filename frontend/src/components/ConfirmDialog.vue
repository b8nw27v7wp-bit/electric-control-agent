<script setup lang="ts">
import { fmtValue } from '../format'
import type { PendingConfirmation } from '../types'
import ModalDialog from './ModalDialog.vue'

defineProps<{
  pending: PendingConfirmation[]
}>()

const emit = defineEmits<{
  confirm: []
  cancel: []
}>()
</script>

<template>
  <ModalDialog title="需要二次确认" ok-text="确认执行" @ok="emit('confirm')" @cancel="emit('cancel')">
    <p>以下操作需要人工确认。确认前请核对点位和目标值：</p>
    <ul>
      <li v-for="item in pending" :key="item.token">
        {{ `${item.device}.${item.point} → ${fmtValue(item.requested)}（${item.reason || item.rule_id || '策略要求'}）` }}
      </li>
    </ul>
  </ModalDialog>
</template>
