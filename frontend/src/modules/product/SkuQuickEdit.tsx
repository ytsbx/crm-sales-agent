import { useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Modal, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { uploadFile } from '../../shared/api/file'
import { usePermissions } from '../../shared/hooks/permissions'
import type { SkuOverview } from '../../shared/types'
import { fileToken, useImageUrl } from './InsightImages'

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
  const [broken, setBroken] = useState<string[]>([])
  const external = row.source_image_url || (!row.supplement_image_id && row.product_image_url) || ''
  const local = row.supplement_image_id ? fileToken(row.supplement_image_id) : ''
  const src = external && !broken.includes(external) ? external : local
  const {url, failed} = useImageUrl(src)
  const show = url && !broken.includes(url) && (src === local ? url.startsWith('blob:') : url === src)
  const canUpload = can('product:manage') && can('file:manage') && can('file:view')
  async function upload(file?: File) {
    if (!file || busy) return
    if (!['image/jpeg','image/png','image/webp'].includes(file.type) || file.size > 10*1024*1024) {
      Toast.error('请选择 10 MB 以内的 JPG、PNG 或 WebP 图片')
      return
    }
    setBusy(true)
    try {
      await uploadFile(file, {businessType:'sku', businessId:row.id, category:'sku_photo'})
      await refresh()
      Toast.success('已补充 CRM 图片')
    } catch (e) {
      Toast.error(e instanceof Error ? e.message : '上传失败')
    } finally { setBusy(false) }
  }
  const loading = busy || (src && !url && !failed)
  const label = show ? '放大预览' : canUpload ? '上传 CRM 图片' : '暂无图片，需产品和文件管理权限才能上传'
  return <div className="sku-photo" onClick={e => e.stopPropagation()}>
    <button type="button" title={label} aria-label={label + row.sku_code} disabled={!!loading || (!show && !canUpload)}
      onClick={() => show ? setPreview(true) : input.current?.click()}>
      {show ? <img src={url} alt={row.name || row.sku_code} loading="lazy" referrerPolicy="no-referrer"
        onError={() => setBroken(old => [...old,url])} /> : loading ? '…' : canUpload ? '+ 图片' : '暂无'}
    </button>
    <input ref={input} type="file" hidden accept="image/jpeg,image/png,image/webp" onChange={e => {
      void upload(e.target.files?.[0])
      e.target.value = ''
    }}/>
    {preview && show && <Modal visible title={row.name || row.sku_code} footer={null} width={760}
      style={{maxWidth:'95vw'}} onCancel={() => setPreview(false)}>
      <img src={url} alt={row.sku_code} referrerPolicy="no-referrer" style={{width:'100%',maxHeight:'72vh',objectFit:'contain'}}/>
    </Modal>}
  </div>
}

type Group = 'bulk' | 'express' | 'carton' | 'carton_qty' | 'unit_gross_weight'
export function QuickCell({row,group,children}: {row:SkuOverview;group:Group;children:ReactNode}) {
  const {can} = usePermissions()
  const refresh = useRefreshSku()
  const [edit,setEdit] = useState<{values:string[];original:(string|null)[]}|null>(null)
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const size = group !== 'carton_qty' && group !== 'unit_gross_weight'
  const fields = size ? ['length','width','height'].map(k => group+'_'+k) : [group]
  const restricted = group === 'express' || group === 'unit_gross_weight'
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
  async function save() {
    if (!edit || busy) return
    const values = edit.values.map(v => v.trim())
    const precision = group === 'carton_qty' ? 0 : size ? 4 : 3
    if (values.some(v => !/^\d+(\.\d+)?$/.test(v) || !(Number(v)>0) || !Number.isFinite(Number(v)) ||
      (v.split('.')[1]?.length ?? 0)>precision)) {
      setError(size ? '请填写正数长宽高（cm）' : precision ? '毛重须为正数，最多三位小数' : '请填正整数')
      return
    }
    const patch = Object.fromEntries(fields.map((k,i) => [k,size ? Number((Number(values[i])*10).toFixed(3)) : Number(values[i])]))
    const expected_fields = Object.fromEntries(fields.map((k,i) => [k,edit.original[i]]))
    setBusy(true)
    try {
      await api.patch('/skus/'+row.id+(restricted ? '' : '/packaging'), {...patch,expected_fields})
      setEdit(null)
      await refresh()
      Toast.success('已保存')
    } catch(e) { setError(e instanceof Error ? e.message : '保存失败，请刷新重试') }
    finally { setBusy(false) }
  }
  if (restricted && !can('product:manage')) return <div title="需要产品管理权限">{children}</div>
  if (!edit) return <button type="button" className="sku-quick-value" title="双击修改，或按 Enter 编辑"
    onDoubleClick={start} onKeyDown={e => { if(e.key==='Enter') {e.preventDefault();start()} }}>{children}</button>
  return <div className="sku-quick-form" onKeyDown={e => {
    if(e.nativeEvent.isComposing) return
    if(e.key==='Escape' && !busy) setEdit(null)
    if(e.key==='Enter' && e.target instanceof HTMLInputElement) {e.preventDefault();void save()}
  }}>
    <div>{fields.map((k,i) => <input key={k} autoFocus={i===0} disabled={busy} inputMode="decimal"
      aria-label={label[i]} placeholder={label[i]} value={edit.values[i]} onChange={e => {
        const values = [...edit.values];values[i]=e.target.value;setEdit({...edit,values});setError('')
      }}/>)}</div>
    {error && <small role="alert">{error}</small>}
    <button type="button" disabled={busy} onClick={() => void save()}>保存</button>
    <button type="button" disabled={busy} onClick={() => setEdit(null)}>取消</button>
  </div>
}
