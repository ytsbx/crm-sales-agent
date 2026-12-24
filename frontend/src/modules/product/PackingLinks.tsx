import { useState } from 'react'
import { Button, Modal, Toast } from '@douyinfe/semi-ui'
import { useQueryClient, useQuery } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import type { Sku } from '../../shared/types'

type Preview = { baseline:string; dims:number[]; items:{id:number;code:string;name:string;color?:string}[] }

export function usePackingLinks(id:number) {
  const cache = useQueryClient()
  const [preview,setPreview] = useState<Preview>()
  const [selected,setSelected] = useState<number[]>([])
  const [busy,setBusy] = useState(false)
  const url = '/skus/'+id+'/packing-links'
  const refresh = () => Promise.all(['packing-impact','sku-overview','product-skus','product-inventory','product-bundles','product-bundle','express-freight-packaging']
    .map(key=>cache.invalidateQueries({queryKey:[key]})))
  async function suggest() {
    try {
      const data = await api.post<Preview|null>(url)
      if (!data?.items.length) return false
      setSelected(data.items.slice(0,500).map(s=>s.id))
      setPreview(data)
      return true
    } catch { Toast.warning('当前商品已保存，同款商品暂时无法读取'); return false }
  }
  function dialog(done:()=>void) {
    if (!preview) return null
    const close = () => { setPreview(undefined); done() }
    async function link() {
      if (!preview || busy) return
      setBusy(true)
      try {
        const count = await api.post<number|null>(url+'?baseline='+preview.baseline,selected)
        if (!count) throw new Error('商品状态已变化，请刷新后重试')
        await refresh()
        Toast.success('已关联 '+count+' 个商品')
        close()
      } catch(e) { Toast.error(e instanceof Error ? e.message : '关联失败，请刷新后重试') }
      finally { setBusy(false) }
    }
    return <Modal visible width="min(540px,94vw)" title="关联同款内箱" onCancel={()=>{if(!busy) close()}}
      footer={<><Button disabled={busy} onClick={close}>仅保存当前商品</Button>
        <Button theme="solid" loading={busy} disabled={!selected.length || selected.length>500} onClick={link}>关联所选商品（{selected.length}）</Button></>}>
      <div style={{background:'var(--semi-color-fill-0)',borderRadius:8,padding:14}}>
        当前内箱　<strong>{preview.dims.map(v=>Number(v)/10).join(' × ')} cm</strong>
        <div style={{fontSize:13,marginTop:6}}>仅列出同款同规格的空白内箱。关联后同步更新，单独修改后以该商品为准。</div>
      </div>
      <div style={{display:'flex',justifyContent:'space-between',alignItems:'center',margin:'12px 0 4px'}}>
        <strong>可关联商品 · {preview.items.length}</strong>
        <Button theme="borderless" size="small" disabled={busy} onClick={()=>setSelected(selected.length?[]:preview.items.slice(0,500).map(s=>s.id))}>{selected.length?'取消全选':'全选'}</Button>
      </div>
      <div style={{maxHeight:'40vh',overflow:'auto'}}>{preview.items.map(s=>
        <label key={s.id} style={{display:'flex',gap:12,padding:'12px 4px',borderTop:'1px solid var(--semi-color-border)',cursor:'pointer'}}>
          <input type="checkbox" checked={selected.includes(s.id)} disabled={busy} onChange={e=>setSelected(e.target.checked?[...selected,s.id]:selected.filter(i=>i!==s.id))}/>
          <span>{s.name}<br/><small>{s.code}　{s.color}</small></span>
        </label>)}</div>
    </Modal>
  }
  return {suggest,dialog,refresh}
}

export function PackingChoices({sku,choose}:{sku:Sku;choose:(values:number[])=>void}) {
  if(!sku.packing_choices?.length) return null
  return <div style={{marginBottom:12,fontSize:13}}>
    同一内箱有多种装法，请选择
    {sku.packing_choices.map(plan=><Button key={plan.join('-')} size="small" theme="borderless" onClick={()=>choose(plan)}>
      {plan.slice(0,3).map(v=>Number(v)/10).join(' × ')} cm · {plan[3]} 件/箱
    </Button>)}
  </div>
}

export function impactText(rows:Sku['packing_impact']) {
  if(!rows?.length) return ''
  const count = rows.filter(r=>r.bundle).length
  return [count && count+' 个组合', rows.length>count && (rows.length-count)+' 个同款单品'].filter(Boolean).join('、')
}

export function Impact({sku}:{sku:Sku}) {
  const query = useQuery({queryKey:['packing-impact',sku.id],enabled:!sku.jst_bundle_code,
    queryFn:()=>api.get<NonNullable<Sku['packing_impact']>>('/skus/'+sku.id+'/packing-impact'), staleTime:0})
  if (!query.data?.length) return null
  const filled = sku.bulk_length && sku.bulk_width && sku.bulk_height
  return <details style={{margin:'8px 0',padding:9,borderRadius:6,background:'var(--semi-color-fill-0)'}}>
    <summary style={{cursor:'pointer',color:'var(--semi-color-primary)'}}>
      {filled?'内箱已关联 ':'补齐内箱可同步 '}{impactText(query.data)}
    </summary>
    <div style={{maxHeight:130,overflowY:'auto',fontSize:12}}>
      {query.data.map(r=><div key={r.code} style={{padding:'5px 0'}}>{r.code} · {r.name}</div>)}
    </div>
  </details>
}
