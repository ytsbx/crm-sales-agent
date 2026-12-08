import { useEffect, useState } from 'react'

/**
 * 输入即查的统一防抖（2026-12-08 主人：「我输入一个字就要能自动查」）。
 *
 * 列表页的搜索框不再等回车 / 点「查询」：输入停 300ms 就把值放出去触发查询。
 * 300ms 是打字间隔的量级——连续打字时不会每敲一个字打一次接口，
 * 手停下半秒内列表就刷新，感觉上就是「边打边出结果」。
 */
export function useDebouncedValue<T>(value: T, delay = 300): T {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delay)
    return () => clearTimeout(timer)
  }, [value, delay])
  return debounced
}