import type { ReactNode } from 'react'

/**
 * 统一的页面头：标题 + 副标题 + 右侧操作区。
 *
 * 对齐参考稿风格：标题直接落在页面底色上（不再带模块图标块和卡片渐变），
 * 页面不自己写标题样式，只描述内容。
 */
export default function PageHeader({
  title,
  subtitle,
  extra,
  className,
}: {
  /** 纯文字标题，或「标题 + 状态标签」这样的组合（工作台要用）。 */
  title: ReactNode
  subtitle?: ReactNode
  extra?: ReactNode
  /** 需要窄屏特殊排布的页面挂自己的响应式钩子（工作台的 wb-greeting）。 */
  className?: string
}) {
  return (
    <div className={className ? `page-header ${className}` : 'page-header'}>
      <div className="page-header-title">
        <div className="page-header-copy">
          <h2 className="page-title">{title}</h2>
          {subtitle && <span className="page-header-divider" aria-hidden="true" />}
          {subtitle && <p className="page-subtitle">{subtitle}</p>}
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