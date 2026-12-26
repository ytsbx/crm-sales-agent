import { useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { watchPendingQueries } from './pending-queries'

/**
 * 全站数据加载进度线：页面首次取数超过 140ms 才出现在最顶部。
 *
 * 只统计「还没有可用数据」的查询（status === 'pending'）：切换页面、筛选、翻页时
 * 即使接口要等一会儿，顶部也有一条细蓝线告诉用户正在加载；已经渲染完数据后的
 * 后台静默刷新/轮询不计入，避免每 30/60 秒闪一下打扰人。
 */
export default function GlobalLoadingBar() {
  const cache = useQueryClient().getQueryCache()
  const [pending, setPending] = useState(0)
  useEffect(() => watchPendingQueries(cache, setPending), [cache])
  const [visible, setVisible] = useState(false)
  const shownAtRef = useRef(0)

  useEffect(() => {
    if (pending > 0) {
      if (visible) return
      const timer = window.setTimeout(() => {
        shownAtRef.current = Date.now()
        setVisible(true)
      }, 140)
      return () => window.clearTimeout(timer)
    }
    if (!visible) return
    const elapsed = Date.now() - shownAtRef.current
    // 至少停留 320ms，避免接口刚好在显示后马上结束时闪一下就没
    const timer = window.setTimeout(() => setVisible(false), Math.max(0, 320 - elapsed))
    return () => window.clearTimeout(timer)
  }, [pending, visible])

  if (!visible) return null
  return (
    <div className="global-loading-bar" role="progressbar" aria-label="正在加载页面数据">
      <span />
    </div>
  )
}
