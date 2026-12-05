import { useId, useState, type ReactNode } from 'react'
import { Button, Tooltip } from '@douyinfe/semi-ui'
import type { ButtonProps } from '@douyinfe/semi-ui/lib/es/button'

import { distinctReasons } from './blocked-hint-reasons'

export interface GuardedButtonProps extends ButtonProps {
  blockedReasons?: readonly string[]
  action?: string
}

/** 禁用按钮保留原有校验，理由浮在按钮上并支持键盘和触屏。 */
export default function GuardedButton({
  disabled = false, blockedReasons = [], action, children, ...buttonProps
}: GuardedButtonProps) {
  const reasons = distinctReasons(blockedReasons.map((reason) => reason.trim().replace(/[。.]+$/, '')).filter(Boolean))
  const hasHint = disabled && reasons.length > 0
  const button = <Button
    {...buttonProps}
    disabled={disabled}
    style={hasHint ? { ...buttonProps.style, pointerEvents: 'none' } : buttonProps.style}
  >{children}</Button>

  if (!hasHint) return <span className="blocked-hint-click">{button}</span>
  const description = (action ? `还不能${action}：` : '') + reasons.join('；')
  return <DisabledButtonHint description={description}>{button}</DisabledButtonHint>
}

function DisabledButtonHint({ description, children }: { description: string; children: ReactNode }) {
  const id = useId()
  const [mode, setMode] = useState<'hover' | 'focus' | 'pinned' | null>(null)

  return (
    <Tooltip
      trigger="custom"
      position="top"
      showArrow
      closeOnEsc
      visible={mode !== null}
      onVisibleChange={(visible) => { if (!visible) setMode(null) }}
      onClickOutSide={() => setMode(null)}
      content={description}
    >
      <span
        className="blocked-hint-click"
        tabIndex={0}
        aria-describedby={id}
        onPointerEnter={(event) => {
          if (event.pointerType === 'mouse') setMode((current) => current ?? 'hover')
        }}
        onPointerLeave={() => setMode((current) => current === 'hover' ? null : current)}
        onFocus={() => setMode((current) => current === 'pinned' ? current : 'focus')}
        onBlur={() => setMode((current) => current === 'focus' ? null : current)}
        onClick={(event) => {
          event.stopPropagation()
          setMode((current) => current === 'pinned' ? null : 'pinned')
        }}
        onKeyDown={(event) => {
          if (event.key === 'Escape' && mode !== null) {
            event.stopPropagation()
            setMode(null)
          }
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault()
            event.stopPropagation()
            setMode((current) => current === 'pinned' ? null : 'pinned')
          }
        }}
      >
        {children}
        <span hidden id={id}>{description}</span>
      </span>
    </Tooltip>
  )
}
