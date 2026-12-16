<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import AnalyticsSidebar from './components/AnalyticsSidebar.vue'
import AuditPanel from './components/AuditPanel.vue'
import ChatPanel from './components/ChatPanel.vue'
import ConfirmDialog from './components/ConfirmDialog.vue'
import MockDialog from './components/MockDialog.vue'
import SettingsDialog from './components/SettingsDialog.vue'
import TopBar from './components/TopBar.vue'
import { useSwitchboard } from './composables/useSwitchboard'
import { useTelemetry } from './composables/useTelemetry'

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
  chatBusy,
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
} = useTelemetry(devices, { restore: true })

const settingsOpen = ref(false)

/** 设置保存后：顶栏下拉跟上新配置，并让当前会话失效（后端已丢弃它）。 */
function onSettingsChanged(): void {
  void reloadModels()
  dropSession()
}

onMounted(() => {
  void start()
})
onBeforeUnmount(stop)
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
        :busy="chatBusy"
        @send="sendChat"
        @new-session="newSession"
        @run-scene="runScene"
        @select-provider="selectProvider"
        @open-history="openHistorySession"
        @rename-history="renameHistorySession"
        @delete-history="deleteHistorySession"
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
    @close="settingsOpen = false"
    @changed="onSettingsChanged"
    @toast="showToast"
  />

  <div id="toast" class="toast" :class="{ bad: toast.bad, hidden: !toast.visible }">
    {{ toast.text }}
  </div>
</template>
