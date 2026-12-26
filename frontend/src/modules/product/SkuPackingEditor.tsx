import { usePackingLinks, PackingChoices, Impact } from './PackingLinks'
import { canBatchPacking, packingClearMessage } from './packingUi'
import { SkuSummary, type SkuPhotoItem } from './SkuPhoto'
import { useState } from 'react'
import { Button, Modal, Toast } from '@douyinfe/semi-ui'
import { useMutation } from '@tanstack/react-query'
import { updateSku } from '../../shared/api/product'
import type { Sku } from '../../shared/types'

const groups = [
  ['bulk', '内箱箱规（cm）', 'bulk_length', 'bulk_width', 'bulk_height'],
  ['carton', '外箱箱规（cm）', 'carton_length', 'carton_width', 'carton_height'],
  ['carton_qty', '装箱数', 'carton_qty'],
] as const

export default function SkuPackingEditor({ sku, close }: {
  sku: Sku & SkuPhotoItem; close: () => void
}) {
  const links = usePackingLinks()
  const [draft, setDraft] = useState<Record<string, string>>({})
  const cleared = groups.flatMap(([group, , ...keys]) => {
    if (!keys.some(k => sku[k] != null) || !keys.every(k => k in draft ? !draft[k].trim() : sku[k] == null)) return []
    return [group]
  })
  const save = useMutation({
    mutationFn: async () => {
      const patch: Record<string, number | null> = {}
      const expected_fields: Record<string, string | null> = {}
      for (const [, , ...keys] of groups) {
        for (const key of keys) {
          if (!(key in draft)) continue
          const raw = draft[key].trim()
          const qty = key === 'carton_qty'
          if (raw && !(qty ? /^\d+$/ : /^\d+(\.\d{1,4})?$/).test(raw))
            throw new Error(qty ? '装箱数请填写整数' : '尺寸请填写正数，最多四位小数')
          const value = raw ? (qty ? Number(raw) : Number((Number(raw) * 10).toFixed(3))) : null
          if (value != null && (!Number.isFinite(value) || value <= 0)) throw new Error('请填写大于零的数值，清空请留空')
          const old = sku[key]
          if (value === (old == null ? null : Number(old))) continue
          patch[key] = value
          expected_fields[key] = old == null ? null : String(old)
        }
      }
      if (!Object.keys(patch).length) return false
      if (canBatchPacking(sku)) return await links.request(sku, patch) ? 'done' : 'cancel'
      const saved = await updateSku(sku.id, { ...patch, expected_fields })
      await links.refresh()
      if (cleared.length) Toast.success(cleared.map(group => packingClearMessage(saved, group)).join('，'))
      else Toast.success('包装资料已保存')
      return 'done'
    },
    onSuccess: result => { if (result !== 'cancel') close() },
    onError: error => Toast.error(error.message),
  })
  const dialog = links.dialog()
  if (dialog) return dialog
  return <Modal visible title="编辑包装" width="min(480px, 94vw)"
    okText="保存" confirmLoading={save.isPending} onOk={() => save.mutate()} onCancel={() => { if (!save.isPending) close() }}>
    <div className="packing-source">
      <SkuSummary item={sku} />
    </div>
    <Impact sku={sku}/>
    <PackingChoices sku={sku} choose={plan=>setDraft({...draft,...Object.fromEntries(
      (['carton_length','carton_width','carton_height','carton_qty'] as const).flatMap((k,i)=>sku[k]==null?[[k,String(Number(plan[i])/(i===3?1:10))]]:[]))})}/>
    {groups.map(([group, title, ...keys]) => <div key={group} style={{ marginBottom: 16 }}>
      <div style={{display:'flex', alignItems:'center', justifyContent:'space-between'}}>
        <span>{title}</span>
        {keys.some(k => sku[k] != null) && <Button size="small" theme="borderless" disabled={save.isPending}
          aria-label={'清空' + title} onClick={() => setDraft({...draft, ...Object.fromEntries(keys.map(k => [k, '']))})}>
          清空</Button>}
      </div>
      <div style={{ display: 'flex', gap: 10, marginTop: 6 }}>
        {keys.map((key, i) => {
          const old = sku[key]
          const label = key === 'carton_qty' ? '每箱数量' : ['长','宽','高'][i]
          return <label key={key} style={{ flex: 1, minWidth: 0 }}>{label}<input aria-label={title + label} placeholder={label} disabled={save.isPending}
            style={{ width: "100%", boxSizing: "border-box", marginTop: 4, padding: 9, border: '1px solid var(--semi-color-border)', borderRadius: 6 }}
            inputMode={key === 'carton_qty' ? 'numeric' : 'decimal'}
            value={draft[key] ?? (old == null ? '' : key === 'carton_qty' ? String(old) : String(Number((Number(old) / 10).toFixed(4))))}
            onChange={event => setDraft({ ...draft, [key]: event.target.value })} /></label>
        })}
      </div>
    </div>)}
    {cleared.length > 0 && <p className="packing-note">{sku.jst_bundle_code
      ? '清空后可重新取用主品的包装资料'
      : '只清空本次确认的商品及所选项目'}</p>}
  </Modal>
}
