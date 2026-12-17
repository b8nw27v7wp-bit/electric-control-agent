import { ref } from 'vue'
import { api, isAbortError } from '../api'
import { formatDateTime } from '../schedules'
import type {
  SchedulePlanResponse,
  ScheduleRun,
  ScheduleRunsResponse,
  SchedulesResponse,
  ScheduleTask,
  ScheduleTaskResponse,
} from '../types'

/** 定时任务列表的轮询周期（毫秒）：任务状态变化不频繁，5s 足够及时。 */
export const SCHEDULE_POLL_MS = 5000

export interface ScheduleActionResult {
  ok: boolean
  message: string
}

/**
 * 定时任务面板状态：轮询 `GET /api/schedules`，并提供批准/取消/规划/执行记录操作。
 *
 * 契约：
 * - 所有动作只调用现有 HTTP 接口；批准默认 `approved_by: "web"`，审核人身份由
 *   服务端鉴权与审计记录承担；
 * - `stop()` 后取消定时器并使在途响应失效，不再写入状态；
 * - 动作失败（如急停闩锁下批准返回 409）返回可读消息，不抛异常给组件。
 */
export function useSchedules() {
  const enabled = ref(false)
  const running = ref(false)
  const timezone = ref('')
  const tasks = ref<ScheduleTask[]>([])
  const recentRuns = ref<ScheduleRun[]>([])
  const runsByTask = ref<Record<string, ScheduleRun[]>>({})
  const runsLoading = ref<Record<string, boolean>>({})
  const runsError = ref<Record<string, string>>({})
  const loaded = ref(false)
  const loading = ref(false)
  const error = ref<string | null>(null)
  const busy = ref(false)

  let started = false
  let timer: number | undefined
  let requestSeq = 0
  /** 每次 stop() 递增：在途动作/响应返回时据此丢弃，避免重启后写入旧结果。 */
  let generation = 0
  const runsSeq = new Map<string, number>()
  let runRequestSeq = 0

  function clearTimer(): void {
    if (timer !== undefined) {
      window.clearTimeout(timer)
      timer = undefined
    }
  }

  function scheduleNext(): void {
    clearTimer()
    if (!started) return
    timer = window.setTimeout(() => {
      timer = undefined
      void load(true)
    }, SCHEDULE_POLL_MS)
  }

  function replaceTask(task: ScheduleTask): void {
    const index = tasks.value.findIndex((item) => item.id === task.id)
    if (index === -1) {
      tasks.value = [task, ...tasks.value]
      return
    }
    const next = tasks.value.slice()
    next[index] = task
    tasks.value = next
  }

  /**
   * 读取任务列表。`silent=true` 用于后台轮询：不切换 `loading`，
   * 避免刷新按钮每 5 秒短暂禁用/抢焦点。
   */
  async function load(silent: boolean): Promise<void> {
    if (!started) return
    const seq = ++requestSeq
    if (!silent) loading.value = true
    try {
      const data = await api<SchedulesResponse>('/api/schedules')
      if (!started || seq !== requestSeq) return
      enabled.value = Boolean(data.enabled)
      running.value = Boolean(data.running)
      timezone.value = data.timezone || ''
      tasks.value = Array.isArray(data.tasks) ? data.tasks : []
      recentRuns.value = Array.isArray(data.recent_runs) ? data.recent_runs : []
      loaded.value = true
      error.value = null
    } catch (err) {
      if (!started || seq !== requestSeq) return
      error.value = `读取定时任务失败：${(err as Error).message}`
    } finally {
      if (started && seq === requestSeq) {
        loading.value = false
        scheduleNext()
      }
    }
  }

  async function refresh(): Promise<void> {
    await load(false)
  }

  async function start(): Promise<void> {
    if (started) return
    started = true
    await load(false)
  }

  function stop(): void {
    started = false
    generation += 1
    requestSeq += 1
    runsSeq.clear()
    clearTimer()
    loading.value = false
    busy.value = false
    runsLoading.value = {}
  }

  async function approve(taskId: string): Promise<ScheduleActionResult> {
    if (busy.value) return { ok: false, message: '正在处理上一个定时任务操作，请稍候' }
    busy.value = true
    const gen = generation
    try {
      const data = await api<ScheduleTaskResponse>(
        `/api/schedules/${encodeURIComponent(taskId)}/approve`,
        {
          method: 'POST',
          body: JSON.stringify({ approved_by: 'web' }),
        },
      )
      if (started && gen === generation) {
        replaceTask(data.task)
        await refresh()
      }
      const next = data.task.next_run_at
        ? `，下次执行 ${formatDateTime(data.task.next_run_at, data.task.timezone)}`
        : ''
      return { ok: true, message: `已批准定时任务「${data.task.name}」${next}` }
    } catch (err) {
      if (isAbortError(err)) {
        return {
          ok: false,
          message: '批准结果未知：请求已中断或超时，请先刷新任务列表核对，再决定是否重试。',
        }
      }
      return { ok: false, message: `批准失败：${(err as Error).message}` }
    } finally {
      if (gen === generation) busy.value = false
    }
  }

  async function cancel(taskId: string): Promise<ScheduleActionResult> {
    if (busy.value) return { ok: false, message: '正在处理上一个定时任务操作，请稍候' }
    busy.value = true
    const gen = generation
    try {
      const data = await api<ScheduleTaskResponse>(
        `/api/schedules/${encodeURIComponent(taskId)}`,
        { method: 'DELETE' },
      )
      if (started && gen === generation) {
        replaceTask(data.task)
        await refresh()
      }
      return { ok: true, message: `已取消定时任务「${data.task.name}」` }
    } catch (err) {
      if (isAbortError(err)) {
        return {
          ok: false,
          message: '取消结果未知：请求已中断或超时，请先刷新任务列表核对，再决定是否重试。',
        }
      }
      return { ok: false, message: `取消失败：${(err as Error).message}` }
    } finally {
      if (gen === generation) busy.value = false
    }
  }

  async function plan(): Promise<ScheduleActionResult> {
    if (busy.value) return { ok: false, message: '正在处理上一个定时任务操作，请稍候' }
    busy.value = true
    const gen = generation
    try {
      const data = await api<SchedulePlanResponse>('/api/schedules/plan', { method: 'POST' })
      if (started && gen === generation) await refresh()
      return {
        ok: true,
        message: data.detail || (data.created ? '已规划天气调温任务（待批准）' : '天气调温任务已存在'),
      }
    } catch (err) {
      if (isAbortError(err)) {
        return {
          ok: false,
          message: '规划结果未知：请求已中断或超时，请先刷新任务列表核对，再决定是否重试。',
        }
      }
      return { ok: false, message: `规划失败：${(err as Error).message}` }
    } finally {
      if (gen === generation) busy.value = false
    }
  }

  async function loadRuns(taskId: string): Promise<ScheduleActionResult> {
    if (!started) return { ok: false, message: '' }
    const seq = ++runRequestSeq
    runsSeq.set(taskId, seq)
    runsLoading.value = { ...runsLoading.value, [taskId]: true }
    runsError.value = { ...runsError.value, [taskId]: '' }
    try {
      const data = await api<ScheduleRunsResponse>(
        `/api/schedules/${encodeURIComponent(taskId)}/runs?limit=50`,
      )
      if (!started || runsSeq.get(taskId) !== seq) return { ok: false, message: '' }
      runsByTask.value = {
        ...runsByTask.value,
        [taskId]: Array.isArray(data.runs) ? data.runs : [],
      }
      return { ok: true, message: '' }
    } catch (err) {
      const message = `执行记录读取失败：${(err as Error).message}`
      if (started && runsSeq.get(taskId) === seq) {
        runsError.value = { ...runsError.value, [taskId]: message }
      }
      return { ok: false, message }
    } finally {
      if (runsSeq.get(taskId) === seq) {
        runsLoading.value = { ...runsLoading.value, [taskId]: false }
      }
    }
  }

  return {
    enabled,
    running,
    timezone,
    tasks,
    recentRuns,
    runsByTask,
    runsLoading,
    runsError,
    loaded,
    loading,
    error,
    busy,
    refresh,
    start,
    stop,
    approve,
    cancel,
    plan,
    loadRuns,
  }
}
