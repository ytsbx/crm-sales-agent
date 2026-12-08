import type { ProductBundle } from '../../shared/api/product'

/** 聚水潭数量可能是 "2.000"，页面上只留人看得懂的部分。 */
export function bundleQuantityText(value: string) {
  return value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
}

/** 套装没有图时用立方体占位；列表和详情共用同一套视觉。 */
export function BundleCover({ bundle, size = 44 }: { bundle: ProductBundle; size?: number }) {
  return (
    <span className="product-thumb" style={{ width: size, height: size }} aria-hidden>
      <svg className="product-thumb-placeholder" viewBox="0 0 24 24" fill="none"
        stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 8l-9-5-9 5 9 5 9-5z" />
        <path d="M3 8v8l9 5 9-5V8" />
        <path d="M12 13v8" />
      </svg>
      {bundle.source_image_url && (
        <img
          src={bundle.source_image_url}
          alt=""
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={(event) => { event.currentTarget.style.display = 'none' }}
        />
      )}
    </span>
  )
}
