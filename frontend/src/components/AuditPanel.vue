<script setup lang="ts">
import { fmtValue } from '../format'
import type { AuditRecord } from '../types'

defineProps<{
  records: AuditRecord[]
  empty: boolean
  info: string
}>()

function isEvent(record: AuditRecord): boolean {
  return record.kind === 'event'
}

function what(record: AuditRecord): string {
  if (isEvent(record)) return record.event || 'event'
  return `${record.device}.${record.point} ${fmtValue(record.requested)}`
}

/** 把 `event_data` 压成一行 `key=value` 摘要，跳过空值。 */
function eventSummary(data: Record<string, unknown> | null | undefined): string {
  if (!data) return ''
  return Object.entries(data)
    .filter(([, value]) => value !== null && value !== undefined && value !== '')
    .map(([key, value]) => `${key}=${typeof value === 'object' ? JSON.stringify(value) : String(value)}`)
    .join(' · ')
}

function reason(record: AuditRecord): string {
  if (isEvent(record)) {
    const bits: string[] = []
    if (record.detail) bits.push(record.detail)
    const data = eventSummary(record.event_data)
    if (data) bits.push(data)
    return bits.join(' · ')
  }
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
        <div
          v-for="(record, index) in records"
          :key="`${record.ts}-${index}`"
          class="audit-row"
          :class="{ 'audit-event': isEvent(record) }"
        >
          <span class="t">{{ time(record.ts) }}</span>
          <span class="what">{{ what(record) }}</span>
          <span class="why">{{ reason(record) }}</span>
          <span :class="[`status-${record.status}`, { 'status-event': isEvent(record) }]">
            {{ record.status }}
          </span>
        </div>
      </template>
    </div>
  </section>
</template>
