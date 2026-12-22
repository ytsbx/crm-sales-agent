import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Modal } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatBeijingDateTime } from '../../shared/beijing-time'

type Entry = {
  id: number
  time: string
  operator: string
  scope: string
  action: string
  changes: { label: string; old: string; new: string }[]
}

export default function ProductHistory({ productId, skuId, title }: {
  productId: number; skuId?: number; title: string
}) {
  const [open, setOpen] = useState(false)
  const [page, setPage] = useState(1)
  const query = useQuery({
    queryKey: ['product', productId, 'history', skuId, page],
    enabled: open,
    staleTime: 0,
    queryFn: () => api.get<{items: Entry[]; has_more: boolean}>(
      `/products/${productId}/history`, { sku_id: skuId, page }),
  })
  return <>
    <Button theme="borderless" size="small" onClick={() => { setPage(1); setOpen(true) }}>变更日志</Button>
    {open && <Modal visible title="产品变更日志" width="min(680px, 94vw)" footer={null} onCancel={() => setOpen(false)}>
      <strong>{title}</strong>
      <p style={{color:'var(--semi-color-text-2)'}}>显示 CRM 中已留痕的产品{skuId && '及当前规格'}操作，按时间倒序排列。</p>
      <div style={{maxHeight:'55vh', overflow:'auto', overflowWrap:'anywhere'}} key={page}>
        {query.isLoading ? '正在加载…' : query.isError ?
          <Button onClick={() => void query.refetch()}>加载失败，点击重试</Button> :
          !query.data?.items.length ? '暂无变更记录' : query.data.items.map(entry =>
            <article key={entry.id} style={{borderTop:'1px solid var(--semi-color-border)',padding:'14px 0',lineHeight:1.8}}>
              <time style={{float:'right',color:'var(--semi-color-text-2)'}}>{formatBeijingDateTime(entry.time)}</time>
              <strong>{entry.operator}</strong>　{entry.scope} · {entry.action}
              {entry.changes.map(change => <div key={change.label} style={{display:'grid',gridTemplateColumns:'minmax(95px, 24%) 1fr auto 1fr',gap:10,marginTop:6}}>
                <span>{change.label}</span><span style={{color:'var(--semi-color-text-2)'}}>{change.old}</span>
                <span aria-label="改为">→</span><span>{change.new}</span>
              </div>)}
            </article>)}
      </div>
      {(page > 1 || query.data?.has_more) && <div className="product-sales-head-actions">
        <Button size="small" disabled={page === 1} onClick={() => setPage(page - 1)}>上一页</Button>
        第 {page} 页
        <Button size="small" disabled={!query.data?.has_more} onClick={() => setPage(page + 1)}>下一页</Button>
      </div>}
    </Modal>}
  </>
}
