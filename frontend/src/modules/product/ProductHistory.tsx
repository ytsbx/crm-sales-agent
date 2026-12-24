import './product-history.css'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Modal } from '@douyinfe/semi-ui'
import { IconHistory } from '@douyinfe/semi-icons'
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
    {open && <Modal visible title="产品变更日志" width="min(740px, 94vw)" footer={null} onCancel={() => setOpen(false)}>
      <div className="product-history">
        <div className="product-history-name">
          <span className="ds-icon is-sm tone-blue"><IconHistory size="small" /></span>
          <span>{title}</span>
        </div>
        <div className="product-history-list" key={page}>
          {query.isLoading ? '正在加载…' : query.isError ?
            <Button onClick={() => void query.refetch()}>加载失败，点击重试</Button> :
            !query.data?.items.length ? '暂无变更记录' : query.data.items.map(entry =>
              <article key={entry.id}>
                <header>
                  <strong>{entry.operator}</strong>
                  <span>{entry.action}</span>
                  <small>{entry.scope}</small>
                  <time dateTime={entry.time}>{formatBeijingDateTime(entry.time)}</time>
                </header>
                {entry.changes.length > 0 && <table>
                  <thead><tr><th>变更项目</th><th>修改前</th><th>修改后</th></tr></thead>
                  <tbody>{entry.changes.map(change => <tr key={change.label}>
                    <th scope="row">{change.label}</th>
                    <td>{change.old}</td>
                    <td className={change.new === '未维护' ? 'is-empty' : undefined}>{change.new}</td>
                  </tr>)}</tbody>
                </table>}
              </article>)}
        </div>
        {(page > 1 || query.data?.has_more) && <nav aria-label="变更日志翻页">
          <Button size="small" disabled={page === 1} onClick={() => setPage(page - 1)}>上一页</Button>
          第 {page} 页
          <Button size="small" disabled={!query.data?.has_more} onClick={() => setPage(page + 1)}>下一页</Button>
        </nav>}
      </div>
    </Modal>}
  </>
}
