import type { CSSProperties, ReactNode } from 'react'
import { Toast } from '@douyinfe/semi-ui'
import {
  blockedReasons as collectReasons,
  blockedToastText,
  distinctReasons,
  type BlockedReason,
} from './blocked-hint-reasons'

/**
 * 表单或数据区域的独立阻塞说明。有明确按钮可作为提示锚点时，使用 GuardedButton。
 */
export default function BlockedHint({
  reasons,
  blocked,
  action,
  style,
  compact = false,
}: {
  /** 已经算好的原因文案；空数组 = 不渲染任何东西。 */
  reasons?: readonly string[]
  /**
   * 也可以直接把「条件 → 文案」传进来，由组件取出没满足的那些
   * （判据在 `blocked-hint-reasons.ts`，那边有单测）。两种写法二选一。
   */
  blocked?: readonly BlockedReason[] | null
  /**
   * 被禁用的是哪个动作，用来起头，例如「建立订单草稿」→
   * 「还不能建立订单草稿：…」。不传就不写这句头。
   */
  action?: string
  style?: CSSProperties
  /**
   * **紧凑模式**：一行小字，去掉底色/内边距/项目符号。
   *
   * 默认的块状样式是给**弹窗底部**那种宽松地方用的（12px 上边距 + 警示底色 +
   * 内边距 + 项目符号）。放进紧凑的**表单行/工具栏**里就太占地了 ——
   * 主人 2026-10-16 截图（打样「产品名称 + 数量 + 添加」那一行）：
   * 「红色这一块占着那么一大块空白，不美观」。
   *
   * 紧凑模式用于独立的行内说明。
   */
  compact?: boolean
}): ReactNode {
  const unique = distinctReasons(
    (reasons ? [...reasons] : collectReasons(blocked)).filter((text) => text.trim() !== ''),
  )
  if (unique.length === 0) return null
  if (compact) {
    return (
      <div
        className="blocked-hint-compact"
        style={style}
        aria-live="polite"
        data-blocked-hint="1"
      >
        {/* 紧凑模式把"要做什么"压成一句话：多条原因用顿号连起来，不列项目符号 */}
        {action ? `还不能${action}：` : ''}
        {unique.join('；')}
      </div>
    )
  }
  return (
    <div className="blocked-hint" style={style} aria-live="polite" data-blocked-hint="1">
      <div className="blocked-hint-lead">{action ? `还不能${action}，原因：` : '暂时不能继续，原因：'}</div>
      <ul className="blocked-hint-list">
        {unique.map((text) => (
          <li key={text}>{text}</li>
        ))}
      </ul>
    </div>
  )
}

/**
 * 第 ② 条「点一下要有反应」的实现钩子。
 *
 * Semi 的按钮禁用走的是**原生 `disabled` 属性**，浏览器对原生禁用控件
 * **根本不派发点击事件** —— 所以光在按钮外面包一层容器是收不到点击的。
 * 判例里的破法是：禁用态给按钮加 `style={{ pointerEvents: 'none' }}`，
 * 按钮对点击透明，落点变成外层容器，容器上的 onClick 才接得住
 * （`PriceCenterPage.tsx:886-889` 有完整说明；`disabled-hint-click` 这个
 * className 就是给那种容器用的，见 index.css）。
 *
 * 用法（外层容器接点击，按钮自己透明）：
 *
 * ```tsx
 * const notifyBlocked = useBlockedNotify(reasons, '建立订单草稿')
 * <div className="blocked-hint-click" onClick={notifyBlocked}>
 *   <Button disabled={blocked} style={blocked ? { pointerEvents: 'none' } : undefined}
 *     onClick={run}>建立订单草稿</Button>
 * </div>
 * ```
 *
 * 返回的函数的两个性质：
 * - 按钮**本来就能点**时调用它 → 什么都不做（不发提示、不吞事件）。
 *   可用态下点击会冒泡到容器，这一次必须放过去，否则就变成「能点也不响应」。
 * - 光标：由 `.blocked-hint-click` 的 CSS 处理（可点态 `pointer`、禁用态 `not-allowed`），
 *   页面不用自己写 `cursor`。
 */
export function useBlockedNotify(reasons: readonly string[], action?: string): () => void {
  return () => {
    const text = blockedToastText(reasons, action)
    // 空串 = 没有原因（按钮本来能点）：这时绝不能发提示条，
    // 否则可用态的冒泡会被弹一句莫名其妙的警告。
    if (!text) return
    Toast.warning(text)
  }
}
