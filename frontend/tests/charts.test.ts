import { describe, expect, it } from 'vitest'
import {
  areaPath,
  formatAxis,
  formatNumber,
  heatColor,
  linePath,
  normalize,
  splitGaps,
} from '../src/charts'

describe('splitGaps', () => {
  it('按超过阈值的间隔拆成多段', () => {
    const segments = splitGaps([
      { t: 0, v: 1 },
      { t: 1_000, v: 2 },
      { t: 8_000, v: 3 },
    ])

    expect(segments).toEqual([
      [
        { t: 0, v: 1 },
        { t: 1_000, v: 2 },
      ],
      [{ t: 8_000, v: 3 }],
    ])
  })
})

describe('path helpers', () => {
  it('生成折线与闭合面积路径', () => {
    const points = [
      { x: 0, y: 10 },
      { x: 10, y: 5 },
    ]

    expect(linePath(points)).toBe('M0,10 L10,5')
    expect(areaPath(points, 20)).toBe('M0,10 L10,5 L10,20 L0,20 Z')
    expect(linePath([])).toBe('')
    expect(areaPath([], 20)).toBe('')
  })
})

describe('normalize', () => {
  it('夹在 0..1 之间，非法区间返回 0', () => {
    expect(normalize(5, 0, 10)).toBe(0.5)
    expect(normalize(-1, 0, 10)).toBe(0)
    expect(normalize(11, 0, 10)).toBe(1)
    expect(normalize(5, 10, 10)).toBe(0)
    expect(normalize(Number.NaN, 0, 10)).toBe(0)
  })
})

describe('heatColor', () => {
  it('色阶两端固定，输入越界自动夹取', () => {
    expect(heatColor(0)).toBe('rgb(250, 228, 208)')
    expect(heatColor(1)).toBe('rgb(154, 52, 18)')
    expect(heatColor(-1)).toBe(heatColor(0))
    expect(heatColor(2)).toBe(heatColor(1))
  })
})

describe('number formatting', () => {
  it('保留有效小数并去掉尾零', () => {
    expect(formatNumber(3.2, 2)).toBe('3.2')
    expect(formatNumber(12.34, 2)).toBe('12.34')
    expect(formatNumber(0.05, 3)).toBe('0.05')
    expect(formatNumber(220, 2)).toBe('220')
    expect(formatNumber(Number.NaN)).toBe('—')
  })

  it('坐标轴按跨度选择小数位', () => {
    expect(formatAxis(3.2, 3.8)).toBe('3.2')
    expect(formatAxis(12.34, 0.1)).toBe('12.34')
    expect(formatAxis(0.05, 0.05)).toBe('0.050')
  })
})
