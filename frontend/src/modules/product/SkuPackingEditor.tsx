import { usePackingLinks, PackingChoices, Impact, impactText } from './PackingLinks'
import { skuCodeLabel } from './skuCodeLabel'
import { useState } from 'react'
import { Modal, Toast } from '@douyinfe/semi-ui'
import { useMutation } from '@tanstack/react-query'
import { updateSku } from '../../shared/api/product'
import type { Sku } from '../../shared/types'

const groups = [
  ['内箱箱规（cm）', 'bulk_length', 'bulk_width', 'bulk_height'],
  ['外箱箱规（cm）', 'carton_length', 'carton_width', 'carton_height'],
  ['装箱数', 'carton_qty'],
] as const

export default function SkuPackingEditor({ sku, close }: { sku: Sku; close: () => void }) {
  const links = usePackingLinks(sku.id)
  const [draft, setDraft] = useState<Record<string, string>>({})
  const save = useMutation({
    mutationFn: async () => {
      const patch: Record<string, number | null> = {}
      const expected_fields: Record<string, string | null> = {}
      for (const [, ...keys] of groups) {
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
      const saved = await updateSku(sku.id, { ...patch, expected_fields })
      const affected = impactText(saved?.packing_impact)
      if(affected) Toast.success('已保存，关联更新 '+affected)
      await links.refresh()
      if(Object.keys(patch).some(k=>k.startsWith('bulk_')) && await links.suggest()) return 'preview'
      return !affected
    },
    onSuccess: changed => { if (changed==="preview") return; if (changed) Toast.success('包装资料已保存'); close() },
    onError: error => Toast.error(error.message),
  })
  const dialog = links.dialog(close)
  if (dialog) return dialog
  return <Modal visible title={`编辑包装 · ${skuCodeLabel(sku)}`} width="min(480px, 94vw)"
    okText="保存" confirmLoading={save.isPending} onOk={() => save.mutate()} onCancel={() => { if (!save.isPending) close() }}>
    <Impact sku={sku}/>
    <PackingChoices sku={sku} choose={plan=>setDraft({...draft,...Object.fromEntries(
      (['carton_length','carton_width','carton_height','carton_qty'] as const).flatMap((k,i)=>sku[k]==null?[[k,String(Number(plan[i])/(i===3?1:10))]]:[]))})}/>
    {groups.map(([title, ...keys]) => <div key={title} style={{ marginBottom: 16 }}>
      {title}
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
  </Modal>
}
