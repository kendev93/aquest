/** 用一次遍历求极值，避免 `Math.min(...values)` 在大数组上爆调用栈。 */
export function extent(
  values: Iterable<number>,
  seed?: number,
): { min: number; max: number } {
  let min = seed ?? Infinity
  let max = seed ?? -Infinity
  for (const value of values) {
    if (!Number.isFinite(value)) continue
    if (value < min) min = value
    if (value > max) max = value
  }
  return { min, max }
}
