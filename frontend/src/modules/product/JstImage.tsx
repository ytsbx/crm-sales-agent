import { useState, type CSSProperties } from 'react'

interface Props {
  src?: string | null
  alt: string
  style?: CSSProperties
  fallbackStyle?: CSSProperties
  fallbackText?: string
  className?: string
}

/**
 * 聚水潭来源图：加载失败时显示占位，不把浏览器默认的裂图标留给用户。
 *
 * 聚水潭的图片地址会失效（源文件 404），但同步侧只能保证地址格式正确。
 * 这一层只负责展示兜底；真正"坏图不覆盖好图"在同步侧处理。
 */
export default function JstImage({
  src,
  alt,
  style,
  fallbackStyle,
  fallbackText = '图片已失效',
  className,
}: Props) {
  // 用"哪一张图失败了"而不是布尔值：src 一换，failed 自动不再匹配，
  // 不需要在 effect 里同步 setState，也不会把新图误挡在占位后面。
  const [failedSrc, setFailedSrc] = useState<string | null>(null)
  const failed = !!src && failedSrc === src

  if (!src || failed) {
    return (
      <span
        role="img"
        aria-label={fallbackText}
        title={fallbackText}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          boxSizing: 'border-box',
          border: '1px dashed var(--crm-outline)',
          borderRadius: 6,
          background: 'rgba(0, 0, 0, 0.02)',
          color: 'var(--crm-text-3)',
          fontSize: 12,
          lineHeight: 1.4,
          textAlign: 'center',
          ...fallbackStyle,
        }}
      >
        {fallbackText}
      </span>
    )
  }

  return (
    <img
      src={src}
      alt={alt}
      className={className}
      loading="lazy"
      referrerPolicy="no-referrer"
      style={style}
      onError={() => setFailedSrc(src)}
    />
  )
}
