import { computed, ref } from 'vue'
import { api, setApiToken } from '../api'
import type {
  AuditRecord,
  AuditResponse,
  HistorySessionSummary,
  ChatMessage,
  ChatResponse,
  Device,
  EstopResponse,
  HistorySessionResponse,
  HistorySessionsResponse,
  ModelsResponse,
  PendingConfirmation,
  PollerState,
  Provider,
  SceneRunResponse,
  Scenes,
  SqlResponse,
  StateResponse,
  ToastState,
} from '../types'

export function useSwitchboard() {
  const sessionId = ref<string | null>(null)
  const provider = ref<string | null>(null)
  const model = ref<string | null>(null)
  const providers = ref<Provider[]>([])
  const scenes = ref<Scenes>({})
  const devices = ref<Device[]>([])
  const poller = ref<PollerState | null>(null)
  const auditRecords = ref<AuditRecord[]>([])
  const auditEmpty = ref(false)
  const auditInfo = ref('')
  const messages = ref<ChatMessage[]>([])
  const emptyMessage = ref('输入一句话，或点下面的场景按钮。')
  const historySessions = ref<HistorySessionSummary[]>([])
  const pending = ref<PendingConfirmation[]>([])
  const confirmVisible = ref(false)
  const mockDevice = ref<Device | null>(null)
  const halted = ref(false)
  const bannerText = ref('')
  const connectionText = ref('连接中')
  const connectionState = ref<'idle' | 'ok' | 'bad'>('idle')
  const token = ref(localStorage.getItem('switchboard.token') || '')
  const toast = ref<ToastState>({ text: '', bad: false, visible: false })
  /** 有对话请求在途。此时切换/新建/删除当前会话会让展示与会话 id 错位。 */
  const chatBusy = ref(false)

  let messageId = 0
  let stateBusy = false
  let stateTimer: number | undefined
  let auditTimer: number | undefined
  let toastTimer: number | undefined

  setApiToken(token.value)

  const modelLabel = computed(() => {
    const picked = providers.value.find((item) => item.name === provider.value)
    const key = picked ? (picked.key_set ? '' : '（未设置 key）') : ''
    return model.value ? `${model.value}${key}` : ''
  })

  function addMessage(
    role: ChatMessage['role'],
    text: string,
    extra: { sql?: ChatMessage['sql'] } = {},
  ): void {
    messages.value.push({ id: ++messageId, role, text, ...extra })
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

  async function loadScenes(): Promise<void> {
    scenes.value = await api<Scenes>('/api/scenes')
  }

  async function loadHistory(): Promise<void> {
    try {
      const data = await api<HistorySessionsResponse>('/api/history/sessions?limit=100')
      historySessions.value = data.enabled ? data.sessions : []
    } catch {
      // 历史接口不可用时，页面按「没有历史」处理，不影响实时状态与对话。
      historySessions.value = []
    }
  }

  async function renameHistorySession(id: string, title: string): Promise<void> {
    try {
      await api(`/api/history/sessions/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        body: JSON.stringify({ title }),
      })
      await loadHistory()
      showToast('会话已重命名')
    } catch (error) {
      showToast(`重命名失败：${(error as Error).message}`, true)
    }
  }

  async function deleteHistorySession(id: string): Promise<void> {
    if (chatBusy.value && id === sessionId.value) {
      showToast('正在等待模型回复，完成后再删除当前会话', true)
      return
    }
    try {
      await api(`/api/history/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' })
      if (sessionId.value === id) {
        sessionId.value = null
        messages.value = []
        emptyMessage.value = '已删除该会话记录。下一条消息会开始新会话。'
      }
      await loadHistory()
      showToast('已删除会话记录')
    } catch (error) {
      showToast(`删除失败：${(error as Error).message}`, true)
    }
  }

  /** 打开一段历史对话：展示消息并让下一条消息接上原来的上下文。 */
  async function openHistorySession(id: string): Promise<void> {
    if (!id) return
    if (chatBusy.value) {
      showToast('正在等待模型回复，完成后再切换历史', true)
      return
    }
    try {
      const record = await api<HistorySessionResponse>(
        `/api/history/sessions/${encodeURIComponent(id)}`,
      )
      sessionId.value = record.session_id
      const picked = providers.value.find((item) => item.name === record.provider)
      if (picked) {
        provider.value = picked.name
        model.value = record.model || picked.model
      }
      // 记录的 provider 已删除时不改当前模型：服务端会回落到默认 provider，
      // 继续显示记录里的模型名会与实际使用的模型不一致。
      messages.value = record.messages.map((entry) => ({
        id: ++messageId,
        role: entry.role,
        text: entry.text,
      }))
      emptyMessage.value = '已接上历史对话，继续发送即可。'
    } catch (error) {
      showToast(`读取历史失败：${(error as Error).message}`, true)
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

  /**
   * 执行 `/sql ...` 控制台语句。
   *
   * 契约：服务端先分类；写语句返回 `requires_confirmation` 时不执行，
   * 页面确认后带 `confirm_write=true` 重试。结果作为 `sql` 消息展示，
   * 不进入模型上下文，也不写入对话记录。
   */
  async function executeSql(sql: string, confirmWrite = false): Promise<void> {
    const statement = sql.trim()
    if (!statement) {
      addMessage('error', '用法：/sql SELECT * FROM chat_sessions（可执行查询或写入）')
      return
    }
    try {
      const data = await api<SqlResponse>('/api/history/sql', {
        method: 'POST',
        body: JSON.stringify({ sql: statement, confirm_write: confirmWrite }),
      })
      if (!data.ok && data.requires_confirmation) {
        const approved = window.confirm(
          `这条 SQL 会修改历史数据库：\n\n${statement}\n\n确定执行？`,
        )
        if (!approved) {
          addMessage('assistant', '已取消 SQL 执行。')
          return
        }
        await executeSql(statement, true)
        return
      }
      if (!data.ok) {
        addMessage('error', `SQL 失败：${data.error ?? data.message ?? '未知错误'}`)
        return
      }
      addMessage('sql', statement, {
        sql: {
          blocks: data.statements ?? [],
          elapsedMs: data.elapsed_ms ?? 0,
        },
      })
      // SQL 可能改了会话或采样，历史下拉跟着刷新。
      void loadHistory()
    } catch (error) {
      addMessage('error', `SQL 请求失败：${(error as Error).message}`)
    }
  }

  async function sendChat(text: string): Promise<void> {
    const content = text.trim()
    if (!content) return
    const sql = content.match(/^\/sql(?:\s+([\s\S]*))?$/i)
    if (sql) {
      addMessage('user', content)
      await executeSql(sql[1] ?? '')
      return
    }
    addMessage('user', content)
    chatBusy.value = true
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
      void loadHistory()
    } catch (error) {
      addMessage('error', (error as Error).message)
    } finally {
      chatBusy.value = false
    }
  }

  function newSession(): void {
    if (chatBusy.value) {
      showToast('正在等待模型回复，完成后再新建会话', true)
      return
    }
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
  }

  async function start(): Promise<void> {
    try {
      await loadModels()
      await loadScenes()
      // 先把上次的对话接上，再开始状态轮询：打开页面即可继续，而不是从空白开始。
      await loadHistory()
      if (!sessionId.value && historySessions.value.length) {
        await openHistorySession(historySessions.value[0].session_id)
      }
      await refreshState()
      await refreshAudit()
    } catch (error) {
      setConnection('连接失败', 'bad')
      bannerText.value = `初始化失败：${(error as Error).message}`
    }
    stateTimer = window.setInterval(refreshState, 1000)
    auditTimer = window.setInterval(refreshAudit, 4000)
  }

  function stop(): void {
    if (stateTimer !== undefined) window.clearInterval(stateTimer)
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
    poller,
    auditRecords,
    auditEmpty,
    auditInfo,
    messages,
    emptyMessage,
    historySessions,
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
    runScene,
    confirmPending,
    closeModals,
    openMock,
    sendChat,
    executeSql,
    newSession,
    loadHistory,
    openHistorySession,
    renameHistorySession,
    deleteHistorySession,
    dropSession,
    emergencyStop,
    resume,
    updateToken,
    showToast,
    start,
    stop,
  }
}
