import { useEffect, useRef, useState } from 'react'
import { Modal } from '@douyinfe/semi-ui'
import { usePermissions } from '../../shared/hooks/permissions'
import { isSafeExternalUrl } from '../../shared/safe-url'
import type { SkuOverview } from '../../shared/types'
import { useImageUrl } from './InsightImages'
import ProductPhotoUpload, { acceptsPhoto, useCover, usePhotoAccess } from './ProductPhotoUpload'
import { skuCodeLabel } from './skuCodeLabel'
import './sku-photo.css'

export type SkuPhotoItem = Pick<SkuOverview, 'id' | 'color' | 'name' | 'source_image_url' | 'display_photo_id' | 'real_photo_id'
  | 'has_crm_cover' | 'main_image_url' | 'main_image_code' | 'product_image_url'> & {
    code: string; style_code?: string; size_label?: string
  }

type Props = { row: SkuOverview; readOnly?: false } | { row: SkuPhotoItem; readOnly: true }

export default function SkuPhoto(props: Props) {
  const { row, readOnly } = props
  const code = readOnly ? row.code : skuCodeLabel(row)
  const { can } = usePermissions()
  const canEdit = usePhotoAccess()
  const [preview, setPreview] = useState(false)
  const [broken, setBroken] = useState<string[]>([])
  const photo = useRef<HTMLDivElement>(null)
  const [visible, setVisible] = useState(() => !readOnly || typeof IntersectionObserver === 'undefined')
  const localId = row.display_photo_id || (readOnly && !row.has_crm_cover && row.real_photo_id)

  // 外部图由浏览器懒加载，需鉴权的文件只在接近可见区域时请求。
  useEffect(() => {
    if (visible || !(localId || row.has_crm_cover) || !photo.current) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) setVisible(true)
    }, { rootMargin: '120px' })
    observer.observe(photo.current)
    return () => observer.disconnect()
  }, [visible, localId, row.has_crm_cover])

  const available = (url?: string | null) => url && isSafeExternalUrl(url) && !broken.includes(url) ? url : ''
  const direct = available(row.source_image_url)
  const local = !direct && can('file:view') && localId
  const cover = !local && !direct && row.has_crm_cover && can('file:view')
  const coverUrl = useCover(cover && visible ? 'skus/' + row.id : undefined)
  const main = !direct && !local && !cover && available(row.main_image_url)
  const source = useImageUrl(local && visible ? 'file:' + local : direct || main || '')
  const primary = cover ? coverUrl : source.url
  const failed = (cover ? coverUrl === 'error' : source.failed) || (!!primary && broken.includes(primary))
  const loading = !failed && (cover || local) && !primary
  // 款式图不代表当前颜色，只在只读预览时带来源标识展示。
  const style = readOnly && !loading && (!primary || failed) && available(row.product_image_url)
  const url = style || (!failed && primary) || ''
  const canUpload = !readOnly && canEdit && (row.sku_type === 'bundle'
    ? !local && !row.source_image_url && !row.has_crm_cover && !!row.jst_bundle_code
    : acceptsPhoto(row, row.jst_style_code))
  const origin = style ? '款式图' : cover ? 'CRM 组合图' : main ? '主品图 · ' + row.main_image_code : local ? 'CRM 实拍图' : '聚水潭商品图'
  const label = url ? origin + ' · 查看图片' : canUpload ? '暂无图片 · 点击补图' : '暂无图片'
  const badge = style ? '款式图' : main ? '主品图' : local && !readOnly ? '实拍图' : ''
  return <div ref={photo} className={readOnly ? 'sku-preview-photo' : 'sku-photo'} onClick={e => e.stopPropagation()}
    onMouseDown={e => { if (preview) e.stopPropagation() }}
    onKeyDown={e => {
      if (preview && e.key === 'Escape') { e.stopPropagation(); setPreview(false) }
    }}>
    <button type="button" title={label} aria-label={label + ' ' + code} disabled={!!loading || (!url && !canUpload)}
      onClick={() => setPreview(true)}>
      {url ? <img src={url} alt={row.name || code} loading="lazy" referrerPolicy="no-referrer"
        onError={() => setBroken(previous => [...previous, url])} /> : loading ? '…' :
        <span className="sku-empty-photo">{failed || broken.length ? '加载失败' : canUpload ? '＋补图' : '暂无图片'}</span>}
    </button>
    {url && badge && <small>{badge}</small>}
    {preview && <Modal visible title={code + ' · ' + (row.name || '商品图片')} footer={null} width={560}
      style={{maxWidth:'94vw'}} bodyStyle={{maxHeight:'70vh',overflow:'auto'}} onCancel={() => setPreview(false)}>
      {url && <>
        <p>{origin}</p>
        <img src={url} alt={code} referrerPolicy="no-referrer" style={{width:'100%',maxHeight:'45vh',objectFit:'contain'}}/>
      </>}
      {canUpload && <ProductPhotoUpload sku={row} close={() => setPreview(false)} />}
    </Modal>}
  </div>
}

export function SkuSummary({item, compact, inputId, dimensions}: {
  item: SkuPhotoItem | SkuOverview; compact?: boolean; inputId?: string; dimensions?: string
}) {
  const row = 'code' in item ? item : { ...item, code: skuCodeLabel(item) }
  const { name, code, color } = row
  const info = <>
    {dimensions && <span className="packing-dimensions">已保存内箱　{dimensions}</span>}
    {name && <span className="sku-summary-name">{name}</span>}
    {'style_code' in row && row.style_code && <span className="sku-summary-style">
      款号 {row.style_code}{row.size_label && '　商品尺寸 ' + row.size_label}
    </span>}
    <span className="sku-summary-code">{code}{color && !name?.includes(color) && ' · ' + color}</span>
  </>
  return <div className={compact ? 'sku-summary sku-summary-compact' : 'sku-summary'}>
    <SkuPhoto readOnly row={row} />
    {inputId ? <label htmlFor={inputId}>{info}</label> : <div>{info}</div>}
  </div>
}
