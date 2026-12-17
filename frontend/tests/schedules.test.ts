import { createApp, nextTick, type App as VueApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { setApiToken } from '../src/api'
import SchedulePanel from '../src/components/SchedulePanel.vue'
import { SCHEDULE_POLL_MS, useSchedules } from '../src/composables/useSchedules'
import {
  approvalClass,
  approvalLabel,
  approveLabel,
  canApprove,
  canCancel,
  formatActionArgs,
  formatDateTime,
  runStatusClass,
  runStatusLabel,
  scheduleWhen,
  skillLabel,
} from '../src/schedules'
import type {
  ScheduleRun,
  SchedulesResponse,
  ScheduleTask,
} from '../src/types'

function task(overrides: Partial<ScheduleTask> = {}): ScheduleTask {
  return {
    id: 'sch_1',
    name: '每日天气调温',
    action_skill: 'apply_weather_setpoint',
    action_args: {},
    schedule_kind: 'cron',
    cron: '0 8 * * *',
    run_at: null,
    timezone: 'Asia/Shanghai',
    enabled: true,
    next_run_at: '2026-12-18T00:00:00+00:00',
    last_run_at: null,
    last_status: '',
    last_detail: '',
    approval_status: 'pending_approval',
    expires_at: '2027-01-16T00:00:00+00:00',
    approval_expires_at: null,
    approved_at: null,
    approved_by: '',
    created_at: '2026-12-17T00:00:00+00:00',
    ...overrides,
  }
}

function run(overrides: Partial<ScheduleRun> = {}): ScheduleRun {
  return {
    id: 'run_1',
    task_id: 'sch_1',
    scheduled_for: '2026-12-17T00:00:00+00:00',
    started_at: '2026-12-17T00:00:01+00:00',
    finished_at: '2026-12-17T00:00:02+00:00',
    status: 'succeeded',
    detail: '已写入并回读确认',
    result: { ok: true },
    ...overrides,
  }
}

function schedulesPayload(overrides: Partial<SchedulesResponse> = {}): SchedulesResponse {
  return {
    enabled: true,
    running: true,
    timezone: 'Asia/Shanghai',
    approval_ttl_days: 30,
    tasks: [task()],
    recent_runs: [run()],
    ...overrides,
  }
}

function response(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: vi.fn().mockResolvedValue(data),
  } as unknown as Response
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('定时任务展示辅助函数', () => {
  it('状态与动作名映射', () => {
    expect(approvalLabel('pending_approval')).toBe('待批准')
    expect(approvalLabel('approved')).toBe('已批准')
    expect(approvalLabel('needs_reapproval')).toBe('需重新批准')
    expect(approvalLabel('revoked')).toBe('已取消')
    expect(approvalLabel('expired')).toBe('已过期')
    expect(approvalLabel('weird')).toBe('weird')

    expect(approvalClass('approved')).toBe('chip-ok')
    expect(approvalClass('pending_approval')).toBe('chip-warn')
    expect(approvalClass('needs_reapproval')).toBe('chip-warn')
    expect(approvalClass('revoked')).toBe('')

    expect(runStatusLabel('succeeded')).toBe('成功')
    expect(runStatusLabel('failed')).toBe('失败')
    expect(runStatusLabel('missed')).toBe('已错过')
    expect(runStatusClass('succeeded')).toBe('run-good')
    expect(runStatusClass('failed')).toBe('run-bad')
    expect(runStatusClass('skipped')).toBe('run-warn')
    expect(runStatusClass('running')).toBe('')

    expect(skillLabel('apply_weather_setpoint')).toBe('按天气调温')
    expect(skillLabel('set_switch')).toBe('开关设备')
    expect(skillLabel('custom_skill')).toBe('custom_skill')

    expect(approveLabel('pending_approval')).toBe('批准')
    expect(approveLabel('approved')).toBe('续期')
    expect(approveLabel('needs_reapproval')).toBe('重新批准')
    expect(approveLabel('expired')).toBe('重新批准')

    expect(canApprove(task({ approval_status: 'revoked' }))).toBe(false)
    expect(canApprove(task({ approval_status: 'pending_approval' }))).toBe(true)
    expect(canCancel(task({ approval_status: 'revoked' }))).toBe(false)
    expect(canCancel(task({ approval_status: 'expired' }))).toBe(true)
  })

  it('动作参数摘要与计划描述', () => {
    expect(formatActionArgs({})).toBe('')
    expect(formatActionArgs({ target: 'relay_1', on: true })).toBe('target=relay_1 · on=开')
    expect(formatActionArgs({ target: 'relay_1', on: false, extra: null })).toBe(
      'target=relay_1 · on=关',
    )
    expect(formatActionArgs({ nested: { a: 1 } })).toBe('nested={"a":1}')

    expect(scheduleWhen(task())).toBe('cron 0 8 * * *')
    expect(
      scheduleWhen(
        task({
          schedule_kind: 'once',
          cron: null,
          run_at: '2026-12-18T00:00:00+00:00',
        }),
      ),
    ).toBe('单次 2026-12-18 08:00')
  })

  it('按任务时区格式化时间，无效输入与非法时区有兜底', () => {
    expect(formatDateTime(null)).toBe('—')
    expect(formatDateTime('not-a-date', 'Asia/Shanghai')).toBe('not-a-date')
    expect(formatDateTime('2026-12-17T00:01:02+00:00', 'Asia/Shanghai')).toBe(
      '2026-12-17 08:01',
    )
    expect(formatDateTime('2026-12-17T00:01:02+00:00', 'Asia/Shanghai', true)).toBe(
      '2026-12-17 08:01:02',
    )
    // 非法时区回退本机时区，不抛异常
    expect(formatDateTime('2026-12-17T00:00:00+00:00', 'Not/AZone')).toMatch(
      /^2026-12-1[67] \d{2}:00$/,
    )
  })
})

describe('useSchedules', () => {
  beforeEach(() => {
    setApiToken('')
    localStorage.clear()
  })

  it('start 读取列表并按周期刷新，stop 后停止轮询且不再刷新', async () => {
    vi.useFakeTimers()
    const fetchMock = vi.fn().mockResolvedValue(response(schedulesPayload()))
    vi.stubGlobal('fetch', fetchMock)

    const board = useSchedules()
    await board.start()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(String(fetchMock.mock.calls[0][0])).toBe('/api/schedules')
    expect(board.enabled.value).toBe(true)
    expect(board.running.value).toBe(true)
    expect(board.timezone.value).toBe('Asia/Shanghai')
    expect(board.loaded.value).toBe(true)
    expect(board.tasks.value.map((item) => item.id)).toEqual(['sch_1'])
    expect(board.recentRuns.value).toHaveLength(1)
    expect(board.error.value).toBeNull()

    await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS)
    expect(fetchMock).toHaveBeenCalledTimes(2)

    board.stop()
    await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS * 3)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    await board.refresh()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    // stop 幂等
    board.stop()
  })

  it('禁用响应与读取错误分别呈现', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        response(schedulesPayload({ enabled: false, running: false, tasks: [], recent_runs: [] })),
      )
    vi.stubGlobal('fetch', fetchMock)
    const disabled = useSchedules()
    await disabled.start()
    expect(disabled.enabled.value).toBe(false)
    expect(disabled.loaded.value).toBe(true)
    expect(disabled.tasks.value).toEqual([])
    disabled.stop()

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('网络断开')))
    const failed = useSchedules()
    await failed.start()
    expect(failed.loaded.value).toBe(false)
    expect(failed.error.value).toContain('读取定时任务失败：网络断开')
    failed.stop()
  })

  it('后台轮询不切换 loading，手动刷新才标记加载', async () => {
    vi.useFakeTimers()
    let pending: ((value: Response) => void) | null = null
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(schedulesPayload()))
      .mockImplementation(
        () =>
          new Promise<Response>((resolve) => {
            pending = resolve
          }),
      )
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()
    expect(board.loading.value).toBe(false)

    await vi.advanceTimersByTimeAsync(SCHEDULE_POLL_MS)
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(board.loading.value).toBe(false)
    pending?.(response(schedulesPayload()))
    await vi.advanceTimersByTimeAsync(0)
    expect(board.loading.value).toBe(false)

    const manual = board.refresh()
    expect(board.loading.value).toBe(true)
    pending?.(response(schedulesPayload()))
    await manual
    expect(board.loading.value).toBe(false)
    board.stop()
  })

  it('stop 后在途响应返回也不再写入任务列表', async () => {
    let resolveFetch: ((value: Response) => void) | null = null
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            resolveFetch = resolve
          }),
      ),
    )
    const board = useSchedules()
    const started = board.start()
    board.stop()
    resolveFetch?.(response(schedulesPayload()))
    await started
    expect(board.tasks.value).toEqual([])
    expect(board.loaded.value).toBe(false)
    expect(board.loading.value).toBe(false)
  })

  it('批准调用 POST 接口并更新任务，失败消息可读', async () => {
    const approved = task({
      approval_status: 'approved',
      approved_by: 'web',
      approval_expires_at: '2027-01-16T00:00:00+00:00',
    })
    const fetchMock = vi.fn().mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/schedules/sch_1/approve' && init?.method === 'POST') {
        return Promise.resolve(response({ task: approved }))
      }
      if (path === '/api/schedules') {
        return Promise.resolve(response(schedulesPayload({ tasks: [approved] })))
      }
      return Promise.resolve(response({ detail: '未预期请求' }, 500))
    })
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const result = await board.approve('sch_1')
    expect(result.ok).toBe(true)
    expect(result.message).toContain('已批准定时任务「每日天气调温」')
    expect(result.message).toContain('下次执行 2026-12-18 08:00')
    const call = fetchMock.mock.calls.find(
      ([path]) => path === '/api/schedules/sch_1/approve',
    )!
    expect((call[1] as RequestInit).method).toBe('POST')
    expect(JSON.parse(String((call[1] as RequestInit).body))).toEqual({ approved_by: 'web' })
    expect(board.tasks.value[0].approval_status).toBe('approved')
    expect(board.busy.value).toBe(false)

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        response({ detail: '急停闩锁生效中，不能批准定时任务' }, 409),
      ),
    )
    const refused = await board.approve('sch_2')
    expect(refused.ok).toBe(false)
    expect(refused.message).toContain('批准失败：急停闩锁生效中')
    expect(board.busy.value).toBe(false)
    board.stop()
  })

  it('取消调用 DELETE，规划调用 POST，并守卫并发操作', async () => {
    const revoked = task({ approval_status: 'revoked', enabled: false })
    let resolveApprove: ((value: Response) => void) | null = null
    const fetchMock = vi.fn().mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/schedules/sch_1/approve') {
        return new Promise<Response>((resolve) => {
          resolveApprove = resolve
        })
      }
      if (path === '/api/schedules/sch_1' && init?.method === 'DELETE') {
        return Promise.resolve(response({ task: revoked }))
      }
      if (path === '/api/schedules/plan' && init?.method === 'POST') {
        return Promise.resolve(
          response({
            enabled: true,
            created: true,
            skill: 'apply_weather_setpoint',
            name: '每日天气调温',
            when: '0 8 * * *',
            timezone: 'Asia/Shanghai',
            next_runs: ['2026-12-18T08:00:00+08:00'],
            task: task(),
            existing: null,
            detail: '已创建待批准任务「每日天气调温」',
          }),
        )
      }
      if (path === '/api/schedules') {
        return Promise.resolve(response(schedulesPayload()))
      }
      return Promise.resolve(response({ detail: '未预期请求' }, 500))
    })
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const pendingApprove = board.approve('sch_1')
    const blocked = await board.cancel('sch_1')
    expect(blocked.ok).toBe(false)
    expect(blocked.message).toContain('正在处理上一个定时任务操作')
    resolveApprove?.(response({ task: task({ approval_status: 'approved' }) }))
    await pendingApprove

    const cancelled = await board.cancel('sch_1')
    expect(cancelled.ok).toBe(true)
    expect(cancelled.message).toBe('已取消定时任务「每日天气调温」')
    const deleteCall = fetchMock.mock.calls.find(
      ([path, init]) => path === '/api/schedules/sch_1' && (init as RequestInit)?.method === 'DELETE',
    )
    expect(deleteCall).toBeTruthy()

    const planned = await board.plan()
    expect(planned.ok).toBe(true)
    expect(planned.message).toBe('已创建待批准任务「每日天气调温」')
    const planCall = fetchMock.mock.calls.find(
      ([path]) => path === '/api/schedules/plan',
    )!
    expect((planCall[1] as RequestInit).method).toBe('POST')

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(response({ detail: '未配置天气服务' }, 409)),
    )
    const planFailed = await board.plan()
    expect(planFailed.ok).toBe(false)
    expect(planFailed.message).toContain('规划失败：未配置天气服务')
    board.stop()
  })

  it('写操作超时/中止不谎报失败，返回结果未知提示', async () => {
    const timeout = Object.assign(new Error('请求超时'), { name: 'TimeoutError' })
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response(schedulesPayload()))
      .mockRejectedValue(timeout)
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const approved = await board.approve('sch_1')
    expect(approved.ok).toBe(false)
    expect(approved.message).toContain('批准结果未知')
    expect(approved.message).toContain('请先刷新任务列表核对')
    const cancelled = await board.cancel('sch_1')
    expect(cancelled.ok).toBe(false)
    expect(cancelled.message).toContain('取消结果未知')
    const planned = await board.plan()
    expect(planned.ok).toBe(false)
    expect(planned.message).toContain('规划结果未知')
    expect(board.busy.value).toBe(false)
    board.stop()
  })

  it('执行记录按任务读取，失败时写入该任务错误', async () => {
    const fetchMock = vi.fn().mockImplementation((path: string) => {
      if (path === '/api/schedules') return Promise.resolve(response(schedulesPayload()))
      if (path === '/api/schedules/sch_1/runs?limit=50') {
        return Promise.resolve(response({ task_id: 'sch_1', runs: [run()] }))
      }
      return Promise.resolve(response({ detail: '没有这个定时任务' }, 404))
    })
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const ok = await board.loadRuns('sch_1')
    expect(ok.ok).toBe(true)
    expect(board.runsByTask.value.sch_1.map((item) => item.id)).toEqual(['run_1'])
    expect(board.runsLoading.value.sch_1).toBe(false)
    expect(board.runsError.value.sch_1).toBe('')

    const missing = await board.loadRuns('sch_missing')
    expect(missing.ok).toBe(false)
    expect(board.runsError.value.sch_missing).toContain('执行记录读取失败：没有这个定时任务')
    board.stop()
  })

  it('同一任务重复读取执行记录只采纳最后一次响应', async () => {
    const pending: Array<(value: Response) => void> = []
    const fetchMock = vi.fn().mockImplementation((path: string) => {
      if (path === '/api/schedules') return Promise.resolve(response(schedulesPayload()))
      return new Promise<Response>((resolve) => {
        pending.push(resolve)
      })
    })
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const first = board.loadRuns('sch_1')
    const second = board.loadRuns('sch_1')
    // 后发出的请求先返回，旧请求后返回也不能覆盖它
    pending[1](
      response({ task_id: 'sch_1', runs: [run({ id: 'run_new', detail: '新结果' })] }),
    )
    await second
    pending[0](response({ task_id: 'sch_1', runs: [run({ id: 'run_old' })] }))
    await first
    expect(board.runsByTask.value.sch_1.map((item) => item.id)).toEqual(['run_new'])
    expect(board.runsLoading.value.sch_1).toBe(false)
    board.stop()
  })

  it('stop 时在途动作与执行记录请求不写入，也不残留加载状态', async () => {
    let resolveApprove: ((value: Response) => void) | null = null
    let resolveRuns: ((value: Response) => void) | null = null
    const fetchMock = vi.fn().mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/schedules/sch_1/approve') {
        return new Promise<Response>((resolve) => {
          resolveApprove = resolve
        })
      }
      if (path.startsWith('/api/schedules/sch_1/runs')) {
        return new Promise<Response>((resolve) => {
          resolveRuns = resolve
        })
      }
      if (path === '/api/schedules') return Promise.resolve(response(schedulesPayload()))
      return Promise.resolve(response({ detail: '未预期请求' }, 500))
    })
    vi.stubGlobal('fetch', fetchMock)
    const board = useSchedules()
    await board.start()

    const approving = board.approve('sch_1')
    const loading = board.loadRuns('sch_1')
    expect(board.busy.value).toBe(true)
    expect(board.runsLoading.value.sch_1).toBe(true)
    board.stop()
    expect(board.busy.value).toBe(false)
    expect(board.runsLoading.value).toEqual({})
    resolveApprove?.(response({ task: task({ approval_status: 'approved' }) }))
    resolveRuns?.(response({ task_id: 'sch_1', runs: [run()] }))
    await approving
    await loading
    expect(board.tasks.value[0].approval_status).toBe('pending_approval')
    expect(board.runsByTask.value).toEqual({})
    expect(board.runsLoading.value).toEqual({})
  })
})

let app: VueApp | null = null
let host: HTMLElement | null = null

function mountPanel(overrides: Record<string, unknown> = {}): HTMLElement {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(SchedulePanel, {
    enabled: true,
    running: true,
    timezone: 'Asia/Shanghai',
    tasks: [],
    recentRuns: [],
    runsByTask: {},
    runsLoading: {},
    runsError: {},
    loaded: true,
    loading: false,
    error: null,
    busy: false,
    halted: false,
    ...overrides,
  })
  app.mount(host)
  return host
}

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
})

describe('SchedulePanel', () => {
  it('渲染任务状态、动作、参数、时间与空状态信息', () => {
    const tasks = [
      task(),
      task({
        id: 'sch_2',
        name: '夜间关灯',
        action_skill: 'set_switch',
        action_args: { target: 'relay_1', on: false },
        schedule_kind: 'once',
        cron: null,
        run_at: '2026-12-18T14:00:00+00:00',
        approval_status: 'approved',
        approved_by: '护士长',
        approved_at: '2026-12-17T01:00:00+00:00',
        approval_expires_at: '2027-01-16T00:00:00+00:00',
        last_run_at: '2026-12-17T14:00:00+00:00',
        last_status: 'succeeded',
        last_detail: '继电器已断开并回读确认',
      }),
    ]
    const root = mountPanel({ tasks })

    expect(root.querySelector('.schedule-summary')!.textContent).toContain('2 个任务')
    expect(root.querySelector('.schedule-summary')!.textContent).toContain('1 个待批准')
    const chip = root.querySelector('.schedule-runner')!
    expect(chip.textContent).toContain('调度器运行中')
    expect(chip.classList.contains('chip-ok')).toBe(true)

    const rows = root.querySelectorAll('.schedule-row')
    expect(rows).toHaveLength(2)
    const first = rows[0].textContent!.replace(/\s+/g, ' ')
    expect(first).toContain('每日天气调温')
    expect(first).toContain('待批准')
    expect(first).toContain('按天气调温')
    expect(first).toContain('cron 0 8 * * *')
    expect(first).toContain('Asia/Shanghai')
    expect(first).toContain('下次执行： 2026-12-18 08:00')
    expect(first).toContain('最近： 未执行')
    expect(first).toContain('任务到期 2027-01-16 08:00')
    expect(rows[0].querySelector('.schedule-name')!.getAttribute('title')).toBe('sch_1')

    const second = rows[1].textContent!.replace(/\s+/g, ' ')
    expect(second).toContain('夜间关灯')
    expect(second).toContain('已批准')
    expect(second).toContain('开关设备')
    expect(second).toContain('target=relay_1 · on=关')
    expect(second).toContain('单次 2026-12-18 22:00')
    expect(second).toContain('批准人 护士长')
    expect(second).toContain('授权至 2027-01-16 08:00')
    expect(second).toContain('最近： 2026-12-17 22:00')
    expect(second).toContain('成功')
    expect(second).toContain('继电器已断开并回读确认')
  })

  it('未启用、调度器未运行、读取失败与空列表分别提示', () => {
    let root = mountPanel({ enabled: false, running: false, tasks: [] })
    expect(root.textContent).toContain('定时任务未启用')
    expect(root.querySelector('#schedule-plan')).toBeNull()
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({ running: false, tasks: [] })
    const chip = root.querySelector('.schedule-runner')!
    expect(chip.textContent).toContain('调度器未运行')
    expect(chip.classList.contains('chip-warn')).toBe(true)
    expect(root.textContent).toContain('到点任务不会执行')
    expect(root.textContent).toContain('还没有定时任务')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      loaded: false,
      loading: true,
      tasks: [],
    })
    expect(root.textContent).toContain('读取定时任务中')
    expect(root.querySelector('.schedule-runner')!.textContent).toContain('读取中')
    expect((root.querySelector('#schedule-refresh') as HTMLButtonElement).disabled).toBe(true)
    app?.unmount()
    host?.remove()
    app = null
    host = null

    // 首次读取失败：不再一直显示「读取中」，错误胶囊标红
    root = mountPanel({
      loaded: false,
      loading: false,
      error: '读取定时任务失败：断线',
      tasks: [],
    })
    const failedChip = root.querySelector('.schedule-runner')!
    expect(failedChip.textContent).toContain('读取失败')
    expect(failedChip.classList.contains('chip-bad')).toBe(true)
    expect(root.querySelector('[role="alert"]')!.textContent).toContain('断线')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      error: '读取定时任务失败：断线',
      tasks: [task()],
      onRefresh: vi.fn(),
    })
    const alert = root.querySelector('[role="alert"]')!
    expect(alert.textContent).toContain('读取定时任务失败：断线')
    expect(root.querySelectorAll('.schedule-row')).toHaveLength(1)
  })

  it('批准/取消先确认再发出事件，急停时禁用批准', () => {
    const onApprove = vi.fn()
    const onCancel = vi.fn()
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    let root = mountPanel({
      tasks: [task()],
      onApprove,
      onCancel,
    })

    const approveButton = root.querySelector('.schedule-approve') as HTMLButtonElement
    const cancelButton = root.querySelector('.schedule-cancel') as HTMLButtonElement
    expect(approveButton.textContent!.trim()).toBe('批准')
    expect(cancelButton.textContent!.trim()).toBe('取消')
    approveButton.click()
    cancelButton.click()
    expect(onApprove).not.toHaveBeenCalled()
    expect(onCancel).not.toHaveBeenCalled()
    expect(String(confirmSpy.mock.calls[0][0])).toContain('每日天气调温')
    expect(String(confirmSpy.mock.calls[0][0])).toContain('无人值守执行')

    confirmSpy.mockReturnValue(true)
    approveButton.click()
    cancelButton.click()
    expect(onApprove).toHaveBeenCalledWith('sch_1')
    expect(onCancel).toHaveBeenCalledWith('sch_1')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    // 急停闩锁生效：批准按钮禁用并有提示；取消仍可用
    const haltedApprove = vi.fn()
    root = mountPanel({
      tasks: [task()],
      halted: true,
      onApprove: haltedApprove,
    })
    const disabledApprove = root.querySelector('.schedule-approve') as HTMLButtonElement
    expect(disabledApprove.disabled).toBe(true)
    expect(disabledApprove.title).toContain('急停闩锁生效中')
    disabledApprove.click()
    expect(haltedApprove).not.toHaveBeenCalled()
    expect((root.querySelector('.schedule-cancel') as HTMLButtonElement).disabled).toBe(false)
  })

  it('已批准任务显示续期，已取消任务不显示操作按钮', () => {
    let root = mountPanel({
      tasks: [task({ approval_status: 'approved' })],
    })
    expect((root.querySelector('.schedule-approve') as HTMLButtonElement).textContent!.trim()).toBe(
      '续期',
    )
    expect(root.querySelector('.schedule-cancel')).not.toBeNull()
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      tasks: [task({ approval_status: 'revoked', enabled: false })],
    })
    expect(root.querySelector('.schedule-approve')).toBeNull()
    expect(root.querySelector('.schedule-cancel')).toBeNull()
  })

  it('停用任务显示已停用标记，需重新批准的任务不展示失效的旧批准信息', () => {
    let root = mountPanel({
      tasks: [task({ approval_status: 'approved', enabled: false })],
    })
    const disabled = root.querySelector('.schedule-disabled')!
    expect(disabled).not.toBeNull()
    expect(disabled.textContent).toContain('已停用')
    expect(disabled.getAttribute('title')).toContain('不会到点执行')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    // 已取消/已过期任务本身已有状态说明，不重复挂「已停用」
    root = mountPanel({
      tasks: [task({ approval_status: 'revoked', enabled: false })],
    })
    expect(root.querySelector('.schedule-disabled')).toBeNull()
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      tasks: [
        task({
          approval_status: 'needs_reapproval',
          approved_by: '护士长',
          approved_at: '2026-12-17T01:00:00+00:00',
          approval_expires_at: '2027-01-16T00:00:00+00:00',
        }),
      ],
    })
    const text = root.textContent!.replace(/\s+/g, ' ')
    expect(text).toContain('需重新批准')
    expect(text).not.toContain('批准人 护士长')
    expect(text).not.toContain('授权至')
    expect(text).toContain('任务到期')
  })

  it('刷新与规划按钮发出事件，busy 时禁用', () => {
    const onRefresh = vi.fn()
    const onPlan = vi.fn()
    let root = mountPanel({ tasks: [task()], onRefresh, onPlan })
    ;(root.querySelector('#schedule-refresh') as HTMLButtonElement).click()
    ;(root.querySelector('#schedule-plan') as HTMLButtonElement).click()
    expect(onRefresh).toHaveBeenCalledTimes(1)
    expect(onPlan).toHaveBeenCalledTimes(1)
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({ tasks: [task()], busy: true, onPlan })
    expect((root.querySelector('#schedule-plan') as HTMLButtonElement).disabled).toBe(true)
    expect((root.querySelector('.schedule-approve') as HTMLButtonElement).disabled).toBe(true)
    expect((root.querySelector('.schedule-cancel') as HTMLButtonElement).disabled).toBe(true)
  })

  it('展开执行记录时发出加载事件，并渲染加载/失败/空/记录四种状态', async () => {
    const onLoadRuns = vi.fn()
    let root = mountPanel({ tasks: [task()], onLoadRuns })
    const details = root.querySelector('details.schedule-runs') as HTMLDetailsElement
    expect(details.querySelector('summary')!.textContent).toContain('执行记录')
    details.open = true
    details.dispatchEvent(new Event('toggle'))
    expect(onLoadRuns).toHaveBeenCalledWith('sch_1')
    expect(details.textContent).toContain('暂无执行记录')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      tasks: [task()],
      runsLoading: { sch_1: true },
    })
    expect(root.querySelector('details.schedule-runs')!.textContent).toContain('读取中')
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      tasks: [task()],
      runsError: { sch_1: '执行记录读取失败：断线' },
    })
    const errorNote = root.querySelector('details.schedule-runs .schedule-runs-note')!
    expect(errorNote.textContent).toContain('执行记录读取失败：断线')
    expect(errorNote.classList.contains('is-bad')).toBe(true)
    app?.unmount()
    host?.remove()
    app = null
    host = null

    root = mountPanel({
      tasks: [task()],
      runsByTask: {
        sch_1: [
          run(),
          run({
            id: 'run_2',
            status: 'failed',
            detail: '回读不一致',
            scheduled_for: '2026-12-16T00:00:00+00:00',
          }),
        ],
      },
    })
    await nextTick()
    const runs = root.querySelectorAll('.schedule-run')
    expect(runs).toHaveLength(2)
    expect(runs[0].textContent).toContain('成功')
    expect(runs[0].textContent).toContain('2026-12-17 08:00:00')
    expect(runs[0].textContent).toContain('已写入并回读确认')
    expect(runs[1].textContent).toContain('失败')
    expect(runs[1].textContent).toContain('回读不一致')
    expect((runs[1] as HTMLElement).title).toContain('开始 2026-12-17 08:00:01')
    // 单行省略的详情通过 title 提供完整文本
    expect(runs[1].querySelector('.schedule-run-detail')!.getAttribute('title')).toBe(
      '回读不一致',
    )
  })

  it('底部折叠展示跨任务最近执行记录', () => {
    const root = mountPanel({
      tasks: [task()],
      recentRuns: [run(), run({ id: 'run_missing', task_id: 'sch_gone', status: 'missed' })],
    })
    const recent = root.querySelector('details.schedule-recent')!
    expect(recent).not.toBeNull()
    expect(recent.querySelector('summary')!.textContent).toContain('最近执行（2）')
    const rows = recent.querySelectorAll('.schedule-run')
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toContain('成功')
    expect(rows[0].textContent).toContain('每日天气调温')
    expect(rows[0].textContent).toContain('已写入并回读确认')
    expect(rows[1].textContent).toContain('已错过')
    // 已删除任务的运行记录按 task_id 兜底显示
    expect(rows[1].textContent).toContain('sch_gone')
  })
})
