<script setup lang="ts">
import { computed } from 'vue'
import {
  approvalClass,
  approvalLabel,
  approveConfirmText,
  approveLabel,
  canApprove,
  canCancel,
  cancelConfirmText,
  formatActionArgs,
  formatDateTime,
  runStatusClass,
  runStatusLabel,
  scheduleWhen,
  skillLabel,
} from '../schedules'
import type { ScheduleRun, ScheduleTask } from '../types'

const props = defineProps<{
  enabled: boolean
  running: boolean
  timezone: string
  tasks: ScheduleTask[]
  recentRuns?: ScheduleRun[]
  runsByTask: Record<string, ScheduleRun[]>
  runsLoading: Record<string, boolean>
  runsError: Record<string, string>
  loaded: boolean
  loading?: boolean
  error?: string | null
  busy?: boolean
  halted?: boolean
}>()

const emit = defineEmits<{
  refresh: []
  approve: [taskId: string]
  cancel: [taskId: string]
  plan: []
  loadRuns: [taskId: string]
}>()

const pendingCount = computed(
  () =>
    props.tasks.filter(
      (task) => task.approval_status === 'pending_approval' || task.approval_status === 'needs_reapproval',
    ).length,
)

const summary = computed(() => {
  if (!props.loaded) return ''
  if (!props.enabled) return '定时任务未启用'
  const parts = [`${props.tasks.length} 个任务`]
  if (pendingCount.value) parts.push(`${pendingCount.value} 个待批准`)
  if (props.timezone) parts.push(`时区 ${props.timezone}`)
  return parts.join(' · ')
})

const runnerChip = computed(() => {
  if (!props.loaded) {
    if (props.error) return { text: '读取失败', className: 'chip-bad' }
    if (props.loading) return { text: '读取中', className: '' }
    return { text: '未加载', className: '' }
  }
  if (!props.enabled) return { text: '未启用', className: '' }
  if (!props.running) return { text: '调度器未运行', className: 'chip-warn' }
  return { text: '调度器运行中', className: 'chip-ok' }
})

function actionArgs(task: ScheduleTask): string {
  return formatActionArgs(task.action_args)
}

/** 任务因坏 cron/坏时区/计算失败被停用，但批准状态本身仍看起来有效。 */
function taskIsDisabled(task: ScheduleTask): boolean {
  return (
    !task.enabled &&
    (task.approval_status === 'pending_approval' ||
      task.approval_status === 'approved' ||
      task.approval_status === 'needs_reapproval')
  )
}

function approvalInfo(task: ScheduleTask): string {
  const bits: string[] = []
  // 只有当前授权仍有效（approved）才展示批准人与授权到期；needs_reapproval
  // 的旧批准已因急停/策略变化失效，继续展示会误导操作员。
  if (task.approval_status === 'approved') {
    if (task.approved_by) bits.push(`批准人 ${task.approved_by}`)
    if (task.approval_expires_at) {
      bits.push(`授权至 ${formatDateTime(task.approval_expires_at, task.timezone)}`)
    }
  }
  if (task.expires_at) {
    bits.push(`任务到期 ${formatDateTime(task.expires_at, task.timezone)}`)
  }
  return bits.join(' · ')
}

function approveHint(task: ScheduleTask): string {
  if (props.halted) return '急停闩锁生效中，不能批准定时任务'
  if (task.approval_status === 'approved') return '重新批准并刷新授权有效期与下次执行时间'
  if (task.approval_status === 'needs_reapproval') return '急停或策略变更后需要重新批准'
  if (task.approval_status === 'expired') return '授权或任务过期后重新批准'
  return '批准后到点无人值守执行（仍走策略、互锁、回读与审计）'
}

function askApprove(task: ScheduleTask): void {
  if (props.busy || props.halted) return
  if (!window.confirm(approveConfirmText(task))) return
  emit('approve', task.id)
}

function askCancel(task: ScheduleTask): void {
  if (props.busy) return
  if (!window.confirm(cancelConfirmText(task))) return
  emit('cancel', task.id)
}

function onToggle(task: ScheduleTask, event: Event): void {
  const details = event.target as HTMLDetailsElement | null
  if (details?.open) emit('loadRuns', task.id)
}

function runsOf(task: ScheduleTask): ScheduleRun[] {
  return props.runsByTask[task.id] ?? []
}

function taskName(taskId: string): string {
  return props.tasks.find((task) => task.id === taskId)?.name ?? taskId
}

function taskTimezone(taskId: string): string {
  return props.tasks.find((task) => task.id === taskId)?.timezone || props.timezone
}

function runTitle(run: ScheduleRun, timezone: string): string {
  const started = formatDateTime(run.started_at, timezone, true)
  const finished = run.finished_at ? formatDateTime(run.finished_at, timezone, true) : '未结束'
  return `计划 ${formatDateTime(run.scheduled_for, timezone, true)} · 开始 ${started} · 结束 ${finished}`
}
</script>

<template>
  <section id="schedules" class="panel schedule-panel">
    <div class="panel-head">
      <h2>定时任务</h2>
      <div class="schedule-head-controls">
        <span v-if="summary" class="muted schedule-summary">{{ summary }}</span>
        <span class="chip schedule-runner" :class="runnerChip.className">{{ runnerChip.text }}</span>
        <button
          id="schedule-refresh"
          class="ghost"
          :disabled="loading"
          title="立即刷新定时任务列表"
          @click="emit('refresh')"
        >
          刷新
        </button>
        <button
          v-if="enabled"
          id="schedule-plan"
          class="ghost"
          :disabled="busy"
          title="按 weather.yaml 的 auto_plan 幂等创建待批准的天气调温任务（不会自动批准）"
          @click="emit('plan')"
        >
          规划天气任务
        </button>
      </div>
    </div>

    <div v-if="error" class="schedule-notice is-bad" role="alert">{{ error }}</div>
    <div v-if="loaded && !enabled" class="schedule-empty">
      定时任务未启用（检查 runtime.yaml 的 scheduler.enabled）。
    </div>
    <div v-else-if="loaded && !running" class="schedule-notice is-warn">
      调度器未运行：到点任务不会执行，请确认 switchboard serve 的调度器已启动。
    </div>

    <div v-if="!loaded && loading" class="schedule-empty">读取定时任务中…</div>
    <div v-else-if="loaded && enabled && !tasks.length" class="schedule-empty">
      还没有定时任务。可在对话中让 Agent 创建，或点击「规划天气任务」。
    </div>

    <div v-if="tasks.length" class="schedule-list">
      <article
        v-for="task in tasks"
        :key="task.id"
        class="schedule-row"
        :data-task-id="task.id"
      >
        <div class="schedule-main">
          <div class="schedule-title">
            <span class="schedule-name" :title="task.id">{{ task.name }}</span>
            <span class="chip schedule-status" :class="approvalClass(task.approval_status)">
              {{ approvalLabel(task.approval_status) }}
            </span>
            <span
              v-if="taskIsDisabled(task)"
              class="chip schedule-disabled"
              title="任务已停用：不会到点执行；重新批准可启用（需计划有效）"
            >
              已停用
            </span>
          </div>

          <div class="schedule-meta">
            <span class="schedule-action" :title="`Skill: ${task.action_skill}`">
              {{ skillLabel(task.action_skill) }}
            </span>
            <span v-if="actionArgs(task)" class="schedule-args" :title="actionArgs(task)">
              {{ actionArgs(task) }}
            </span>
            <span class="sep">·</span>
            <span class="schedule-when" :title="task.cron ?? task.run_at ?? ''">
              {{ scheduleWhen(task) }}
            </span>
            <span class="sep">·</span>
            <span>{{ task.timezone }}</span>
          </div>

          <div class="schedule-meta">
            <span>
              下次执行：
              <span class="schedule-time">
                {{ task.next_run_at ? formatDateTime(task.next_run_at, task.timezone) : '—' }}
              </span>
            </span>
            <span class="sep">·</span>
            <span>
              最近：
              <template v-if="task.last_run_at">
                <span class="schedule-time">
                  {{ formatDateTime(task.last_run_at, task.timezone) }}
                </span>
                <span
                  v-if="task.last_status"
                  class="schedule-last"
                  :class="runStatusClass(task.last_status)"
                >
                  {{ runStatusLabel(task.last_status) }}
                </span>
              </template>
              <template v-else>未执行</template>
            </span>
          </div>

          <div v-if="task.last_detail" class="schedule-detail" :title="task.last_detail">
            {{ task.last_detail }}
          </div>
          <div v-if="approvalInfo(task)" class="schedule-meta schedule-approval">
            {{ approvalInfo(task) }}
          </div>

          <details class="schedule-runs" @toggle="onToggle(task, $event)">
            <summary>执行记录</summary>
            <div v-if="runsLoading[task.id]" class="schedule-runs-note">读取中…</div>
            <div v-else-if="runsError[task.id]" class="schedule-runs-note is-bad">
              {{ runsError[task.id] }}
            </div>
            <div v-else-if="!runsOf(task).length" class="schedule-runs-note">暂无执行记录</div>
            <div v-else class="schedule-run-list">
              <div
                v-for="run in runsOf(task)"
                :key="run.id"
                class="schedule-run"
                :title="runTitle(run, task.timezone)"
              >
                <span class="schedule-run-status" :class="runStatusClass(run.status)">
                  {{ runStatusLabel(run.status) }}
                </span>
                <span class="schedule-time schedule-run-time">
                  {{ formatDateTime(run.scheduled_for, task.timezone, true) }}
                </span>
                <span class="schedule-run-detail" :title="run.detail || undefined">
                  {{ run.detail || '—' }}
                </span>
              </div>
            </div>
          </details>
        </div>

        <div class="schedule-actions">
          <button
            v-if="canApprove(task)"
            class="ghost schedule-approve"
            :disabled="busy || halted"
            :title="approveHint(task)"
            @click="askApprove(task)"
          >
            {{ approveLabel(task.approval_status) }}
          </button>
          <button
            v-if="canCancel(task)"
            class="ghost danger schedule-cancel"
            :disabled="busy"
            title="取消任务并作废无人值守授权（不可恢复）"
            @click="askCancel(task)"
          >
            取消
          </button>
        </div>
      </article>
    </div>

    <details v-if="loaded && recentRuns?.length" class="schedule-recent">
      <summary>最近执行（{{ recentRuns.length }}）</summary>
      <div class="schedule-run-list">
        <div
          v-for="run in recentRuns"
          :key="run.id"
          class="schedule-run schedule-recent-run"
          :title="runTitle(run, taskTimezone(run.task_id))"
        >
          <span class="schedule-run-status" :class="runStatusClass(run.status)">
            {{ runStatusLabel(run.status) }}
          </span>
          <span class="schedule-time schedule-run-time">
            {{ formatDateTime(run.scheduled_for, taskTimezone(run.task_id), true) }}
          </span>
          <span class="schedule-run-task" :title="run.task_id">{{ taskName(run.task_id) }}</span>
          <span class="schedule-run-detail" :title="run.detail || undefined">
            {{ run.detail || '—' }}
          </span>
        </div>
      </div>
    </details>
  </section>
</template>
