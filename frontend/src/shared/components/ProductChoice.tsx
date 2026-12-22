import { useState, type ReactNode } from 'react'
import './product-choice.css'

type Photo = { src?: string | null; references?: string[] }

export function ProductChoice({ src, children }: Photo & { children: ReactNode }) {
  const [broken, setBroken] = useState<string | null>(null)
  const show = src?.trim() && src !== broken
  return <span className="crm-product-choice">
    <span className="crm-choice-image">
      {show ? <img key={src} src={src ?? undefined} loading="lazy" decoding="async" referrerPolicy="no-referrer" alt=""
        onError={() => setBroken(src ?? null)} /> : <span className="crm-choice-empty">暂无图片</span>}
    </span>
    <span className="crm-choice-copy" title={typeof children === 'string' ? children : undefined}>{children}</span>
  </span>
}
