import { createApp, type App as VueApp } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'
import AuditPanel from '../src/components/AuditPanel.vue'
import type { AuditRecord } from '../src/types'

const records: AuditRecord[] = [
  {
    ts: '2026-12-14T10:00:01Z',
    kind: 'event',
    device: '',
    point: '',
    requested: null,
    detail: '策略已重载',
    status: 'event',
    event: 'policy_reload',
    event_data: { revision: 3, rules: 5, optional: null },
  },
  {
    ts: '2026-12-14T10:00:00Z',
    kind: 'command',
    device: 'relay',
    point: 'r1',
    requested: true,
    rule_id: 'rule-1',
    decision_reason: '允许',
    status: 'applied',
  },
]

let app: VueApp | null = null
let host: HTMLElement | null = null

function mount(): HTMLElement {
  host = document.createElement('div')
  document.body.appendChild(host)
  app = createApp(AuditPanel, { records, empty: false, info: '2 条' })
  app.mount(host)
  return host
}

afterEach(() => {
  if (app) app.unmount()
  if (host) host.remove()
  app = null
  host = null
})

describe('AuditPanel 系统事件', () => {
  it('事件行显示事件名与 detail/event_data 摘要，不打印 .null', () => {
    const root = mount()
    const eventRow = root.querySelector('.audit-row.audit-event')
    expect(eventRow).not.toBeNull()

    expect(eventRow!.querySelector('.what')!.textContent!.trim()).toBe('policy_reload')
    const why = eventRow!.querySelector('.why')!.textContent!
    expect(why).toContain('策略已重载')
    expect(why).toContain('revision=3')
    expect(why).toContain('rules=5')
    expect(why).not.toContain('null')

    const status = eventRow!.querySelector('.status-event')!
    expect(status.textContent!.trim()).toBe('event')
    expect(root.textContent).not.toContain('.null')
  })

  it('命令行保持设备/点位与判定理由的渲染', () => {
    const root = mount()
    const commandRow = root.querySelectorAll('.audit-row')[1]
    expect(commandRow.classList.contains('audit-event')).toBe(false)
    expect(commandRow.querySelector('.what')!.textContent!.trim()).toBe('relay.r1 开')
    expect(commandRow.querySelector('.why')!.textContent).toContain('rule-1')
    expect(commandRow.querySelector('.status-applied')!.textContent!.trim()).toBe('applied')
  })
})
