import { Link, useNavigate, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Table } from '@douyinfe/semi-ui'

import './jst-orders.css'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { api } from '../../shared/api/client'
import { STATUS_LABEL } from '../shipment/shipment-shared'

/**
 * 聚水潭订单详情页（2026-12-11 主人要求）：
 * 订单号从列表点进来，出货信息一次看全——每批出库的单号、时间、状态、快递、收件人、商品与金额，
 * 不再挤在列表的小弹窗里。
 */

interface DetailItem {
  sku: string | null
  name: string | null
  quantity: string | null
}

interface BatchItem {
  sku: string | null
  name: string | null
  qty: string | null
  sale_price: string | null
  sale_amount: string | null
  base_price: string | null
}

interface Batch {
  id: number
  outbound_no: string
  status: string
  io_date: string | null
  express_company: string | null
  express_no: string | null
  receiver_name: string | null
  receiver_tail: string
  pay_amount: string | null
  buyer_paid_amount: string | null
  freight: string | null
  items: BatchItem[]
}

interface Detail {
  order_id: string
  online_order_no: string | null
  ordered_at: string
  shop: string | null
  status: string | null
  channel: string | null
  order_type: string | null
  amount: string | null
  paid_amount: string | null
  distributor_name: string | null
  sales_staff_name: string | null
  customer_name: string | null
  salesperson_name: string | null
  crm_order_id: number | null
  crm_order_no: string | null
  items: DetailItem[]
  shipments: Batch[]
}

/** 聚水潭订单状态中文（与列表页保持同一套口径）。 */
const ORDER_STATUS: Record<string, string> = {
  WaitPay: '待付款', WaitConfirm: '已付款待审核', WaitFConfirm: '待财务审核',
  WaitSend: '待发货', Delivering: '发货中', WaitOuterSent: '待外仓发货',
  Sent: '已发货', OuterSent: '外仓已发货', SentCancelled: '发货后取消',
  Cancelled: '已取消', Question: '异常', Merged: '已合并', Split: '已拆分',
  Delete: '已作废', Archive: '已归档', Finished: '已完成',
}
const ORDER_TONE: Record<string, 'amber' | 'blue' | 'green' | 'red'> = {
  WaitPay: 'amber', WaitConfirm: 'amber', WaitFConfirm: 'amber', WaitSend: 'blue',
  Delivering: 'blue', WaitOuterSent: 'blue', Sent: 'green', OuterSent: 'green',
  Finished: 'green', Question: 'red',
}

const money = (value: string | null | undefined) =>
  value == null ? '—' : formatMoney(toTwoDecimals(value), 'CNY')

const FIELD_EMPTY = '—'

export default function JstOrderDetailPage() {
  const { orderId } = useParams<{ orderId: string }>()
  const navigate = useNavigate()
  const detail = useQuery({
    queryKey: ['jst-order-detail', orderId],
    queryFn: () => api.get<Detail>(`/orders/jst/${orderId}`),
    retry: false,
    refetchOnWindowFocus: false,
  })

  if (detail.isLoading) {
    return <div className="jst-order-detail-page"><SectionCard><p className="jst-orders-muted">加载中…</p></SectionCard></div>
  }
  if (detail.isError || !detail.data) {
    return (
      <div className="jst-order-detail-page">
        <Banner type="danger" description="订单加载失败，可能已过同步范围或没有查看权限。" />
        <Button theme="borderless" onClick={() => navigate('/orders')}>返回订单中心</Button>
      </div>
    )
  }
  const order = detail.data

  return (
    <div className="jst-order-detail-page">
      <PageHeader
        title={`聚水潭订单 ${order.order_id}`}
        subtitle={[order.shop, order.ordered_at].filter(Boolean).join(' · ')}
        extra={<Button theme="light" onClick={() => navigate('/orders')}>返回订单中心</Button>}
      />

      <SectionCard title="订单信息" accent="var(--crm-color-primary)">
        <div className="jst-order-kv">
          <div><span>订单号</span><strong>{order.order_id}</strong></div>
          <div><span>线上单号</span><strong>{order.online_order_no || FIELD_EMPTY}</strong></div>
          <div><span>店铺</span><strong>{order.shop || FIELD_EMPTY}</strong></div>
          <div><span>下单时间</span><strong>{order.ordered_at}</strong></div>
          <div>
            <span>订单状态</span>
            <strong>
              {order.status
                ? <StatusDot label={ORDER_STATUS[order.status] ?? order.status} tone={ORDER_TONE[order.status]} />
                : FIELD_EMPTY}
            </strong>
          </div>
          <div><span>业务类型</span><strong>{order.channel || FIELD_EMPTY}</strong></div>
          <div><span>客户</span><strong>{order.customer_name || '暂无客户线索'}</strong></div>
          <div>
            <span>业务员</span>
            <strong>
              {order.salesperson_name
                || (order.sales_staff_name ? `导入：${order.sales_staff_name}` : '待确认')}
            </strong>
          </div>
          <div><span>分销商</span><strong>{order.distributor_name || FIELD_EMPTY}</strong></div>
          <div><span>整单应付</span><strong>{money(order.amount)}</strong></div>
          <div><span>订单实付</span><strong>{money(order.paid_amount)}</strong></div>
          <div>
            <span>关联 CRM 单</span>
            <strong>
              {order.crm_order_id != null
                ? <Link to={`/orders/${order.crm_order_id}`}>{order.crm_order_no}</Link>
                : FIELD_EMPTY}
            </strong>
          </div>
        </div>
      </SectionCard>

      <SectionCard title={`下单明细（${order.items.length} 条）`}>
        {order.items.length ? (
          <Table
            rowKey="key"
            dataSource={order.items.map((item, index) => ({ ...item, key: String(index) }))}
            pagination={false}
            size="small"
            columns={[
              { title: 'SKU', dataIndex: 'sku', width: 180, render: (v: string | null) => v || FIELD_EMPTY },
              { title: '商品', dataIndex: 'name', render: (v: string | null) => v || FIELD_EMPTY },
              { title: '下单数量', dataIndex: 'quantity', width: 110, align: 'right' as const,
                render: (v: string | null) => v ?? FIELD_EMPTY },
            ]}
          />
        ) : <p className="jst-orders-muted">聚水潭订单没有商品明细（平台单常见）。</p>}
      </SectionCard>

      <SectionCard title={`出库批次（${order.shipments.length} 批）`}>
        {order.shipments.length === 0 && <p className="jst-orders-muted">这张订单还没有同步到出库单。</p>}
        <div className="jst-order-batches">
          {order.shipments.map((batch) => (
            <div className="jst-order-batch" key={batch.id}>
              <div className="jst-order-batch-head">
                <div className="jst-order-batch-title">
                  <strong>出库单 {batch.outbound_no}</strong>
                  <StatusDot label={STATUS_LABEL[batch.status] ?? batch.status} tone={batch.status === 'Confirmed' ? 'green' : 'blue'} />
                  {batch.io_date && <span className="jst-orders-muted">{batch.io_date}</span>}
                </div>
                <div className="jst-order-batch-meta">
                  <span>快递：{batch.express_company
                    ? `${batch.express_company}${batch.express_no ? ` · ${batch.express_no}` : ''}`
                    : (batch.express_no || '未回传')}</span>
                  <span>收件人：{batch.receiver_name
                    ? `${batch.receiver_name}${batch.receiver_tail ? `（尾号 ${batch.receiver_tail}）` : ''}`
                    : FIELD_EMPTY}</span>
                  <span>应付：{money(batch.pay_amount)}</span>
                  {batch.buyer_paid_amount != null && <span>买家实付：{money(batch.buyer_paid_amount)}</span>}
                  <span>运费：{money(batch.freight)}</span>
                </div>
              </div>
              {batch.items.length ? (
                <Table
                  rowKey="key"
                  dataSource={batch.items.map((item, index) => ({ ...item, key: String(index) }))}
                  pagination={false}
                  size="small"
                  columns={[
                    { title: 'SKU', dataIndex: 'sku', width: 180, render: (v: string | null) => v || FIELD_EMPTY },
                    { title: '商品', dataIndex: 'name', render: (v: string | null) => v || FIELD_EMPTY },
                    { title: '出库数量', dataIndex: 'qty', width: 100, align: 'right' as const,
                      render: (v: string | null) => v ?? FIELD_EMPTY },
                    { title: '单价', dataIndex: 'sale_price', width: 110, align: 'right' as const,
                      render: (v: string | null) => money(v) },
                    { title: '金额', dataIndex: 'sale_amount', width: 120, align: 'right' as const,
                      render: (v: string | null) => money(v) },
                  ]}
                />
              ) : <p className="jst-orders-muted">这批出库单没有商品明细。</p>}
            </div>
          ))}
        </div>
      </SectionCard>
    </div>
  )
}
