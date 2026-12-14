<script setup lang="ts">
import { fmtValue } from '../format'
import type { AuditRecord } from '../types'

defineProps<{
  records: AuditRecord[]
  empty: boolean
  info: string
}>()

function reason(record: AuditRecord): string {
  const bits: string[] = []
  if (record.rule_id) bits.push(record.rule_id)
  const decisionReason = record.decision_reason || record.reason
  if (decisionReason) bits.push(decisionReason)
  if (record.detail) bits.push(record.detail)
  return bits.join(' · ')
}

function time(ts: string): string {
  return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false })
}
</script>

<template>
  <section class="panel audit-panel">
    <div class="panel-head">
      <h2>审计</h2>
      <span id="audit-info" class="muted">{{ info }}</span>
    </div>
    <div id="audit" class="audit-list" :class="{ muted: empty }">
      <template v-if="empty">暂无记录</template>
      <template v-else>
        <div v-for="(record, index) in records" :key="`${record.ts}-${index}`" class="audit-row">
          <span class="t">{{ time(record.ts) }}</span>
          <span class="what">
            {{ `${record.device}.${record.point} ${fmtValue(record.requested)}` }}
          </span>
          <span class="why">{{ reason(record) }}</span>
          <span :class="`status-${record.status}`">{{ record.status }}</span>
        </div>
      </template>
    </div>
  </section>
</template>
