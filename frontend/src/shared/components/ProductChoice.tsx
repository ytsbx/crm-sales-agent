import { useState, type ReactNode } from 'react'
import './product-choice.css'

type Photo = { src?: string | null; references?: string[] }

export function ProductChoice({ src, references, children }: Photo & { children: ReactNode }) {
  const urls = [...new Set([src, ...(references ?? [])].filter((v): v is string => !!v?.trim()))]
  return <ChoiceContent key={JSON.stringify(urls)} urls={urls} primary={src && references?.includes(src) ? null : src}>{children}</ChoiceContent>
}

function ChoiceContent({ urls, primary, children }: { urls: string[]; primary?: string | null; children: ReactNode }) {
  const [index, setIndex] = useState(0)
  const src = urls[index]
  return <span className="crm-product-choice">
    <span className="crm-choice-image" aria-hidden="true">
      <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round">
        <path d="M3 7.5 12 3l9 4.5v9L12 21l-9-4.5zM3 7.5l9 4.5 9-4.5M12 12v9M7.5 5.25l9 4.5"/>
      </svg>
      {src && <img key={src} src={src} loading="lazy" decoding="async" referrerPolicy="no-referrer" alt=""
        onError={() => setIndex(index + 1)} />}
      {src && src !== primary && <span className="crm-choice-caption">参考图</span>}
    </span>
    <span className="crm-choice-copy" title={typeof children === 'string' ? children : undefined}>{children}</span>
  </span>
}
