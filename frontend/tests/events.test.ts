import { describe, expect, it } from 'vitest'
import { applyReading, applySnapshot, parseSseFrame } from '../src/events'
import type { Device, ReadingEvent } from '../src/types'

function devices(): Device[] {
  return [
    {
      id: 'board_1',
      name: '继电器板',
      transport: 'mock',
      mock: true,
      connected: true,
      points: [
      {
        name: 'relay_1',
        label: '1号回路',
        kind: 'coil',
        writable: true,
        unit: null,
        value: false,
        quality: 'good',
        read_at: '2026-12-14T00:00:00Z',
        seconds_ago: 0.1,
      },
      {
        name: 'power_total',
        label: '总有功',
        kind: 'holding',
        writable: false,
        unit: 'kW',
        value: 1.5,
        quality: 'good',
        read_at: '2026-12-14T00:00:00Z',
        seconds_ago: 0.1,
      },
      ],
    },
  ]
}

function reading(overrides: Partial<ReadingEvent> = {}): ReadingEvent {
  return {
    device_id: 'board_1',
    point: 'relay_1',
    value: true,
    unit: null,
    quality: 'good',
    read_at: '2026-12-14T00:00:01Z',
    seconds_ago: 0.2,
    ...overrides,
  }
}

describe('parseSseFrame', () => {
  it('解析 event 与 data 字段', () => {
    expect(parseSseFrame('event: state\ndata: {"value":1}')).toEqual({
      event: 'state',
      data: '{"value":1}',
    })
  })

  it('多行 data 按换行拼接，并剥掉字段后的一个空格', () => {
    expect(parseSseFrame('event: state\ndata: line-1\ndata: line-2')).toEqual({
      event: 'state',
      data: 'line-1\nline-2',
    })
    expect(parseSseFrame('data:  two-spaces')).toEqual({ event: 'message', data: ' two-spaces' })
  })

  it('忽略注释/心跳行，纯心跳帧返回 null', () => {
    expect(parseSseFrame(': ping')).toBeNull()
    expect(parseSseFrame('event: hello\n: ping\ndata: {"ok":true}')).toEqual({
      event: 'hello',
      data: '{"ok":true}',
    })
  })

  it('兼容 CRLF 换行', () => {
    expect(parseSseFrame('event: snapshot\r\ndata: {"readings":[]}\r\n')).toEqual({
      event: 'snapshot',
      data: '{"readings":[]}',
    })
  })

  it('没有 data 的帧不产生事件', () => {
    expect(parseSseFrame('event: state')).toBeNull()
    expect(parseSseFrame('')).toBeNull()
  })
})

describe('applyReading', () => {
  it('不可变更新命中的点，原对象保持不变', () => {
    const before = devices()
    const originalPoint = before[0].points[0]
    const after = applyReading(before, reading({ value: true, quality: 'stale', seconds_ago: 7 }))

    expect(after).not.toBe(before)
    expect(after[0]).not.toBe(before[0])
    expect(after[0].points).not.toBe(before[0].points)
    expect(after[0].points[0]).not.toBe(originalPoint)
    expect(after[0].points[0].value).toBe(true)
    expect(after[0].points[0].quality).toBe('stale')
    expect(after[0].points[0].seconds_ago).toBe(7)
    // 未命中的点保持同一引用
    expect(after[0].points[1]).toBe(before[0].points[1])
    // 原数组/原对象未被改写
    expect(before[0].points[0]).toBe(originalPoint)
    expect(originalPoint.value).toBe(false)
    expect(originalPoint.quality).toBe('good')
  })

  it('未知点或未知设备原样返回（不凭空造点）', () => {
    const before = devices()
    expect(applyReading(before, reading({ point: 'missing' }))).toBe(before)
    expect(applyReading(before, reading({ device_id: 'missing' }))).toBe(before)
    expect(before[0].points).toHaveLength(2)
  })
})

describe('applySnapshot', () => {
  it('逐条套用快照，后到的读数覆盖先到的', () => {
    const before = devices()
    const after = applySnapshot(before, [
      reading({ point: 'relay_1', value: true }),
      reading({ point: 'power_total', value: 3.25, unit: 'kW' }),
      reading({ point: 'relay_1', value: false }),
    ])

    expect(after[0].points[0].value).toBe(false)
    expect(after[0].points[1].value).toBe(3.25)
    expect(after[0]).not.toBe(before[0])
    expect(before[0].points[0].value).toBe(false)
    expect(before[0].points[1].value).toBe(1.5)
  })

  it('空快照保持输入引用', () => {
    const before = devices()
    expect(applySnapshot(before, [])).toBe(before)
  })

  it('不变的点不会因为 read_at 变旧就被改成 stale（质量只认服务端）', () => {
    const before = devices()
    const after = applySnapshot(before, [
      reading({ point: 'relay_1', value: false, quality: 'good', seconds_ago: 30 }),
    ])

    expect(after[0].points[0].quality).toBe('good')
    expect(after[0].points[0].seconds_ago).toBe(30)
  })
})
