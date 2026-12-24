import { usePackingLinks, PackingChoices, Impact, impactText } from './PackingLinks'
import { skuCodeLabel } from './skuCodeLabel'
import { useState, type ReactNode } from 'react'
import { IconEdit } from '@douyinfe/semi-icons'
import { Button, Modal, Popover, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Sku, SkuOverview } from '../../shared/types'
import ProductPhotoUpload, { acceptsPhoto, usePhotoAccess, useCover } from './ProductPhotoUpload'
import { isSafeExternalUrl } from '../../shared/safe-url'
import { useImageUrl } from './InsightImages'

export function SkuPhoto({row}: {row: SkuOverview}) {
  const {can} = usePermissions()
  const [preview, setPreview] = useState(false)
  const canEdit = usePhotoAccess()
  const local = !row.source_image_url && can('file:view') && row.display_photo_id
  const cover = !local && !row.source_image_url && row.has_crm_cover && can('file:view')
  const coverUrl = useCover(cover ? 'skus/' + row.id : undefined)
  const src = local ? 'file:' + local : row.source_image_url || row.main_image_url || ''
  const external = useImageUrl(src)
  const url = cover ? (coverUrl === 'error' ? '' : coverUrl) : external.url
  const failed = cover ? coverUrl === 'error' : external.failed
  const [broken, setBroken] = useState(false)
  const show = url && !broken
  const canUpload = canEdit && (row.sku_type === 'bundle'
    ? !local && !row.source_image_url && !row.has_crm_cover && !!row.jst_bundle_code
    : acceptsPhoto(row, row.jst_style_code))
  const loading = (cover || local || isSafeExternalUrl(src)) && !url && !failed
  const origin = cover ? 'CRM 组合图' : row.main_image_url ? '主品图 · ' + row.main_image_code : local ? 'CRM 实拍图' : '聚水潭商品图'
  const label = show ? origin + ' · 查看图片' : canUpload ? '暂无图片 · 点击补图' : '暂无图片'
  return <div className="sku-photo" onClick={e => e.stopPropagation()}>
    <button type="button" title={label} aria-label={label + skuCodeLabel(row)} disabled={!!loading || (!show && !canUpload)}
      onClick={() => setPreview(true)}>
      {show ? <img src={url} alt={row.name || skuCodeLabel(row)} loading="lazy" referrerPolicy="no-referrer"
        onError={() => setBroken(true)} /> : loading ? '…' : <span className="sku-empty-photo">{failed || broken ? '加载失败' : canUpload ? '＋补图' : '暂无图片'}</span>}
    </button>
    {show && row.main_image_url && <small>主品图</small>}
    {show && local && <small>实拍图</small>}
    {preview && <Modal visible title={skuCodeLabel(row) + ' · ' + (row.name || '商品图片')} footer={null} width={560}
      style={{maxWidth:'94vw'}} bodyStyle={{maxHeight:'70vh',overflow:'auto'}} onCancel={() => setPreview(false)}>
      {show && <>
        <p>{origin}</p>
        <img src={url} alt={skuCodeLabel(row)} referrerPolicy="no-referrer" style={{width:'100%',maxHeight:'45vh',objectFit:'contain'}}/>
      </>}
      {canUpload && <ProductPhotoUpload sku={row} close={() => setPreview(false)} />}
    </Modal>}
  </div>
}

type Group = 'bulk' | 'carton' | 'carton_qty' | 'unit_gross_weight'
export function QuickCell({row,group,children}: {row:SkuOverview;group:Group;children:ReactNode}) {
  const {can} = usePermissions()
  const links = usePackingLinks(row.id)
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
  async function pick(plan:number[]) {
    if (busy) return
    const keys = ['carton_length','carton_width','carton_height','carton_qty'] as const
    const fields = keys.filter(k=>row[k]==null)
    const patch = Object.fromEntries(fields.map(k=>[k,plan[keys.indexOf(k)]]))
    setBusy(true)
    try {
      await api.patch('/skus/'+row.id+'/packaging',{...patch,expected_fields:Object.fromEntries(fields.map(k=>[k,null]))})
      setEdit(null)
      await links.refresh()
      Toast.success('装箱方案已保存')
    } catch(e) {setError(e instanceof Error?e.message:'保存失败')}
    finally {setBusy(false)}
  }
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
      const saved = await api.patch<Sku>('/skus/'+row.id+(restricted ? '' : '/packaging'), {...patch,expected_fields})
      setEdit(null)
      await links.refresh()
      if (group==='bulk' && !clearing) await links.suggest()
      const affected = impactText(saved?.packing_impact)
      Toast.success(clearing ? title + '已清空' : affected ? '已保存，关联更新 '+affected : '已保存')
    } catch(e) { setError(e instanceof Error ? e.message : '保存失败，请刷新重试') }
    finally { setBusy(false) }
  }
  const title = {bulk:'内箱箱规', carton:'外箱箱规', carton_qty:'装箱数', unit_gross_weight:'单件毛重'}[group]
  const unit = size ? 'cm' : group === 'carton_qty' ? '件' : 'kg'
  const reference = group === 'unit_gross_weight' ? row.manual_fields?.packaging_reference : null
  const source = row.packing_sources?.[group]
  const held = row.packing_held?.includes(group)
  async function toggle() {
    if (busy || !edit) return
    setBusy(true)
    try {
      await api.post('/skus/'+row.id+'/packing-mode?group='+group+'&resume='+Boolean(held),edit.original.map(Number))
      setEdit(null)
      await links.refresh()
      Toast.success(held?'已恢复自动关联':'已解除关联，保留当前值')
    } catch(e){ setError(e instanceof Error?e.message:'请刷新后重试') }
    finally { setBusy(false) }
  }
  const hint = source ? '箱规来源 · '+source+'，单独修改后以当前商品为准' : reference ? `标配重量 ${reference.standard_kg} kg · ${reference.sheet} 第 ${reference.row} 行` : ''
  const empty = children === '—'
  if (restricted && !can('product:manage')) {
    return <span className={empty ? 'sku-muted' : ''} title={hint || '需要产品管理权限'}>{children}</span>
  }
  const trigger = (
    <button type="button" className={'sku-quick-value' + (empty ? ' sku-muted' : '')}
      aria-label={`编辑${title} ${skuCodeLabel(row)}`} aria-expanded={!!edit}
      title={hint || `点击编辑${title}`} onClick={start}>
      {children}{held && <small> · 固定</small>}{source && <small style={{color:"var(--semi-color-primary)"}}>关联</small>}<IconEdit size="small" />
    </button>
  )
  if (!edit) return <>{trigger}{links.dialog(()=>{})}</>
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
          <div className="sku-edit-product" title={row.name || skuCodeLabel(row)}>{skuCodeLabel(row)} · {row.name}</div>
          {group==='bulk' && <Impact sku={row}/>}
          {(source || held) && <div style={{margin:'8px 0',fontSize:12}}>
            {held?'已固定，恢复后使用最新关联值':'来源 · '+source}
            <Button theme="borderless" size="small" disabled={busy || edit.values.some((v,i)=>Number(v)*(size?10:1)!==Number(edit.original[i]))} onClick={toggle}>
              {held?'恢复自动关联':'解除关联并保留当前值'}
            </Button>
          </div>}
          {(group==='carton'||group==='carton_qty') && <PackingChoices sku={row} choose={pick}/>}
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
          {hint && !source && <div className="sku-edit-product">{hint}</div>}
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
