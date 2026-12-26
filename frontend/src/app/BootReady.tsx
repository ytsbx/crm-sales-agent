import { useLayoutEffect } from 'react'

/** 主样式就绪后才挂载。等待 React 提交首屏，再给浏览器两帧绘制时间。 */
export function BootReady({ onReady }: { onReady: () => void }) {
  useLayoutEffect(() => {
    let settled = false
    function cancel() {
      settled = true
      window.cancelAnimationFrame(frame)
      window.clearTimeout(fallback)
    }
    function finish() {
      if (settled) return
      cancel()
      onReady()
    }
    // 后台标签页可能暂停所有动画帧，此时也应解除已经完成的启动遮罩。
    const fallback = window.setTimeout(finish, 300)
    let frame = window.requestAnimationFrame(() => {
      if (!settled) frame = window.requestAnimationFrame(finish)
    })
    return cancel
  }, [onReady])
  return null
}
