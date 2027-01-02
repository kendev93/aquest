import { describe, expect, it } from 'vitest'

import { buildChartGeometry, curveHoverIndex, formatChartValue } from './chart'

describe('chart utils', () => {
  describe('buildChartGeometry', () => {
    it('returns null when fewer than two finite points are available', () => {
      expect(buildChartGeometry([])).toBeNull()
      expect(buildChartGeometry([[{ x: 1, y: 1 }]])).toBeNull()
      expect(buildChartGeometry([[{ x: Number.NaN, y: 1 }, { x: 2, y: Number.POSITIVE_INFINITY }]])).toBeNull()
    })

    it('builds shared axes, zero line and ticks for multiple series', () => {
      const geometry = buildChartGeometry(
        [
          [{ x: 1, y: -2 }, { x: 3, y: 8 }],
          [{ x: 1, y: 3 }, { x: 3, y: 4 }, { x: Number.NaN, y: 6 }],
        ],
        { includeZero: true, tickCount: 2 },
      )

      expect(geometry).not.toBeNull()
      expect(geometry?.lines).toHaveLength(2)
      expect(geometry?.min).toBe(-2)
      expect(geometry?.max).toBe(8)
      expect(geometry?.zeroY).not.toBeNull()
      expect(geometry?.ticks).toHaveLength(3)
    })

    it('omits the zero line when zero is outside an exclusive range', () => {
      const geometry = buildChartGeometry([[{ x: 1, y: 10 }, { x: 2, y: 20 }]])

      expect(geometry?.zeroY).toBeNull()
    })
  })

  describe('formatChartValue', () => {
    it('formats values by magnitude and handles non-finite numbers', () => {
      expect(formatChartValue(Number.NaN)).toBe('—')
      expect(formatChartValue(1234.5)).toBe('1235')
      expect(formatChartValue(-12.34)).toBe('-12.3')
      expect(formatChartValue(1.234, 3)).toBe('1.234')
    })
  })

  describe('curveHoverIndex', () => {
    // SVG 在屏幕上被放大 2 倍：client 坐标需要乘逆矩阵（0.5）才回到 viewBox 坐标。
    const renderScale = 2
    const svg = {
      getScreenCTM: () => ({
        inverse: () => ({
          a: 1 / renderScale,
          d: 1 / renderScale,
        }),
      }),
      createSVGPoint: () => {
        const point: {
          x: number
          y: number
          matrixTransform: (matrix: { a: number; d: number }) => { x: number; y: number }
        } = {
          x: 0,
          y: 0,
          matrixTransform: (matrix) => ({
            x: point.x * matrix.a,
            y: point.y * matrix.d,
          }),
        }
        return point
      },
    }

    function pointer(clientX: number, clientY: number, target: unknown = svg): PointerEvent {
      return { currentTarget: target, clientX, clientY } as unknown as PointerEvent
    }

    it('maps a pointer inside the plot to the nearest trading day index', () => {
      expect(curveHoverIndex(pointer(500, 100), 100, 500, 10, 200, 5)).toBe(2)
      expect(curveHoverIndex(pointer(1000, 100), 100, 500, 10, 200, 5)).toBe(4)
    })

    it('ignores pointers outside the plot area or without an SVG matrix', () => {
      expect(curveHoverIndex(pointer(100, 100), 100, 500, 10, 200, 5)).toBeNull()
      expect(curveHoverIndex(pointer(400, 500), 100, 500, 10, 200, 5)).toBeNull()
      expect(curveHoverIndex(pointer(400, 100), 100, 500, 10, 200, 0)).toBeNull()
      expect(curveHoverIndex(pointer(400, 100, { getScreenCTM: () => null }), 100, 500, 10, 200, 5)).toBeNull()
    })
  })
})
