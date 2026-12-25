import type { ComponentType, ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { IconFile } from '@douyinfe/semi-icons'

import { MENU_ACCENT, matchMenu } from '../../app/menu'

/**
 * 统一的页面头：标题 + 副标题 + 右侧操作区。
 *
 * 各页面都用它，改一处全局统一——这就是"设计规范落进代码"的落点：
 * 页面不自己写标题样式，只描述内容。
 */
export default function PageHeader({
  title,
  subtitle,
  extra,
  className,
  icon,
  accentKey,
}: {
  /** 纯文字标题，或「标题 + 状态标签」这样的组合（工作台要用）。 */
  title: ReactNode
  subtitle?: ReactNode
  extra?: ReactNode
  /** 需要窄屏特殊排布的页面挂自己的响应式钩子（工作台的 wb-greeting）。 */
  className?: string
  /** 不在左侧菜单里的页面可显式指定图标和模块识色，默认用通用文件图标。 */
  icon?: ComponentType
  accentKey?: string
}) {
  const { pathname } = useLocation()
  const menu = matchMenu(pathname)
  // 非左侧菜单内的页面（算价、生成合同等）也用同一个通用图标占位，
  // 避免有的页头带图标、有的页头空一块导致左右对齐不一致。
  const Icon = icon ?? menu?.icon ?? IconFile
  // 每个模块一个识别色：换页时标题图标跟着变，才知道"这是另一个模块"。
  const accent = accentKey && MENU_ACCENT[accentKey]
    ? MENU_ACCENT[accentKey]
    : menu ? MENU_ACCENT[menu.key] : undefined

  return (
    <div
      className={className ? `page-header ${className}` : 'page-header'}
      style={{
        display: 'flex',
        alignItems: 'flex-start',
        justifyContent: 'space-between',
        gap: 'var(--crm-space-4)',
        marginBottom: 'var(--crm-space-4)',
      }}
    >
      <div className="page-header-title">
        <span
          className="page-header-icon"
          aria-hidden="true"
          style={accent ? { color: accent.fg, background: accent.bg } : undefined}
        >
          <Icon />
        </span>
        <div className="page-header-copy">
          <h2 className="page-title">{title}</h2>
          {subtitle && (
            <p className="page-subtitle" style={{ marginBottom: 0 }}>
              {subtitle}
            </p>
          )}
        </div>
      </div>
      {extra && (
        <div className="page-header-actions">
          {extra}
        </div>
      )}
    </div>
  )
}
