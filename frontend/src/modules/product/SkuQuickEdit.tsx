import { useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { IconEdit } from '@douyinfe/semi-icons'
import { Button, Modal, Popover, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import type { SkuOverview } from '../../shared/types'
import ImageGallery from '../../shared/components/ImageGallery'
import { isSafeExternalUrl } from '../../shared/safe-url'
import { useImageUrl } from './InsightImages'

function useRefreshSku() {
  const cache = useQueryClient()
  return () => Promise.all(['sku-overview', 'product-skus', 'sku-images', 'business-files'].map(
    key => cache.invalidateQueries({ queryKey: [key] })))
}

export function SkuPhoto({row}: {row: SkuOverview}) {
  const {can} = usePermissions()
  const input = useRef<HTMLInputElement>(null)
  const refresh = useRefreshSku()
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState(false)
  const canEdit = can('product:manage') && can('file:manage') && can('file:view')
  const local = can('file:view') && row.display_photo_id
  const reference = !local && !row.source_image_url && !!row.product_image_url
  const src = local ? 'file:' + local : row.source_image_url || row.product_image_url || ''
  const {url, failed} = useImageUrl(src)
  const [broken, setBroken] = useState(false)
  const show = url && !broken
  const canUpload = !row.source_image_url && !row.product_image_url && !!row.jst_id
    && !!row.jst_style_code && row.sku_type === 'single' && canEdit
  async function upload(file?: File) {
    if (!file || busy) return
    if (!['image/jpeg','image/png','image/webp'].includes(file.type) || file.size > 10*1024*1024) {
      Toast.error('请选择 10 MB 以内的 JPG、PNG 或 WebP 图片')
      return
    }
    if (!window.confirm('将图片作为公开商品图回传到聚水潭 SKU ' + row.sku_code + '？请确认图片不含内部资料')) return
    setBusy(true)
    try {
      const form = new FormData()
      form.append('file', file)
      await api.post('/skus/' + row.id + '/jst-photo', form, { params: { code: row.sku_code }, timeout: 50000 })
      await refresh()
      Toast.success('聚水潭已确认 SKU 图片')
    } catch (e) {
      Toast.error(e instanceof Error ? e.message : '上传失败')
    } finally { setBusy(false) }
  }
  const loading = busy || ((local || isSafeExternalUrl(src)) && !url && !failed)
  const origin = local ? 'CRM 实拍图' : reference ? '款式参考图' : '聚水潭商品图'
  const label = show ? origin + ' · 查看图片' : canEdit ? '补充图片' : '暂无图片'
  return <div className="sku-photo" onClick={e => e.stopPropagation()}>
    <button type="button" title={label} aria-label={label + row.sku_code} disabled={!!loading || (!show && !canEdit)}
      onClick={() => setPreview(true)}>
      {show ? <img src={url} alt={row.name || row.sku_code} loading="lazy" referrerPolicy="no-referrer"
        onError={() => setBroken(true)} /> : loading ? '…' : canEdit ? '+ 图片' : '暂无'}
    </button>
    {show && (reference || local) && <small>{reference ? '款式参考' : '实拍图'}</small>}
    <input ref={input} type="file" hidden accept="image/jpeg,image/png,image/webp" onChange={e => {
      void upload(e.target.files?.[0])
      e.target.value = ''
    }}/>
    {preview && <Modal visible title={row.sku_code + ' · ' + (row.name || '商品图片')} footer={null} width={720}
      style={{maxWidth:'95vw'}} onCancel={() => setPreview(false)}>
      {show && <>
        <p>{origin}{reference ? '，实际规格请以商品编码为准' : ''}</p>
        <img src={url} alt={row.sku_code} referrerPolicy="no-referrer" style={{width:'100%',maxHeight:'45vh',objectFit:'contain'}}/>
      </>}
      {canEdit && <>
        <p>CRM 展示图 · 最新上传的图片优先展示，仅用于本商品，不回传聚水潭</p>
        <ImageGallery businessType="sku" businessId={row.id} category="sku_display" />
        {canUpload && <Button theme="outline" loading={busy} onClick={() => input.current?.click()}>另选图片回传聚水潭</Button>}
      </>}
    </Modal>}
  </div>
}

type Group = 'bulk' | 'carton' | 'carton_qty' | 'unit_gross_weight'
export function QuickCell({row,group,children}: {row:SkuOverview;group:Group;children:ReactNode}) {
  const {can} = usePermissions()
  const refresh = useRefreshSku()
  const [edit,setEdit] = useState<{values:string[];original:(string|null)[]}|null>(null)
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const size = group !== 'carton_qty' && group !== 'unit_gross_weight'
  const fields = size ? ['length','width','height'].map(k => group+'_'+k) : [group]
  const restricted = group === 'unit_gross_weight'
  const label = size ? ['长','宽','高'] : [group === 'carton_qty' ? '装箱数' : '单件毛重']
  function start() {
    if (edit) return
    const original = fields.map(key => {
      const v = row[key as keyof SkuOverview]
      return v == null ? null : String(v)
    })
    setError('')
    setEdit({original,values:original.map(v => v == null ? '' : size ? String(Number((Number(v)/10).toFixed(4))) : v)})
  }
  const hasSize = size && !!edit?.original.some(v => v !== null)
  const clearing = hasSize && edit?.values.every(v => !v.trim())
  async function save() {
    if (!edit || busy) return
    const values = edit.values.map(v => v.trim())
    const precision = group === 'carton_qty' ? 0 : size ? 4 : 3
    if (!clearing && values.some(v => !/^\d+(\.\d+)?$/.test(v) || !(Number(v)>0) || !Number.isFinite(Number(v)) ||
      (v.split('.')[1]?.length ?? 0)>precision)) {
      setError(size ? '长宽高须全部填正数（cm）或全部留空清除' : precision ? '毛重须为正数，最多三位小数' : '请填正整数')
      return
    }
    const patch = Object.fromEntries(fields.map((k,i) => [k,clearing ? null : size ? Number((Number(values[i])*10).toFixed(3)) : Number(values[i])]))
    const expected_fields = Object.fromEntries(fields.map((k,i) => [k,edit.original[i]]))
    setBusy(true)
    try {
      await api.patch('/skus/'+row.id+(restricted ? '' : '/packaging'), {...patch,expected_fields})
      setEdit(null)
      await refresh()
      Toast.success(clearing ? title + '已清空' : '已保存')
    } catch(e) { setError(e instanceof Error ? e.message : '保存失败，请刷新重试') }
    finally { setBusy(false) }
  }
  const title = {bulk:'内箱箱规', carton:'外箱箱规', carton_qty:'装箱数', unit_gross_weight:'单件毛重'}[group]
  const unit = size ? 'cm' : group === 'carton_qty' ? '件' : 'kg'
  const reference = group === 'unit_gross_weight' ? row.manual_fields?.packaging_reference : null
  const hint = reference ? `标配重量 ${reference.standard_kg} kg · ${reference.sheet} 第 ${reference.row} 行` : ''
  const empty = children === '—'
  if (restricted && !can('product:manage')) {
    return <span className={empty ? 'sku-muted' : ''} title={hint || '需要产品管理权限'}>{children}</span>
  }
  const trigger = (
    <button type="button" className={'sku-quick-value' + (empty ? ' sku-muted' : '')}
      aria-label={`编辑${title} ${row.sku_code}`} aria-expanded={!!edit}
      title={hint || `点击编辑${title}`} onClick={start}>
      {children}<IconEdit size="small" />
    </button>
  )
  if (!edit) return trigger
  function cancel() { if (!busy) setEdit(null) }
  return (
    <Popover trigger="custom" visible position="bottom" showArrow={false} onClickOutSide={cancel}
      content={
        <div className="sku-edit-panel" role="dialog" aria-label={title} onKeyDown={e => {
          if (e.nativeEvent.isComposing) return
          if (e.key === 'Escape') cancel()
          if (e.key === 'Enter' && e.target instanceof HTMLInputElement) { e.preventDefault(); void save() }
        }}>
          <strong>编辑{title}</strong>
          <div className="sku-edit-product" title={row.name || row.sku_code}>{row.sku_code} · {row.name}</div>
          <div className="sku-edit-fields">
            {fields.map((k,i) => <label key={k}>
              {size ? label[i] : group === 'carton_qty' ? '每箱数量' : '含包装重量'}
              <span>
                <input autoFocus={i===0} disabled={busy} inputMode={group==='carton_qty'?'numeric':'decimal'}
                  aria-label={label[i]} placeholder="请输入" value={edit.values[i]} onFocus={e => e.target.select()}
                  onChange={e => {
                    const values = [...edit.values]
                    values[i] = e.target.value
                    setEdit({...edit,values})
                    setError('')
                  }}/>
                {unit}
              </span>
            </label>)}
          </div>
          {hint && <div className="sku-edit-product">{hint}</div>}
          {error && <div role="alert">{error}</div>}
          <div className="sku-edit-actions">
            <Button type="tertiary" theme="borderless" disabled={busy} onClick={cancel}>取消</Button>
            <Button theme="solid" loading={busy} onClick={() => void save()}>保存</Button>
          </div>
        </div>
      }>
      {trigger}
    </Popover>
  )
}
