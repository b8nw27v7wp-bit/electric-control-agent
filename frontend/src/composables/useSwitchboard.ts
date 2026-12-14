import { computed, ref } from 'vue'
import { api, fetchEventStream, setApiToken } from '../api'
import { applyReading, applySnapshot, parseSseFrame } from '../events'
import type {
  AuditRecord,
  AuditResponse,
  ChatMessage,
  ChatResponse,
  Device,
  DeviceProfile,
  DevicesResponse,
  EstopResponse,
  ModelsResponse,
  PendingConfirmation,
  PollerState,
  Provider,
  ReadingEvent,
  SceneRunResponse,
  Scenes,
  StateResponse,
  ToastState,
} from '../types'

/** 没有 SSE 时的状态轮询周期（毫秒）。 */
export const STATE_POLL_MS = 1000
/**
 * SSE 正常时的低频对账周期（毫秒）。只读影子状态，不产生总线访问；
 * 用于刷新 `quality`/`halted`/`audit_degraded`/`poller` 这些 SSE 不推的字段。
 */
export const SSE_RECONCILE_MS = 5000
/** SSE 断开后的重连退避上限（毫秒）。 */
const EVENT_RETRY_MAX_MS = 30000

export function useSwitchboard() {
  const sessionId = ref<string | null>(null)
  const provider = ref<string | null>(null)
  const model = ref<string | null>(null)
  const providers = ref<Provider[]>([])
  const scenes = ref<Scenes>({})
  const devices = ref<Device[]>([])
  const deviceProfiles = ref<DeviceProfile[]>([])
  const poller = ref<PollerState | null>(null)
  const auditRecords = ref<AuditRecord[]>([])
  const auditEmpty = ref(false)
  const auditInfo = ref('')
  const messages = ref<ChatMessage[]>([])
  const emptyMessage = ref('输入一句话，或点下面的场景按钮。')
  const pending = ref<PendingConfirmation[]>([])
  const confirmVisible = ref(false)
  const mockDevice = ref<Device | null>(null)
  const halted = ref(false)
  const bannerText = ref('')
  const connectionText = ref('连接中')
  const connectionState = ref<'idle' | 'ok' | 'bad'>('idle')
  const token = ref(localStorage.getItem('switchboard.token') || '')
  const toast = ref<ToastState>({ text: '', bad: false, visible: false })

  let messageId = 0
  let stateBusy = false
  let stateTimer: number | undefined
  let auditTimer: number | undefined
  let toastTimer: number | undefined
  let running = false
  let eventController: AbortController | null = null
  let eventRetry: number | undefined
  /** 下一次 SSE 重连的等待时长；连上后复位，避免一直高频重试。 */
  let eventRetryDelayMs = 3000

  setApiToken(token.value)

  const modelLabel = computed(() => {
    const picked = providers.value.find((item) => item.name === provider.value)
    const key = picked ? (picked.key_set ? '' : '（未设置 key）') : ''
    return model.value ? `${model.value}${key}` : ''
  })

  function addMessage(role: ChatMessage['role'], text: string): void {
    messages.value.push({ id: ++messageId, role, text })
  }

  function showToast(text: string, bad = false): void {
    toast.value = { text, bad, visible: true }
    if (toastTimer !== undefined) window.clearTimeout(toastTimer)
    toastTimer = window.setTimeout(() => {
      toast.value.visible = false
    }, 2600)
  }

  function setConnection(text: string, state: 'idle' | 'ok' | 'bad'): void {
    connectionText.value = text
    connectionState.value = state
  }

  async function loadModels(): Promise<void> {
    const data = await api<ModelsResponse>('/api/models')
    providers.value = data.providers
    const first =
      providers.value.find((item) => item.name === data.default) || providers.value[0]
    if (first) {
      provider.value = first.name
      model.value = first.model
    }
  }

  function selectProvider(name: string): void {
    const picked = providers.value.find((item) => item.name === name)
    provider.value = name
    model.value = picked ? picked.model : null
    sessionId.value = null
    addMessage('assistant', `已切换到 ${provider.value}/${model.value}，下一条消息会新开会话。`)
  }

  async function refreshState(): Promise<void> {
    if (stateBusy) return
    stateBusy = true
    try {
      const data = await api<StateResponse>('/api/state')
      setConnection('已连接', 'ok')
      devices.value = data.devices
      poller.value = data.poller
      halted.value = Boolean(data.halted)
      bannerText.value = data.audit_degraded
        ? `审计降级：${data.audit_error || '落盘端未接受记录'}（操作仍会执行）`
        : ''
    } catch (error) {
      setConnection('连接失败', 'bad')
      bannerText.value = `无法读取状态：${(error as Error).message}`
    } finally {
      stateBusy = false
    }
  }

  async function refreshAudit(): Promise<void> {
    try {
      const data = await api<AuditResponse>('/api/audit?limit=30')
      auditRecords.value = [...data.records].reverse()
      auditEmpty.value = auditRecords.value.length === 0
      if (auditRecords.value.length) {
        auditInfo.value = `${auditRecords.value.length} 条 · 最新在上`
      }
    } catch (error) {
      auditInfo.value = `读取失败：${(error as Error).message}`
    }
  }

  function stopPolling(): void {
    if (stateTimer === undefined) return
    window.clearInterval(stateTimer)
    stateTimer = undefined
  }

  /**
   * 启动/调整状态轮询周期。
   *
   * `/api/state` 只读影子状态（不碰总线），所以 SSE 正常时也要保留一个低频
   * 对账：`quality`（含真实陈旧）、`halted`、`audit_degraded`、`poller` 只有
   * `/api/state` 会带，SSE 只推读数。前端**不能**用本地时钟自己判 stale——
   * 值不变的点不会收到事件，那样会把健康点误报成陈旧。
   */
  function startPolling(intervalMs: number = STATE_POLL_MS): void {
    if (!running) return
    stopPolling()
    stateTimer = window.setInterval(refreshState, intervalMs)
  }

  /** 处理一个完整的 SSE 帧；`hello`/心跳/坏 JSON 一律忽略。 */
  function handleEventBlock(block: string): void {
    const frame = parseSseFrame(block)
    if (!frame) return
    let payload: unknown
    try {
      payload = JSON.parse(frame.data)
    } catch {
      return
    }
    if (!payload || typeof payload !== 'object') return
    if (frame.event === 'snapshot') {
      const readings = (payload as { readings?: unknown }).readings
      if (Array.isArray(readings)) {
        devices.value = applySnapshot(devices.value, readings as ReadingEvent[])
      }
    } else if (frame.event === 'state') {
      devices.value = applyReading(devices.value, payload as ReadingEvent)
    }
  }

  /**
   * 订阅 `/api/events`。成功时把 1s 轮询降为低频对账；失败或流结束时恢复
   * 1s 轮询，并按指数退避重连（3s → 6s → … 上限 30s，连上后复位）。
   * 失败不改连接文案（轮询仍是权威兜底）。
   */
  async function connectEvents(): Promise<void> {
    if (!running || eventController) return
    const controller = new AbortController()
    eventController = controller
    try {
      const response = await fetchEventStream('/api/events', controller.signal)
      if (!response.ok || !response.body) {
        throw new Error(`HTTP ${response.status}`)
      }
      // SSE 只推读数变化；quality/halted/audit 等字段仍由 /api/state 对账，
      // 只是把周期从 1s 放慢，不彻底停掉（否则这些指示器会冻结）。
      startPolling(SSE_RECONCILE_MS)
      eventRetryDelayMs = 3000
      setConnection('已连接', 'ok')
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      while (running && !controller.signal.aborted) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const blocks = buffer.split(/\r?\n\r?\n/)
        buffer = blocks.pop() ?? ''
        for (const block of blocks) handleEventBlock(block)
      }
      if (buffer.trim()) handleEventBlock(buffer)
    } catch {
      // 网络中断或测试替身没有 body：交给 finally 恢复轮询并重连。
    } finally {
      if (eventController === controller) eventController = null
      if (running && !controller.signal.aborted) {
        startPolling()
        if (eventRetry === undefined) {
          eventRetry = window.setTimeout(() => {
            eventRetry = undefined
            void connectEvents()
          }, eventRetryDelayMs)
          eventRetryDelayMs = Math.min(eventRetryDelayMs * 2, EVENT_RETRY_MAX_MS)
        }
      }
    }
  }

  async function loadScenes(): Promise<void> {
    scenes.value = await api<Scenes>('/api/scenes')
  }

  /**
   * 读取设备点表（只读静态档案）。启动时调用一次即可；失败不影响其它初始化，
   * 只把点表置空并在 toast 里说明，页面其余部分照常工作。
   */
  async function loadDeviceProfiles(): Promise<void> {
    try {
      const data = await api<DevicesResponse>('/api/devices')
      deviceProfiles.value = Array.isArray(data.devices) ? data.devices : []
    } catch (error) {
      deviceProfiles.value = []
      showToast(`点表读取失败：${(error as Error).message}`, true)
    }
  }

  async function runScene(name: string): Promise<void> {
    try {
      const result = await api<SceneRunResponse>(`/api/scenes/${encodeURIComponent(name)}`, {
        method: 'POST',
      })
      addMessage(result.ok ? 'assistant' : 'error', result.summary)
      void refreshState()
      void refreshAudit()
    } catch (error) {
      addMessage('error', (error as Error).message)
    }
  }

  function openConfirm(items: PendingConfirmation[]): void {
    pending.value = items
    confirmVisible.value = true
  }

  function closeModals(): void {
    confirmVisible.value = false
    pending.value = []
    mockDevice.value = null
  }

  async function confirmPending(): Promise<void> {
    const items = [...pending.value]
    for (const item of items) {
      try {
        const result = await api<{ receipt: import('../types').Receipt }>('/api/confirm', {
          method: 'POST',
          body: JSON.stringify({ token: item.token }),
        })
        const receipt = result.receipt
        const note = receipt.detail ? ` · ${receipt.detail}` : ''
        const warning = receipt.warning ? ` · [告警] ${receipt.warning}` : ''
        addMessage(
          receipt.status === 'applied' ? 'assistant' : 'error',
          `${receipt.device}.${receipt.point}：${receipt.status}${note}${warning}`,
        )
      } catch (error) {
        addMessage('error', `确认失败：${(error as Error).message}`)
      }
    }
    closeModals()
    void refreshState()
    void refreshAudit()
  }

  function openMock(device: Device): void {
    mockDevice.value = device
  }

  async function sendChat(text: string): Promise<void> {
    const content = text.trim()
    if (!content) return
    addMessage('user', content)
    try {
      const result = await api<ChatResponse>('/api/chat', {
        method: 'POST',
        body: JSON.stringify({
          message: content,
          session_id: sessionId.value,
          provider: provider.value,
        }),
      })
      sessionId.value = result.session_id
      model.value = result.model
      addMessage('assistant', result.reply)
      if (result.reset) showToast('已切换到新会话')
      if (result.pending && result.pending.length) openConfirm(result.pending)
      void refreshState()
      void refreshAudit()
    } catch (error) {
      addMessage('error', (error as Error).message)
    }
  }

  function newSession(): void {
    sessionId.value = null
    messages.value = []
    emptyMessage.value = '已开始新会话。'
    showToast('下一条消息会创建新会话')
  }

  /** 配置变更后丢弃当前会话 id，但保留消息记录（只是展示，不再有上下文）。 */
  function dropSession(): void {
    sessionId.value = null
  }

  async function emergencyStop(): Promise<void> {
    try {
      const result = await api<EstopResponse>('/api/estop', { method: 'POST' })
      const receipts = result.receipts || []
      const failed = receipts.filter((receipt) => receipt.status !== 'applied')
      const applied = receipts.length - failed.length
      if (receipts.length && failed.length === 0) {
        showToast(`已急停：${applied} 个回路回读确认断开`)
        addMessage('assistant', `急停已执行：${applied} 个可写输出已回读确认断开。`)
      } else if (receipts.length === 0) {
        showToast('没有可断开的可写输出', true)
        addMessage('error', '急停没有产生任何断开命令：没有可写输出或设备不可用。')
      } else {
        const points = failed
          .map((receipt) => `${receipt.device}.${receipt.point}（${receipt.status}）`)
          .join('；')
        showToast(`急停未全部确认：${failed.length}/${receipts.length} 个失败`, true)
        addMessage(
          'error',
          `急停仅确认 ${applied}/${receipts.length} 个回路断开。未确认：${points}。请立即现场核对。`,
        )
      }
      halted.value = Boolean(result.halted)
      void refreshState()
      void refreshAudit()
    } catch (error) {
      const message = (error as Error).message
      showToast(`急停请求失败：${message}`, true)
      addMessage('error', `急停请求失败：${message}。请使用物理急停或 switchboard stop。`)
    }
  }

  async function resume(): Promise<void> {
    try {
      await api('/api/resume', { method: 'POST' })
      halted.value = false
      showToast('急停已复位，普通写入恢复')
      addMessage('assistant', '急停闩锁已复位。普通写入恢复。')
    } catch (error) {
      showToast(`复位失败：${(error as Error).message}`, true)
    }
  }

  function updateToken(value: string): void {
    token.value = value.trim()
    setApiToken(token.value)
    if (token.value) localStorage.setItem('switchboard.token', token.value)
    else localStorage.removeItem('switchboard.token')
    if (running) {
      // 用新 token 重新建流；旧流的中止不会被当成断线去排队重连。
      const current = eventController
      eventController = null
      current?.abort()
      if (eventRetry !== undefined) {
        window.clearTimeout(eventRetry)
        eventRetry = undefined
      }
      void connectEvents()
    }
  }

  async function start(): Promise<void> {
    running = true
    try {
      await loadModels()
      await loadScenes()
      await loadDeviceProfiles()
      await refreshState()
      await refreshAudit()
    } catch (error) {
      setConnection('连接失败', 'bad')
      bannerText.value = `初始化失败：${(error as Error).message}`
    }
    startPolling()
    auditTimer = window.setInterval(refreshAudit, 4000)
    void connectEvents()
  }

  function stop(): void {
    running = false
    if (eventController) {
      eventController.abort()
      eventController = null
    }
    if (eventRetry !== undefined) {
      window.clearTimeout(eventRetry)
      eventRetry = undefined
    }
    stopPolling()
    if (auditTimer !== undefined) window.clearInterval(auditTimer)
    if (toastTimer !== undefined) window.clearTimeout(toastTimer)
  }

  return {
    sessionId,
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
    pending,
    confirmVisible,
    mockDevice,
    halted,
    bannerText,
    connectionText,
    connectionState,
    token,
    toast,
    selectProvider,
    reloadModels: loadModels,
    refreshState,
    loadDeviceProfiles,
    runScene,
    confirmPending,
    closeModals,
    openMock,
    sendChat,
    newSession,
    dropSession,
    emergencyStop,
    resume,
    updateToken,
    showToast,
    start,
    stop,
  }
}
