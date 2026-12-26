import { useState } from 'react'
import { Modal, Select, Toast } from '@douyinfe/semi-ui'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import type { DictionaryItemRow } from '../../shared/api/settings'
import type { SkuOverview } from '../../shared/types'
import { SkuSummary } from './SkuPhoto'

const fields = ['product_category_code', 'style_category_code'] as const
type Field = typeof fields[number]
type Changes = Partial<Record<Field, string | null>>

export default function SkuClassification({ rows, categories, styles, close }: {
  rows: SkuOverview[]
  categories?: DictionaryItemRow[]
  styles?: DictionaryItemRow[]
  close: (saved: boolean) => void
}) {
  const cache = useQueryClient()
  const products = [...new Map(rows.map(r => [r.product_id, r])).values()]
  const [changes, setChanges] = useState<Changes>({})
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const single = products.length === 1
  const original = products[0]
  const count = products.reduce((n, r) => n + r.product_sku_count, 0)
  const patch = Object.fromEntries(fields.filter(k => k in changes &&
    products.some(p => (p[k] ?? null) !== changes[k])).map(k => [k, changes[k]]))

  const submit = async () => {
    if (saving || !Object.keys(patch).length) return
    setSaving(true)
    setError('')
    try {
      const result = await api.post<{updated: number}>('/products/classification/batch', {
        products: products.map(p => ({
          id: p.product_id, product_category_code: p.product_category_code ?? null,
          style_category_code: p.style_category_code ?? null,
        })), ...patch,
      })
      for (const key of ['sku-overview', 'products', 'product']) {
        void cache.invalidateQueries({queryKey:[key]})
      }
      Toast.success(`已更新 ${result.updated} 个产品的分类`)
      close(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : '保存失败，请刷新后重试')
    } finally { setSaving(false) }
  }
  return <Modal visible title={rows.length === 1 ? '编辑分类' : '批量分类'}
    okText="保存分类" cancelText="取消" confirmLoading={saving}
    okButtonProps={{disabled: !Object.keys(patch).length || !categories || !styles}}
    onOk={submit} onCancel={() => { if (!saving) close(false) }}>
    <div style={{display:'grid', gap:16}}>
      {single && original.product_display_name && original.product_display_name !== original.name &&
        <strong>{original.product_display_name}</strong>}
      <div style={{maxHeight: 186, overflowY: 'auto'}}>
        {rows.map(row => <SkuSummary key={row.id} compact={rows.length > 1} item={row} />)}
      </div>
      <div>已选 {rows.length} 个 SKU，涉及 {products.length} 个产品。同款全部 {count} 个 SKU 共用分类。</div>
      {fields.map((key, index) => {
        const label = index ? '款式分类' : '产品大类'
        const current = key in changes ? changes[key] : single ? original[key] ?? null : undefined
        const options = (index ? styles : categories) ?? []
        return <label key={key} style={{display:'grid', gap:6}}>
          {label}
          <Select aria-label={label} disabled={saving} value={current === undefined ? '__keep' : current ?? '__clear'}
            optionList={[
              ...(!single ? [{value:'__keep',label:'保持原分类'}] : []),
              ...options.filter(v => v.enabled || v.code === current).map(v => ({value:v.code,label:v.label,disabled:!v.enabled})),
              {value:'__clear',label:'未分类（清空）'},
            ]}
            onChange={v => {
              const next = {...changes}
              if (v === '__keep') delete next[key]
              else next[key] = v === '__clear' ? null : String(v)
              setChanges(next)
            }} />
        </label>
      })}
      {(!categories || !styles) && <span>分类选项未加载，请刷新后重试</span>}
      {error && <span role="alert" style={{color:'var(--semi-color-danger)'}}>{error}</span>}
    </div>
  </Modal>
}
