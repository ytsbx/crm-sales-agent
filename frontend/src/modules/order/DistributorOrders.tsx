import { subtotal, type PartialTotals } from './OrderSubtotal'
import { useState } from 'react'
import './distributor-orders.css'
import { useQuery } from '@tanstack/react-query'
import { Banner, Table, SideSheet, Tooltip } from '@douyinfe/semi-ui'
import { Link } from 'react-router-dom'
import { api } from '../../shared/api/client'
import { formatMoney } from '../../shared/components/money'
import { AppPagination } from '../../shared/components/AppPagination'

type Totals = PartialTotals & { net: string | null; refund: string; gross: string | null }
type Order = Totals & { id: string; date: string; batches: number }
type Distributor = Totals & { code: string | null; name: string; count: number; latest: string }
type Params = { date_from?: string; date_to?: string; keyword?: string; page: number; page_size: number; mine: boolean; include_cancelled: boolean }
function money(value: string | null) {
  return value == null
    ? <Tooltip content="销售金额、成本或实际运费尚未核齐"><span className="drp-muted">待核实</span></Tooltip>
    : formatMoney(value, 'CNY')
}

function actualMargin(row: Totals) {
  if (row.gross == null && row.product_gross != null && row.gross_known == null)
    return <span className="drp-muted">待运费结算</span>
  return subtotal(row, 'gross') ?? money(row.gross)
}

export default function DistributorOrders({params, change, resize}: {
  params: Params; change: (page: number) => void; resize: (size: number) => void
}) {
  const [selected, setSelected] = useState<string | null | undefined>()
  const [detailPage, setDetailPage] = useState(1)
  const {data, isLoading, error} = useQuery({
    queryKey: ['jst-distributors', 'summary', params],
    queryFn: ({signal}) => api.get<{items: Distributor[]; total: number; count: number}>('/orders/distributors', {...params, summary_only:true}, {signal, timeout: 60000}),
    retry: false, refetchOnWindowFocus:false,
  })
  const active = data?.items.find(row => row.code === selected)
  const details = useQuery({
    queryKey: ['jst-distributors', 'orders', params, selected, detailPage],
    enabled: Boolean(active),
    queryFn: ({signal}) => api.get<{items: Order[]; total: number}>('/orders/distributors',
      {...params, detail_code: selected ?? '', page: detailPage, page_size: 10}, {signal}),
    retry: false, refetchOnWindowFocus: false,
  })
  if (error) return <Banner type="warning" description={error.message} />
  function open(row: Distributor) {
    setDetailPage(1)
    setSelected(row.code)
  }
  return <>
    <div className="drp-count">{data && <>分销订单 <strong>{data.count}</strong> 单</>}</div>
    <div className="drp-list">
      <Table<Distributor> rowKey={r => r?.code ?? 'unknown'} loading={isLoading}
        pagination={false} dataSource={data?.items ?? []} empty="所选期间暂无分销订单"
        columns={[
          {title:'分销商', render:(_, row) =>
            <button type="button" className="drp-name" onClick={() => open(row)}>
              <strong>{row.name}</strong>
              {row.code && <small>编号 {row.code}</small>}
            </button>},
          {title:'订单数', width:88, render:(_,row) => row.count},
          {title:'销售净额', render:(_,row) => <strong>{subtotal(row, "net") ?? money(row.net)}</strong>},
          {title:'退款', render:(_,row) => money(row.refund)},
          {title:'商品毛利', render:(_,row) => subtotal(row, 'product_gross') ?? money(row.product_gross ?? null)},
          {title:'实际毛利', render:(_,row) => actualMargin(row)},
          {title:'最近首批出库', width:136, render:(_,row) => row.latest},
          {title:'操作',width:104,render:(_,row) =>
            <button type="button" className="crm-text-action" onClick={() => open(row)}>查看订单 →</button>},
        ]} />
    </div>
    {data && data.total > params.page_size && <div className="jst-orders-pagination">
      <AppPagination page={params.page} pageSize={params.page_size} total={data.total}
        onPageChange={change} onPageSizeChange={resize} />
    </div>}
    <SideSheet visible={Boolean(active)} onCancel={() => setSelected(undefined)}
      width={Math.min(560,window.innerWidth)} title={active?.name}>
      {active && <div className="drp-detail">
        <div className="drp-muted">{active.code && <>编号 {active.code} · </>}{params.date_from ? `${params.date_from} 至 ${params.date_to}` : '全部日期'}</div>
        <div className="drp-summary">
          <div>销售净额<strong>{subtotal(active, "net") ?? money(active.net)}</strong></div>
          <div>退款<strong>{money(active.refund)}</strong></div>
          <div>商品毛利<strong>{subtotal(active, "product_gross") ?? money(active.product_gross ?? null)}</strong></div>
          <div>实际毛利<strong>{actualMargin(active)}</strong></div>
        </div>
        <strong>订单明细（{(details.data?.total ?? active.count)}）</strong>
        {details.isLoading && <p role="status">正在加载订单…</p>}
        {details.error && <Banner type="warning" description={details.error.message} />}
        {details.data?.items.map(order =>
          <div className="drp-order" key={order.id}>
            <Link to={`/orders/jst/${order.id}`} onClick={() => setSelected(undefined)}>订单 {order.id} →</Link>
            <strong>净额 {money(order.net)}</strong>
            <span>首批出库 {order.date} · {order.batches} 批</span>
            <span>退款 {money(order.refund)}　商品毛利 {money(order.product_gross ?? null)}　实际毛利 {actualMargin(order)}</span>
          </div>)}
        {(details.data?.total ?? active.count) > 10 && <AppPagination page={detailPage} pageSize={10}
          total={(details.data?.total ?? active.count)} onPageChange={setDetailPage} />}
      </div>}
    </SideSheet>
  </>
}
