import { useEffect, useId, useRef, useState } from 'react'
import { Button, Modal, Toast } from '@douyinfe/semi-ui'
import { useQueryClient, useQuery } from '@tanstack/react-query'
import { api, ApiError } from '../../shared/api/client'
import type { Sku } from '../../shared/types'
import { impactText, refreshPacking } from './packingUi'
import { SkuSummary, type SkuPhotoItem } from './SkuPhoto'

type Values = Record<string, string | number | null>
type Item = SkuPhotoItem & { version: string; current: Values }
type Preview = { source: Item; items: Item[]; copy_items: Item[]; changes: Values }
type Target = Pick<Item, 'id' | 'version'>
type Operation = { choose?: (targets: Target[] | null) => void }

const fields = [
  ['内箱', 'bulk_length', 'bulk_width', 'bulk_height'],
  ['外箱', 'carton_length', 'carton_width', 'carton_height'],
  ['装箱数', 'carton_qty'],
] as const

function format(values: Values, keys: string[]) {
  if (keys.every(k => values[k] == null)) return '未填写'
  if (keys[0] === 'carton_qty') return values.carton_qty + ' 件/箱'
  return keys.map(k => values[k] == null ? '—' : Number((Number(values[k]) / 10).toFixed(4))).join(' × ') + ' cm'
}

function Comparison({ current, changes, copy = false, active = true }: {
  current: Values; changes: Values; copy?: boolean; active?: boolean
}) {
  return <div className="packing-comparison">
    {fields.map(([name, ...keys]) => {
      if ((copy && name !== '内箱') || !keys.some(k => k in changes)) return null
      const before = format(current, keys)
      const after = format({ ...current, ...changes }, keys)
      const clear = after === '未填写'
      return <div key={name}>
        <span>{name}</span>
        <span className="packing-before">{before}</span>
        {active && before !== after ? <>
          <span aria-hidden="true">→</span>
          <strong className={clear ? 'packing-clear' : undefined}>{clear ? '清空' : after}</strong>
        </> : <span>不变</span>}
      </div>
    })}
  </div>
}

function Candidates({ items, changes, selected, onToggle, busy, copy }: {
  items: Item[]; changes: Values; selected: Set<number>; onToggle: (id: number) => void; busy: boolean; copy?: boolean
}) {
  const prefix = useId()
  if (!items.length) return null
  const label = copy ? '其他款号' : '同款商品'
  return <section aria-label={copy ? '跨款复制' : label}>
    <div className="packing-heading">
      <strong>{label} · {items.length}</strong>
      {copy && <span>仅复制内箱，请核对实际包装</span>}
    </div>
    {items.map(item =>
      <div className="packing-candidate" key={item.id} data-selected={selected.has(item.id)}>
        <input id={prefix + item.id} type="checkbox" checked={selected.has(item.id)} disabled={busy}
          onChange={() => onToggle(item.id)}/>
        <SkuSummary item={item} inputId={prefix + item.id}/>
        <Comparison current={item.current} changes={changes} copy={copy} active={selected.has(item.id)}/>
      </div>)}
  </section>
}

export function usePackingLinks() {
  const cache = useQueryClient()
  const active = useRef<Operation | null>(null)
  const [preview, setPreview] = useState<Preview>()
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [saving, setSaving] = useState<'one' | 'many'>()
  const refresh = () => refreshPacking(cache)

  useEffect(() => () => {
    // 离开编辑页时放弃尚未确认的请求，迟到的预览也不能触发保存。
    active.current?.choose?.(null)
    active.current = null
  }, [])

  async function request(sku: Sku, changes: Record<string, number | null>): Promise<boolean> {
    if (active.current || !Object.keys(changes).length) return false
    const operation: Operation = {}
    active.current = operation
    const url = '/skus/' + sku.id + '/packing-batch'
    const expected_fields = Object.fromEntries(Object.keys(changes).map(key => {
      const value = sku[key as keyof Sku]
      return [key, value == null ? null : String(value)]
    }))
    const body = { changes, expected_fields }
    try {
      const data = await api.post<Preview>(url, body)
      if (active.current !== operation) return false
      let targets: Target[] | null = []
      if (data.items.length || data.copy_items.length) {
        targets = await new Promise<Target[] | null>(resolve => {
          operation.choose = resolve
          setSelected(new Set())
          setPreview(data)
        })
      }
      if (!targets || active.current !== operation) return false
      const saved = await api.post<{count: number}>(url, { ...body, baseline: data.source.version, targets })
      if (saved.count !== targets.length + 1) throw new Error('保存数量与选择不一致，请刷新后核对')
      await refresh()
      Toast.success(saved.count === 1 ? '包装资料已保存' : '已更新 ' + saved.count + ' 个商品的包装资料')
      return true
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) await refresh()
      throw error
    } finally {
      if (active.current === operation) {
        active.current = null
        setPreview(undefined)
        setSaving(undefined)
      }
    }
  }

  function dialog() {
    if (!preview) return null
    const {source, items, copy_items, changes} = preview
    const clear = Object.values(changes).every(value => value == null)
    const busy = !!saving
    const count = selected.size
    const toggle = (id: number) => setSelected(previous => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
    const confirm = (choice: 'one' | 'many' | 'cancel') => {
      const operation = active.current
      if (!operation?.choose) return
      const choose = operation.choose
      // 同步锁定，两个连续点击只能产生一次提交。
      operation.choose = undefined
      if (choice === 'cancel') return choose(null)
      setSaving(choice)
      choose(choice === 'one' ? [] : [...items, ...copy_items]
        .filter(item => selected.has(item.id)).map(({id, version}) => ({id, version})))
    }
    const options = {changes, selected, onToggle: toggle, busy}
    return <Modal visible width="min(820px, 95vw)" className="packing-batch"
      title={clear ? '确认清空箱规' : '核对箱规变更'} onCancel={() => confirm('cancel')}
      closable={!busy} maskClosable={false}
      footer={<>
        <Button disabled={busy} theme="borderless" onClick={() => confirm('cancel')}>取消</Button>
        <Button disabled={busy} loading={saving === 'one'} onClick={() => confirm('one')}>
          {clear ? '仅清空当前商品' : '仅保存当前商品'}
        </Button>
        <Button type={clear ? 'danger' : 'primary'} theme="solid" loading={saving === 'many'}
          disabled={busy || !count || count > 500} onClick={() => confirm('many')}>
          {clear ? '确认清空' : '确认修改'}{count > 0 && '（共 ' + (count + 1) + ' 个）'}
        </Button>
      </>}>
      <div className="packing-source">
        <div className="packing-heading"><strong>当前商品</strong><small>原值 → 本次变更</small></div>
        <div className="packing-batch-change">
          <SkuSummary item={source}/>
          <Comparison current={source.current} changes={changes}/>
        </div>
      </div>
      <div className="packing-batch-scope">
        <span>{clear ? '勾选需要一并清空的商品' : '勾选需要一并修改的商品'}，仅本次生效</span>
        <strong aria-live="polite">{count ? '当前商品 + ' + count + ' 个已选商品' : '仅当前商品'}</strong>
      </div>
      {count > 500 && <div role="alert" className="packing-clear">每次最多勾选 500 个商品</div>}
      <div className="packing-candidates">
        <Candidates items={items} {...options}/>
        <Candidates items={copy_items} {...options} copy/>
      </div>
    </Modal>
  }
  return {request, dialog, refresh, reviewing: !!preview}
}

export function PackingChoices({sku, choose}: {sku: Sku; choose: (values: number[]) => void}) {
  const plans = sku.packing_choices
  if (!plans?.length) return null
  return <div className="packing-plan-options">
    <span>{plans.length === 1 ? '推荐装箱方案' : '可选装箱方案'}</span>
    {plans.map(plan => <Button key={plan.join('-')} size="small" theme="borderless" onClick={() => choose(plan)}>
      {plan.slice(0, 3).map(v => Number(v) / 10).join(' × ')} cm · {plan[3]} 件/箱
    </Button>)}
  </div>
}

export function Impact({sku}:{sku:Sku}) {
  const [expanded, setExpanded] = useState(false)
  const query = useQuery({queryKey:['packing-impact',sku.id],enabled:!sku.jst_bundle_code,
    queryFn:()=>api.get<(SkuPhotoItem & {bundle:boolean})[]>('/skus/'+sku.id+'/packing-impact'), staleTime:0})
  if (!query.data?.length) return null
  const filled = sku.bulk_length && sku.bulk_width && sku.bulk_height
  return <details onToggle={e=>setExpanded(e.currentTarget.open)} style={{margin:'8px 0',padding:9,borderRadius:6,background:'var(--semi-color-fill-0)'}}>
    <summary style={{cursor:'pointer',color:'var(--semi-color-primary)'}}>
      {filled?'内箱已关联 ':'补齐内箱可同步 '}{impactText(query.data)}
    </summary>
    {expanded && <div className="packing-dependents">
      {query.data.map(r=><SkuSummary key={r.id ?? r.code} compact item={r}/>)}
    </div>}
  </details>
}
