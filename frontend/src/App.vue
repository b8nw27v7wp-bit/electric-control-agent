<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AnalyticsSidebar from './components/AnalyticsSidebar.vue'
import AuditPanel from './components/AuditPanel.vue'
import ChatPanel from './components/ChatPanel.vue'
import ConfirmDialog from './components/ConfirmDialog.vue'
import MockDialog from './components/MockDialog.vue'
import SchedulePanel from './components/SchedulePanel.vue'
import SettingsDialog from './components/SettingsDialog.vue'
import TopBar from './components/TopBar.vue'
import { useSchedules } from './composables/useSchedules'
import { useSwitchboard } from './composables/useSwitchboard'
import { useTelemetry } from './composables/useTelemetry'
import { useWeather } from './composables/useWeather'

const {
  provider,
  modelLabel,
  providers,
  scenes,
  devices,
  deviceProfiles,
  poller,
  auditRecords,
  auditEmpty,
  auditInfo,
  messages,
  emptyMessage,
  historySessions,
  sessionId,
  pending,
  confirmVisible,
  mockDevice,
  halted,
  bannerText,
  connectionText,
  connectionState,
  toast,
  token,
  busy,
  updateToken,
  selectProvider,
  reloadModels,
  refreshState,
  runScene,
  confirmPending,
  closeModals,
  openMock,
  sendChat,
  newSession,
  openHistorySession,
  renameHistorySession,
  deleteHistorySession,
  dropSession,
  emergencyStop,
  resume,
  showToast,
  start,
  stop,
} = useSwitchboard()

const {
  samples: telemetrySamples,
  powerSeries,
  energySeries,
  voltageSeries,
  currentSeries,
  latest: latestTelemetry,
  peak: peakPower,
  energyKwh,
  hasPower,
  stop: stopTelemetry,
} = useTelemetry(devices, { restore: true })

const {
  weather,
  error: weatherError,
  visible: weatherVisible,
  refresh: refreshWeather,
  start: startWeather,
  stop: stopWeather,
} = useWeather()

const {
  enabled: schedulesEnabled,
  running: schedulesRunning,
  timezone: scheduleTimezone,
  tasks: scheduleTasks,
  recentRuns: scheduleRecentRuns,
  runsByTask: scheduleRunsByTask,
  runsLoading: scheduleRunsLoading,
  runsError: scheduleRunsError,
  loaded: schedulesLoaded,
  loading: schedulesLoading,
  error: schedulesError,
  busy: schedulesBusy,
  refresh: refreshSchedules,
  start: startSchedules,
  stop: stopSchedules,
  approve: approveScheduleTask,
  cancel: cancelScheduleTask,
  plan: planSchedule,
  loadRuns: loadScheduleRuns,
} = useSchedules()

const settingsOpen = ref(false)

async function onApproveSchedule(taskId: string): Promise<void> {
  const result = await approveScheduleTask(taskId)
  showToast(result.message, !result.ok)
}

async function onCancelSchedule(taskId: string): Promise<void> {
  const result = await cancelScheduleTask(taskId)
  showToast(result.message, !result.ok)
}

async function onPlanSchedule(): Promise<void> {
  const result = await planSchedule()
  showToast(result.message, !result.ok)
}

async function onLoadScheduleRuns(taskId: string): Promise<void> {
  await loadScheduleRuns(taskId)
}

/** 设置保存后：顶栏下拉跟上新配置，并让当前会话失效（后端已丢弃它）。 */
function onSettingsChanged(): void {
  void reloadModels()
  dropSession()
}

/** 更新访问 token 后立即重连事件流并刷新依赖鉴权的数据。 */
function onTokenChanged(value: string): void {
  updateToken(value)
  void reloadModels()
  void refreshState()
  void refreshWeather()
  void refreshSchedules()
}

// 急停/复位会改变任务授权状态（needs_reapproval），切换后立即重拉任务列表。
watch(halted, () => {
  void refreshSchedules()
})

onMounted(() => {
  void start()
  void startWeather()
  void startSchedules()
})
onBeforeUnmount(() => {
  stopSchedules()
  stopWeather()
  stopTelemetry()
  stop()
})
</script>

<template>
  <TopBar
    :connection-text="connectionText"
    :connection-state="connectionState"
    :halted="halted"
    @open-settings="settingsOpen = true"
    @estop="emergencyStop"
    @resume="resume"
  />

  <div id="banner" class="banner" :class="{ hidden: !bannerText }">{{ bannerText }}</div>

  <main class="layout">
    <div class="main-column">
      <ChatPanel
        :messages="messages"
        :empty-message="emptyMessage"
        :scenes="scenes"
        :providers="providers"
        :provider="provider"
        :model-label="modelLabel"
        :history="historySessions"
        :session-id="sessionId"
        :busy="busy"
        :weather="weather"
        :weather-error="weatherError"
        :weather-shown="weatherVisible"
        @send="sendChat"
        @new-session="newSession"
        @run-scene="runScene"
        @select-provider="selectProvider"
        @open-history="openHistorySession"
        @rename-history="renameHistorySession"
        @delete-history="deleteHistorySession"
        @refresh-weather="refreshWeather"
      />
      <SchedulePanel
        :enabled="schedulesEnabled"
        :running="schedulesRunning"
        :timezone="scheduleTimezone"
        :tasks="scheduleTasks"
        :recent-runs="scheduleRecentRuns"
        :runs-by-task="scheduleRunsByTask"
        :runs-loading="scheduleRunsLoading"
        :runs-error="scheduleRunsError"
        :loaded="schedulesLoaded"
        :loading="schedulesLoading"
        :error="schedulesError"
        :busy="schedulesBusy"
        :halted="halted"
        @refresh="refreshSchedules"
        @approve="onApproveSchedule"
        @cancel="onCancelSchedule"
        @plan="onPlanSchedule"
        @load-runs="onLoadScheduleRuns"
      />
      <AuditPanel :records="auditRecords" :empty="auditEmpty" :info="auditInfo" />
    </div>
    <AnalyticsSidebar
      :devices="devices"
      :profiles="deviceProfiles"
      :poller="poller"
      :samples="telemetrySamples"
      :power-series="powerSeries"
      :energy-series="energySeries"
      :voltage-series="voltageSeries"
      :current-series="currentSeries"
      :latest-power="latestTelemetry?.powerKw ?? null"
      :peak="peakPower"
      :energy-kwh="energyKwh"
      :has-power="hasPower"
      @open-mock="openMock"
    />
  </main>

  <ConfirmDialog
    v-if="confirmVisible"
    :pending="pending"
    @confirm="confirmPending"
    @cancel="closeModals"
  />
  <MockDialog
    v-if="mockDevice && !confirmVisible"
    :device="mockDevice"
    @close="closeModals"
    @refresh="refreshState"
    @toast="showToast"
  />
  <SettingsDialog
    v-if="settingsOpen"
    :auth-token="token"
    @close="settingsOpen = false"
    @changed="onSettingsChanged"
    @toast="showToast"
    @update-token="onTokenChanged"
  />

  <div id="toast" class="toast" :class="{ bad: toast.bad, hidden: !toast.visible }">
    {{ toast.text }}
  </div>
</template>
