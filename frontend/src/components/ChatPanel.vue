<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import type {
  ChatMessage,
  HistorySessionSummary,
  Provider,
  Scenes,
  SqlStatementResult,
  WeatherSnapshotView,
} from '../types'
import {
  formatTemperature,
  weatherHeadline,
  weatherIcon,
  weatherTooltip,
} from '../weather'

const props = defineProps<{
  messages: ChatMessage[]
  emptyMessage: string
  scenes: Scenes
  providers: Provider[]
  provider: string | null
  modelLabel: string
  history: HistorySessionSummary[]
  sessionId: string | null
  busy?: boolean
  /** 对话框右上角天气快照（`/api/weather`）；缺省时不渲染天气徽标。 */
  weather?: WeatherSnapshotView | null
  weatherError?: string | null
  weatherShown?: boolean
}>()

const emit = defineEmits<{
  send: [text: string]
  newSession: []
  runScene: [name: string]
  selectProvider: [name: string]
  openHistory: [sessionId: string]
  renameHistory: [sessionId: string, title: string]
  deleteHistory: [sessionId: string]
  refreshWeather: []
}>()

const weatherTitle = computed(() => {
  const parts: string[] = []
  if (props.weather) parts.push(weatherTooltip(props.weather))
  if (props.weatherError) parts.push(props.weatherError)
  return parts.join(' · ') || '天气加载中'
})

const weatherLabel = computed(() =>
  props.weather
    ? `天气：${weatherHeadline(props.weather)}（${props.weather.location}），点击刷新`
    : props.weatherError || '天气状态',
)

const currentSession = computed(
  () =>
    props.history.find((item) => item.session_id === props.sessionId) ?? null,
)

function selectProvider(event: Event): void {
  if (props.busy) {
    // 受控 select 会停在当前值；请求进行中不允许切换模型。
    ;(event.target as HTMLSelectElement).value = props.provider ?? ''
    return
  }
  emit('selectProvider', (event.target as HTMLSelectElement).value)
}

function roleLabel(role: ChatMessage['role']): string {
  if (role === 'user') return '你'
  if (role === 'error') return '错误'
  if (role === 'sql') return 'SQL'
  return 'switchboard'
}

function historyLabel(item: HistorySessionSummary): string {
  const stamp = new Date(item.updated_at)
  const date = Number.isNaN(stamp.getTime())
    ? ''
    : stamp.toLocaleString('zh-CN', {
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
  const title = item.title || '未命名会话'
  return date ? `${title} · ${date}` : title
}

function selectHistory(event: Event): void {
  const select = event.target as HTMLSelectElement
  const id = select.value
  // 受控 select：先回到当前会话。切换成功由 props.sessionId 驱动更新；
  // 读取失败时 props 不变，若不复原下拉会停在失败项、与实际会话错位。
  select.value = props.sessionId ?? ''
  if (id) emit('openHistory', id)
}

function renameHistory(): void {
  if (!props.sessionId) return
  const current = currentSession.value?.title || ''
  const title = window.prompt('新的会话标题', current)
  if (title === null) return
  if (!title.trim()) return
  emit('renameHistory', props.sessionId, title.trim())
}

function deleteHistory(): void {
  if (!props.sessionId) return
  if (!window.confirm('删除这段对话记录？删除后不可恢复。')) return
  emit('deleteHistory', props.sessionId)
}

function cellText(value: unknown): string {
  if (value === null || value === undefined) return 'NULL'
  return typeof value === 'string' ? value : String(value)
}

const numericCache = new WeakMap<SqlStatementResult, boolean[]>()

/** 整列都是数值（或空）时右对齐并使用等宽数字；按结果块缓存。 */
function numericColumns(block: SqlStatementResult): boolean[] {
  const cached = numericCache.get(block)
  if (cached) return cached
  const flags = block.columns.map((_, index) => {
    let seen = false
    for (const row of block.rows) {
      const value = row[index]
      if (value === null || value === undefined) continue
      if (typeof value !== 'number') return false
      seen = true
    }
    return seen
  })
  numericCache.set(block, flags)
  return flags
}

function blockNote(block: SqlStatementResult): string {
  if (block.kind === 'changes') return `OK · ${block.row_count} 行受影响`
  return `${block.row_count} 行${block.truncated ? '，已截断' : ''}`
}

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
  if (props.busy) return
  if (!draft.value.trim()) return
  emit('send', draft.value)
  draft.value = ''
}
</script>

<template>
  <section class="panel">
    <div class="panel-head">
      <h2>对话</h2>
      <div class="chat-head-controls">
        <div v-if="history.length || sessionId" class="chat-control-group">
          <label v-if="history.length" class="field history-field">
            <span>历史</span>
            <select
              id="history"
              :value="sessionId ?? ''"
              :disabled="busy"
              :title="currentSession ? historyLabel(currentSession) : '选择历史会话'"
              @change="selectHistory"
            >
              <option value="">选择历史会话</option>
              <option
                v-for="item in history"
                :key="item.session_id"
                :value="item.session_id"
              >
                {{ historyLabel(item) }}
              </option>
            </select>
          </label>
          <div v-if="sessionId" class="chat-session-actions">
            <button
              id="rename-session"
              class="ghost"
              title="重命名当前会话"
              :disabled="busy"
              @click="renameHistory"
            >
              重命名
            </button>
            <button
              id="delete-session"
              class="ghost danger"
              title="删除当前会话记录（不可恢复）"
              :disabled="busy"
              @click="deleteHistory"
            >
              删除
            </button>
          </div>
        </div>
        <div class="chat-control-group">
          <label class="field">
            <span>模型</span>
            <select id="provider" :value="provider" :disabled="busy" @change="selectProvider">
              <option v-for="item in providers" :key="item.name" :value="item.name">
                {{ item.name }}
              </option>
            </select>
          </label>
          <span id="model-name" class="muted">{{ modelLabel }}</span>
          <button id="new-session" class="ghost" :disabled="busy" @click="emit('newSession')">
            新会话
          </button>
        </div>
        <button
          v-if="weatherShown !== false && (weather || weatherError)"
          id="weather-chip"
          type="button"
          class="weather-chip"
          :class="{
            bad: Boolean(weatherError) && !weather,
            'weather-stale': Boolean(weatherError) && Boolean(weather),
          }"
          :title="weatherTitle"
          :aria-label="weatherLabel"
          @click="emit('refreshWeather')"
        >
          <span class="weather-icon" aria-hidden="true">{{ weatherIcon(weather) }}</span>
          <template v-if="weather">
            <span id="weather-condition" class="weather-condition">{{ weather.condition }}</span>
            <span id="weather-temp" class="weather-temp">
              {{ formatTemperature(weather.temperature_c) }}℃
            </span>
            <span class="weather-range">
              {{ formatTemperature(weather.today_min_c) }}~{{ formatTemperature(weather.today_max_c) }}℃
            </span>
          </template>
          <span v-else class="weather-missing">天气不可用</span>
        </button>
      </div>
    </div>
    <div id="messages" ref="messageBox" class="messages">
      <div v-if="!messages.length" class="empty">{{ emptyMessage }}</div>
      <div v-for="message in messages" :key="message.id" class="msg" :class="message.role">
        <div class="who">{{ roleLabel(message.role) }}</div>
        <div v-if="message.role === 'sql'" class="sql-result">
          <div class="sql-head">
            <span class="sql-statement">{{ message.text }}</span>
            <span v-if="message.sql" class="sql-elapsed">
              {{ message.sql.elapsedMs }} ms
            </span>
          </div>
          <div v-if="message.sql" class="sql-blocks">
            <div
              v-for="(block, index) in message.sql.blocks"
              :key="index"
              class="sql-block"
            >
              <div v-if="block.kind === 'rows'" class="sql-table-wrap">
                <table class="sql-table">
                  <thead>
                    <tr>
                      <th
                        v-for="(column, c) in block.columns"
                        :key="c"
                        :class="{ numeric: numericColumns(block)[c] }"
                      >
                        {{ column }}
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="(row, r) in block.rows" :key="r">
                      <td
                        v-for="(cell, c) in row"
                        :key="c"
                        :class="{
                          numeric: numericColumns(block)[c],
                          null: cell === null,
                        }"
                      >
                        {{ cellText(cell) }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div class="sql-note">{{ blockNote(block) }}</div>
            </div>
          </div>
        </div>
        <div v-else class="text">{{ message.text }}</div>
      </div>
    </div>
    <div id="scenes" class="scenes">
      <button
        v-for="(scene, name) in scenes"
        :key="name"
        type="button"
        class="scene"
        :disabled="busy"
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
        :disabled="busy"
        :placeholder="busy ? '等待模型回复…' : '例如：冷冻机房供水温度多少 / 把板换调节阀开到 50% / /sql SELECT * FROM chat_sessions'"
      />
      <button type="submit" :disabled="busy">{{ busy ? '等待中…' : '发送' }}</button>
    </form>
  </section>
</template>
