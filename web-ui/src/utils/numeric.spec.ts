import { describe, expect, it } from 'vitest'

import { extent } from './numeric'

describe('extent', () => {
  it('returns the minimum and maximum in one pass', () => {
    expect(extent([3, -1, 7, 2])).toEqual({ min: -1, max: 7 })
  })

  it('honours the seed and ignores non-finite values', () => {
    expect(extent([1, Number.NaN, Infinity, 4], 0)).toEqual({ min: 0, max: 4 })
    expect(extent([-5, -2], 0)).toEqual({ min: -5, max: 0 })
  })

  it('handles very large iterables without spreading arguments', () => {
    const many = function* (): Iterable<number> {
      for (let index = 0; index < 200_000; index += 1) yield index
    }
    expect(extent(many())).toEqual({ min: 0, max: 199_999 })
  })
})
