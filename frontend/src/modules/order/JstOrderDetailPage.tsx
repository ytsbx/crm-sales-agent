import { amountGap } from './verification'
import { usePermissions } from '../../shared/hooks/permissions'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Table, Tooltip } from '@douyinfe/semi-ui'
import { IconAlertCircle, IconFile, IconInbox, IconList, IconRefresh, IconSend } from '@douyinfe/semi-icons'
import type { ReactNode } from 'react'

import './jst-orders.css'
import { receivableParty, useJstReceivables } from './JstReceivables'
import JstQuoteLink from './JstQuoteLink'
import JstCancelOrderButton from './JstCancelOrderButton'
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

function SecHead({ tone, icon, children, chip }: {
  tone: string; icon: ReactNode; children: ReactNode; chip?: { tone: string; text: string }
}) {
  return (
    <span className="ds-head">
      <span className={`ds-icon tone-${tone}`}>{icon}</span>
      <span className="ds-head-title">{children}</span>
      {chip && <span className={`ds-chip tone-${chip.tone}`}>{chip.text}</span>}
    </span>
  )
}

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
  sku_margin?: string | null
  base_price: string | null
}

interface Batch {
  id: number
  outbound_no: string
  internal_order_no?: string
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

interface Replacement {
  order_id: string
  original_id: string
  case_id: string
  kind: string
  slips: string[]
}

interface AfterSale {
  case_id: string
  type: string | null
  status: string | null
  platform_status: string | null
  goods_status: string | null
  refund_amount: string | null
  buyer_received_refund: string | null
  modified_at: string | null
}

interface PurchaseComparison {
  sku: string
  date: string
  order_id: string
  previous_qty: string
  qty: string
  qty_change: string
  previous_price: string | null
  price: string | null
  price_change: string | null
}

function change(value: string | null, price = false) {
  if (value == null) return '—'
  const n = Number(value)
  if (!n) return '不变'
  return (n > 0 ? '+' : '−') + (price ? money(String(Math.abs(n))) : String(Math.abs(n)))
}

interface Detail {
  review_reasons?: { order_id: string; title: string; detail: string; case_id: string }[]
  freight_result?: { state: string; expense?: string; estimated?: string; estimate_source?: string; estimated_profit?: string; income?: string; difference?: string; profit?: string } | null
  repeat?: { matches: PurchaseComparison[] } | null
  order_id: string
  online_order_no: string | null
  ordered_at: string | null
  first_shipped_at: string
  has_order_snapshot: boolean
  submission_receipt?: boolean
  source_quote_id?: number
  can_cancel?: boolean
  order_snapshot_restricted?: boolean
  shop: string | null
  status: string | null
  channel: string | null
  order_type: string | null
  amount: string | null
  paid_amount: string | null
  paid_at: string | null
  after_sales: AfterSale[]
  service_parent?: Replacement | null
  replacements?: Replacement[]
  distributor_name: string | null
  sales_staff_name: string | null
  customer_name: string | null
  salesperson_name: string | null
  items: DetailItem[]
  shipments: Batch[]
}

/** 聚水潭订单状态中文（与列表页保持同一套口径）。 */
const ORDER_STATUS: Record<string, string> = {
  Confirmed: '已确认', WaitPay: '待付款', WaitConfirm: '已付款待审核', WaitFConfirm: '待财务审核',
  WaitSend: '待发货', Delivering: '发货中', WaitOuterSent: '待外仓发货',
  Sent: '已发货', OuterSent: '外仓已发货', SentCancelled: '发货后取消',
  Cancelled: '已取消', Question: '异常', Merged: '已合并', Split: '已拆分',
  Delete: '已作废', Archive: '已归档', Finished: '已完成',
}
const ORDER_TONE: Record<string, 'amber' | 'blue' | 'green' | 'red'> = {
  Confirmed: 'green', WaitPay: 'amber', WaitConfirm: 'amber', WaitFConfirm: 'amber', WaitSend: 'blue',
  Delivering: 'blue', WaitOuterSent: 'blue', Sent: 'green', OuterSent: 'green',
  Finished: 'green', Question: 'red',
}

const AFTER_SALE_STATUS: Record<string, string> = {
  WaitConfirm: '待确认', Confirmed: '已确认', Cancelled: '已取消', Delete: '已作废',
  WAIT_SELLER_AGREE: '待卖家同意', WAIT_BUYER_RETURN_GOODS: '待买家退货',
  WAIT_SELLER_CONFIRM_GOODS: '待卖家收货', SELLER_REFUSE_BUYER: '卖家已拒绝',
  WAIT_SELLER_DELIVER_GOODS: '待卖家发货', REISSUE_SELLER_DELIVERY: '已补发',
  CLOSED: '已关闭', SUCCESS: '退款成功',
}

const GOODS_STATUS: Record<string, string> = {
  BUYER_NOT_RECEIVED: '买家未收货', BUYER_RECEIVED: '买家已收货',
  BUYER_RETURNED_GOODS: '买家已退货', SELLER_RECEIVED: '卖家已收到退货',
}

const money = (value: string | null | undefined) =>
  value == null ? '—' : formatMoney(toTwoDecimals(value), 'CNY')

const freightMoney = (value: string) => formatMoney(value, 'CNY')

const FIELD_EMPTY = '—'

export default function JstOrderDetailPage() {
  const { orderId } = useParams<{ orderId: string }>()
  const { can } = usePermissions()
  const navigate = useNavigate()
  const detail = useQuery({
    queryKey: ['jst-order-detail', orderId],
    queryFn: () => api.get<Detail>(`/orders/jst/${orderId}`),
    retry: false,
    refetchOnWindowFocus: false,
  })

  const root = detail.data?.order_id
  const showPayment = Boolean(root && can('payment:view') && !detail.data?.order_snapshot_restricted && !detail.data?.submission_receipt)
  const bills = useJstReceivables(root ?? '', 1, showPayment)
  const bill = showPayment ? bills.data?.items.find(row => row.jst_order_id === root) : undefined

  const party = receivableParty(detail.data?.customer_name ? detail.data : bill)

  if (detail.isLoading) {
    return <div className="jst-order-detail-page"><SectionCard><p className="jst-orders-muted">加载中…</p></SectionCard></div>
  }
  if (detail.isError || !detail.data) {
    return (
      <div className="jst-order-detail-page">
        <Banner type="danger" description="订单加载失败，可能已过同步范围或没有查看权限" />
        <Button theme="borderless" onClick={() => navigate('/orders')}>返回订单中心</Button>
      </div>
    )
  }
  const order = detail.data

  return (
    <div className="jst-order-detail-page">
      <PageHeader
        className="jst-order-page-header"
        title={`聚水潭订单 ${order.order_id}`}
        subtitle={[order.shop, order.first_shipped_at && `首批出库 ${order.first_shipped_at}`].filter(Boolean).join(' · ')}
        extra={<div className="jst-order-actions">
          {order.can_cancel && <JstCancelOrderButton orderId={order.order_id} />}
          <Button theme="light" onClick={() => navigate('/orders')}>返回订单中心</Button>
        </div>}
      />

      {order.service_parent && (
        <Banner fullMode={false} type="info" closeIcon={null} description={<>
          {order.service_parent.kind} · <Link to={`/orders/jst/${order.service_parent.original_id}`}>原订单 {order.service_parent.original_id}</Link>
          {' · '}售后单 {order.service_parent.case_id} · 不重复计入业绩
        </>} />
      )}
      {!order.has_order_snapshot && (
        <Banner fullMode={false} type="info" description={order.order_snapshot_restricted
          ? '以下显示当前权限范围内已确认的出库批次'
          : '原订单尚未同步，以下显示已确认出库及已取得的付款信息'} />
      )}
      {order.review_reasons?.map((r, i) => <Banner key={i} fullMode={false} type="warning"
        description={<><strong>{r.title}</strong> · 订单 {r.order_id}{r.case_id && ' · 售后单 ' + r.case_id}　{r.detail}</>} />)}
      <SectionCard title={<SecHead tone="blue" icon={<IconFile size="small" />}>订单信息</SecHead>}
        extra={order.source_quote_id && (
          <Link className="jst-order-source-link" to={`/quotes/${order.source_quote_id}`}>查看原报价</Link>
        )}>
        <div className="jst-order-kv">
          <div><span>{party?.label ?? '客户'}</span><strong>{party?.name ?? '待认领'}</strong></div>
          <div><span>业务员</span><strong>{order.salesperson_name || '待确认'}</strong></div>
          <div className="jst-order-total"><span>整单应付</span><strong>{order.amount == null ? amountGap(order) : money(order.amount)}</strong></div>
          <div><span>聚水潭已付</span><strong>{order.paid_amount == null ? (order.order_snapshot_restricted ? '原单受限' : '未取得实付金额') : money(order.paid_amount)}</strong>
            {bill && <Link to={`/receivables?order=${order.order_id}`}>{bill.payment_status ?? '查看回款'}</Link>}
          </div>
          {order.status && <div><span>订单状态</span>
            <StatusDot label={ORDER_STATUS[order.status] ?? order.status} tone={ORDER_TONE[order.status]} />
          </div>}
          {order.distributor_name && <div><span>分销商</span><strong>{order.distributor_name}</strong></div>}
          {order.online_order_no && <div><span>线上单号</span><strong>{order.online_order_no}</strong></div>}
          {order.freight_result && <>
            {order.freight_result.estimated != null && <div><span>预估运费（{order.freight_result.estimate_source}）</span><strong>{freightMoney(order.freight_result.estimated)}</strong></div>}
            {order.freight_result.estimated_profit != null && <div><span>预估毛利（按报价成本）</span><strong>{freightMoney(order.freight_result.estimated_profit)}</strong></div>}
            <div><span>实际运费</span><strong>{order.freight_result.expense == null
              ? order.freight_result.state : freightMoney(order.freight_result.expense)}</strong></div>
            {order.freight_result.income != null && <div><span>向客户收取运费</span><strong>{freightMoney(order.freight_result.income)}</strong></div>}
            {order.freight_result.difference != null && <div><span>运费差额</span><strong>{freightMoney(order.freight_result.difference)}</strong></div>}
            {order.freight_result.profit != null && <div><span>实际毛利（按报价成本）</span><strong>{freightMoney(order.freight_result.profit)}</strong></div>}
          </>}
        </div>
      </SectionCard>

      {!order.source_quote_id && <JstQuoteLink key={order.order_id} root={order.order_id} />}
      {order.repeat && <SectionCard title={<SecHead tone="purple" icon={<IconRefresh size="small" />}
        chip={{ tone: 'purple', text: order.repeat.matches.length ? `${order.repeat.matches.length} 个相同 SKU` : '可对比历史' }}>老客户复购</SecHead>}>
        {order.repeat.matches.length > 0 ? <Table
          rowKey="sku" dataSource={order.repeat.matches} pagination={false} size="small"
          columns={[
            { title: 'SKU', dataIndex: 'sku' },
            { title: '上次订单', render: (_, r: PurchaseComparison) =>
              <Link to={`/orders/jst/${r.order_id}`}>{r.order_id} · {r.date}</Link> },
            { title: '上次 → 本次数量', render: (_, r: PurchaseComparison) =>
              `${Number(r.previous_qty)} → ${Number(r.qty)}（${change(r.qty_change)}）` },
            { title: '上次 → 本次单价', render: (_, r: PurchaseComparison) =>
              `${money(r.previous_price)} → ${money(r.price)}（${change(r.price_change, true)}）` },
          ]} /> : <p>有历史订单，未找到可直接对比的相同 SKU</p>}
        <p className="jst-orders-muted">按可见的已出库订单逐款对比聚水潭下单单价和数量。赠品、套装拆行不参与，多种单价不计算差额</p>
      </SectionCard>}
      {order.has_order_snapshot && <SectionCard title={<SecHead tone="orange" icon={<IconList size="small" />} chip={{ tone: 'orange', text: `${order.items.length} 条` }}>下单明细</SecHead>}>
        {order.items.length ? (
          <Table
            rowKey="key"
            className="jst-order-line-table"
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
        ) : <p className="jst-orders-muted">聚水潭订单没有商品明细（平台单常见）</p>}
      </SectionCard>}

      <SectionCard title={<SecHead tone="green" icon={<IconInbox size="small" />} chip={{ tone: 'green', text: `${order.shipments.length} 批` }}>出库批次</SecHead>}>
        {order.shipments.length === 0 && (
          <p className="jst-order-empty">
            {order.status === 'Cancelled' || order.status === 'Delete'
              ? '订单已取消，无出库记录'
              : '暂无出库记录'}
          </p>
        )}
        <div className="jst-order-batches">
          {order.shipments.map((batch) => (
            <div className="jst-order-batch" key={batch.id}>
              <div className="jst-order-batch-head">
                <div className="jst-order-batch-title">
                  <strong>出库单 {batch.outbound_no}</strong>
                  {batch.internal_order_no && batch.internal_order_no !== order.order_id && (
                    <span className="jst-orders-muted">子单 {batch.internal_order_no}</span>
                  )}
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
                  <span>买家支付运费：{money(batch.freight)}</span>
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
                    { title: <Tooltip content="按该行出库金额减去商品成本后除以出库金额，未扣运费、整单优惠及后续退款">
                        <span>出库毛利率</span></Tooltip>, dataIndex: 'sku_margin', width: 125, align: 'right' as const,
                      render: (v: string | null) => v ?? FIELD_EMPTY },
                  ]}
                />
              ) : <p className="jst-orders-muted">这批出库单没有商品明细</p>}
            </div>
          ))}
        </div>
      </SectionCard>
      {!!order.replacements?.length && (
        <SectionCard title={<SecHead tone="teal" icon={<IconSend size="small" />} chip={{ tone: 'teal', text: `${order.replacements?.length ?? 0} 条` }}>换货与补发</SecHead>}>
          <Table<Replacement> rowKey="order_id" pagination={false} size="small" dataSource={order.replacements}
            columns={[
              { title: '类型', dataIndex: 'kind' },
              { title: '售后单号', dataIndex: 'case_id' },
              { title: '关联订单', dataIndex: 'order_id', render: (id: string) => <Link to={`/orders/jst/${id}`}>{id}</Link> },
              { title: '已确认出库单号', dataIndex: 'slips', render: (ids: string[]) => ids.join('、') },
              { title: '业绩', render: () => '不重复计入' },
            ]}
          />
        </SectionCard>
      )}
      {!!order.after_sales?.length && <SectionCard title={<SecHead tone="pink" icon={<IconAlertCircle size="small" />} chip={{ tone: 'pink', text: `${order.after_sales?.length ?? 0} 条` }}>退货与退款</SecHead>}>
          <Table<AfterSale>
            rowKey="case_id"
            dataSource={order.after_sales}
            pagination={false}
            size="small"
            columns={[
              { title: '售后单号', dataIndex: 'case_id' },
              { title: '类型', dataIndex: 'type', render: (v: string | null) => v || FIELD_EMPTY },
              { title: '处理进度', render: (_: unknown, row: AfterSale) => {
                const status = row.platform_status || row.status
                return status ? AFTER_SALE_STATUS[status] ?? status : FIELD_EMPTY
              } },
              { title: '退货状态', dataIndex: 'goods_status', render: (v: string | null) =>
                v ? GOODS_STATUS[v] ?? v : FIELD_EMPTY },
              { title: '售后退款金额', dataIndex: 'refund_amount', align: 'right' as const, render: money },
              { title: '买家实退', dataIndex: 'buyer_received_refund', align: 'right' as const, render: money },
              { title: '更新时间', dataIndex: 'modified_at', render: (v: string | null) => v || FIELD_EMPTY },
            ]}
          />
      </SectionCard>}
    </div>
  )
}
