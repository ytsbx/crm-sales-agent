import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Button, Tag } from '@douyinfe/semi-ui'
import { useState } from 'react'
import { api } from '../../shared/api/client'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import ShipmentClaimQueue from '../shipment/DeferredShipmentClaimQueue'

interface Signal {
  count: number
  changes: {sku: string; price: string | null; previous: string | null}[]
  quote: string | null
  reason: string | null
}
const path = '/orders/insights/purchases'
export function useSignals(ids: string[]) {
  const keys = [...new Set(ids)].join(',')
  return useQuery({
    queryKey: ['purchase-signals', keys],
    queryFn: () => api.get<Record<string, Signal>>(path, {ids: keys}),
    enabled: !!keys,
  })
}

const money = (v: string | null) => v == null ? '—' : formatMoney(toTwoDecimals(v), 'CNY')
export function PurchaseTags({ info, detail = false }: {info?: Signal; detail?: boolean}) {
  if (!info) return null
  const first = info.changes[0]
  return <div style={{display:'flex', flexWrap:'wrap', gap:4, marginTop:4, fontSize:12}}>
    <Tag size="small" color={info.count ? 'cyan' : 'grey'}>{!info.count ? '首次可见成交'
      : detail ? `第 ${info.count} 次复购` : first ? '同款复购' : '老客再购'}</Tag>
    {info.quote && <Tag size="small" color={info.reason ? 'orange' : 'blue'}>{info.quote}</Tag>}
    {detail && first && <span style={{width:'100%',overflowWrap:'anywhere'}}>
      {first.sku} · {money(first.previous)} → {money(first.price)}
      {info.changes.length > 1 && ` 等 ${info.changes.length} 款`}
    </span>}
  </div>
}

export function OrderReview({canClaim,canReview}:{canClaim:boolean;canReview:boolean}) {
  const [open,setOpen] = useState(false)
  const [all,setAll] = useState(false)
  const query = useQuery({
    queryKey:['purchase-signals','review'],
    queryFn:()=>api.get<Record<string,{reason:string}>>(path),
    enabled:canReview,
  })
  const rows = Object.entries(query.data ?? {})
  if (!canClaim && !canReview) return null
  return <section aria-label="订单跟进" style={{marginBottom:12, padding:'10px 14px',
    background:'var(--crm-surface-high)',borderRadius:'var(--crm-radius-sm)'}}>
    {open && <ShipmentClaimQueue initial={{kind:'customer'}} onClose={()=>setOpen(false)}/>}
    <div style={{display:'flex',alignItems:'center',gap:8,fontSize:13}}>
      <strong>订单跟进</strong>
      {canReview && rows.length > 0 && <span title="最近 100 笔可见的已关联客户订单">
        <Tag size="small" color="orange">{rows.length} 笔待核对</Tag>
      </span>}
      <div style={{marginLeft:'auto'}}>
        {canClaim && <Button size="small" theme="borderless" onClick={()=>setOpen(true)}>认领订单</Button>}
      </div>
    </div>
    {canReview && query.isError && <Button size="small" theme="borderless"
      onClick={()=>void query.refetch()}>重新加载待核对订单</Button>}
    {canReview && rows.length > 0 && <div style={{maxHeight:208,overflowY:'auto',marginTop:4}}>
      {rows.slice(0,all ? rows.length : 3).map(([id,row]) =>
        <Link key={id} to={`/orders/jst/${id}`} style={{display:'flex',alignItems:'center',
          gap:12,padding:'8px 0',fontSize:13,borderTop:'1px solid var(--crm-border)'}}>
          <span style={{fontVariantNumeric:'tabular-nums'}}>订单 {id}</span>
          <span style={{color:'var(--crm-text-2)'}}>{row.reason}</span>
          <span style={{marginLeft:'auto',fontSize:12}}>去核对 →</span>
        </Link>)}
      {rows.length > 3 && <Button size="small" theme="borderless" onClick={()=>setAll(!all)}>
        {all?'仅看三笔':`查看全部 ${rows.length} 笔`}</Button>}
    </div>}
  </section>
}
