import { useEffect, useState } from 'react'
import {
  Banner, Button, Checkbox, DatePicker, Input, Table, Tabs,
} from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import './jst-orders.css'

import { api } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import OrderLinksSheet from './OrderLinksSheet'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import HelpTip from '../../shared/components/HelpTip'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

interface JstOrder {
  origin: 'jst'
  order_id: string
  order_no: string
  online_order_no: string | null
  shop: string | null
  ordered_at: string | null
  first_shipped_at: string | null
  quote_refs?: { quote_id: number; quote_no: string; version_id: number; version_no: number }[]
  from_quote: boolean
  has_order_snapshot: boolean
  status: string | null
  channel: string
  customer_name: string | null
  distributor_name?: string | null
  distributor_id?: string | null
  buyer_accounts?: string[]
  receiver_hints?: { name: string; phone_tail: string }[]
  salesperson_name: string | null
  /** 聚水潭「导入订单」操作账号：只作待认领提示，不代表业绩归属。 */
  unmatched_staff_name?: string | null
  import_operator?: string | null
  amount: string | null
  paid_amount?: string | null
  unsupported_currency: boolean
  items: { sku: string | null; name: string | null; quantity: string | null }[]
  shipments: {
    id: number
    has_sales_owner?: boolean
    outbound_no: string
    status: string
    customer_id: number | null
    attribution_status: string | null
  }[]
  confirmed_goods: { sku: string; name: string | null; quantity: string }[]
}

const CANCELLED_STATUS: Record<string, string> = {
  Cancelled: '已取消', SentCancelled: '发货后取消', Delete: '已作废',
}
const orderMoney = (value: string | null | undefined, unsupported = false) => {
  if (unsupported) return '币种待核'
  return value == null ? '未提供' : formatMoney(toTwoDecimals(value), 'CNY')
}

const orderAmount = (order: JstOrder) => order.amount != null || order.unsupported_currency
  ? orderMoney(order.amount, order.unsupported_currency) : '待核实'
const assignee = (name: string | null) => name || <span className="jst-orders-muted">待确认</span>

function orderCustomerHints(order: JstOrder) {
  if (order.channel === '供销分销') {
    if (order.distributor_name) return [`分销商：${order.distributor_name}`]
    return order.distributor_id ? [`分销商编号：${order.distributor_id}`] : []
  }
  const recipients = (order.receiver_hints ?? []).map(({ name, phone_tail }) =>
    [name && `收件人：${name}`, phone_tail && `尾号 ${phone_tail}`].filter(Boolean).join(' · '),
  )
  const buyers = order.buyer_accounts ?? []
  return buyers.length ? [`买家：${buyers.join('、')}`, ...recipients] : recipients
}

function OutboundProgress({ shipments }: JstOrder) {
  if (!shipments.length) return <span className="jst-orders-muted">暂无记录</span>
  const confirmed = shipments.filter(batch => batch.status === 'Confirmed').length
  const pending = shipments.filter(batch => ['WaitConfirm', 'OuterConfirming'].includes(batch.status)).length
  const other = shipments.length - confirmed - pending
  const headline = [
    confirmed ? `已确认 ${confirmed} 批` : '',
    pending ? `待确认 ${pending} 批` : '',
    other ? `其他状态 ${other} 批` : '',
  ].filter(Boolean).join(' · ')
  return <span className="jst-orders-progress">{headline}</span>
}

function ShippedProducts({ goods }: { goods: JstOrder['confirmed_goods'] }) {
  const labels = goods.map(item => `${item.name || item.sku || '未命名产品'} × ${item.quantity}`)
  if (!labels.length) return <span className="jst-orders-muted">—</span>
  return <div className="jst-orders-products" title={labels.join('、')}>
    <span>{goods[0].name || goods[0].sku || '未命名产品'}</span>
    <b>× {goods[0].quantity}</b>
    {labels.length > 1 && <small>共 {labels.length} 种</small>}
  </div>
}

export default function JstOrdersPage() {
  const currentUser = useAuthStore((state) => state.user)
  const scope = currentUser?.data_scope
  const [onlineNo, setOnlineNo] = useState('')
  const [filters, setFilters] = useState<{date_from?: string; date_to?: string; online_no: string}>({online_no: ''})
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [quoteTab, setQuoteTab] = useState('matched')
  const [mine, setMine] = useState(false)
  const [includeCancelled, setIncludeCancelled] = useState(false)
  const sort = 'newest'
  const { can } = usePermissions()
  const [linksOpen, setLinksOpen] = useState(false)
  const orders = useQuery({
    queryKey: ['jst-orders', filters, page, pageSize, mine, sort, includeCancelled, 'quote-match', quoteTab, currentUser?.id],
    queryFn: ({signal}) => api.get<{
      items: JstOrder[]
      has_next: boolean
      total: number
    }>('/orders/jst', {
      ...filters, online_no: filters.online_no || undefined, page, page_size: pageSize, mine, sort,
      include_cancelled: includeCancelled, quote_matched: quoteTab === 'matched',
    }, {signal}),
    staleTime:30000, retry: false, refetchOnWindowFocus: false,
  })
  // 输入即查：停止输入 300ms 后自动查询，日期区间变更同样立即生效
  useEffect(() => {
    const online_no = onlineNo.trim()
    if (online_no === filters.online_no) return
    const timer = setTimeout(() => {
      setFilters(prev => ({ ...prev, online_no }))
      setPage(1)
    }, 300)
    return () => clearTimeout(timer)
  }, [onlineNo, filters.online_no])

  function applyDates(date_from?: string, date_to?: string) {
    setFilters({date_from, date_to, online_no: onlineNo.trim()})
    setPage(1)
  }

  return (
    <div className="page-container">
      <PageHeader title="订单中心" subtitle="查看已出库的线下订单和报价转单，分销数据请到客户档案查看" />
      <SectionCard className="jst-orders-card auto-height">
        <Tabs activeKey={quoteTab} onChange={key => { setQuoteTab(key); setPage(1) }}>
          <Tabs.TabPane itemKey="matched" tab="已匹配报价" />
          <Tabs.TabPane itemKey="unmatched" tab="未匹配报价" />
        </Tabs>
        <form className="jst-orders-filters"
          onSubmit={(event) => {
            event.preventDefault()
            const {date_from, date_to} = filters
            const online_no = onlineNo.trim()
            const next = { date_from, date_to, online_no }
            if (page === 1 && date_from === filters.date_from && date_to === filters.date_to && online_no === filters.online_no) {
              void orders.refetch({cancelRefetch:false})
            }
            setFilters(next)
            setPage(1)
          }}>
          <div className="jst-orders-filter-field jst-orders-filter-date">
            <span id="jst-order-date-label">首批出库日期</span>
            <DatePicker type="dateRange" showClear placeholder={['不限开始日期', '不限结束日期']}
              value={filters.date_from && filters.date_to ? [filters.date_from, filters.date_to] : []}
              aria-labelledby="jst-order-date-label" onClear={() => applyDates()}
              onChange={(_, value) => {
                const [from, to] = Array.isArray(value) ? value : []
                if ((from || to) && (!from || !to)) return
                if (from instanceof Date || to instanceof Date) return
                applyDates(from || undefined, to || undefined)
              }} />
          </div>
          <div className="jst-orders-filter-field">
            <label htmlFor="jst-order-search">搜索</label>
            <Input id="jst-order-search" value={onlineNo} onChange={setOnlineNo}
              maxLength={100} placeholder={'客户 / 买家账号 / 订单号 / 收件人'} showClear />
          </div>
          <Button htmlType="submit" type="primary" theme="light" loading={orders.isFetching}>查询</Button>
          <Checkbox checked={scope === 'self' || mine} disabled={scope === 'self'}
            onChange={(event) => { setMine(!!event.target.checked); setPage(1) }}>只看我的</Checkbox>
          <Checkbox checked={includeCancelled}
            onChange={(event) => { setIncludeCancelled(!!event.target.checked); setPage(1) }}>含已取消</Checkbox>
        </form>
        {orders.isError && <Banner type="warning" description={orders.error.message} />}
        {orders.data && <div className="jst-orders-meta">
          <span>共 <strong>{orders.data.total}</strong> 单</span>
        </div>}
        {!orders.isError && <div className="jst-orders-scroll"><Table<JstOrder> className="jst-orders-table" size="small" rowKey="order_id" dataSource={orders.data?.items ?? []}
          loading={orders.isLoading} pagination={false} empty={mine || scope === 'self'
            ? '当前条件下没有归属给你的订单'
            : filters.online_no || filters.date_from ? '没有符合条件的订单' : quoteTab === 'matched' ? '暂无已匹配报价的订单' : '暂无未匹配报价的订单'}
          columns={[
            { title: can('quote:view') ? '订单号 / 对应报价' : '订单号', dataIndex: 'order_id', width: can('quote:view') ? 184 : 120,
              render: (value: string, row: JstOrder) =>
                <div>
                  <Link className="jst-orders-number-link" to={`/orders/jst/${row.order_id}`}>{value}</Link>
                  {can('quote:view') && (quoteTab === 'unmatched'
                    ? <div><Link to={`/orders/jst/${row.order_id}`}>核对报价</Link></div>
                    : row.quote_refs?.length ? row.quote_refs.map(ref =>
                      <div key={ref.version_id}><Link to={`/quotes/${ref.quote_id}?version=${ref.version_id}`}>
                        {ref.quote_no} · V{ref.version_no}
                      </Link></div>)
                    : <div className="jst-orders-muted">报价详情不可用</div>)}
                </div> },
            { title: '客户', dataIndex: 'customer_name',
              render: (_: string | null, row: JstOrder) => {
                if (row.customer_name) {
                  const ids = new Set(row.shipments.map(batch => batch.customer_id).filter(Boolean))
                  const id = ids.size === 1 ? [...ids][0] : null
                  return <div className="jst-business-customer" title={row.customer_name}>
                    {id && can('customer:view') ? <Link to={`/customers/${id}?tab=orders`}>{row.customer_name}</Link> : row.customer_name}
                  </div>
                }
                const hints = orderCustomerHints(row)
                const hasBuyer = row.channel !== '供销分销' && Boolean(row.buyer_accounts?.length)
                const secondary = hasBuyer ? hints.slice(1) : hints
                return (
                  <div className="jst-orders-customer-context">
                    {hasBuyer && <strong className="jst-orders-customer-hint" title={hints[0]}>{hints[0]}</strong>}
                    {(!hasBuyer || secondary.length > 0) && (
                      <span className="jst-orders-customer-hint" title={secondary.join('、')}>
                        {secondary[0] || '暂无客户线索'}{secondary.length > 1 ? `（另 ${secondary.length - 1} 条）` : ''}
                      </span>
                    )}
                  </div>
                )
              } },
            { title: '出库产品及数量', width: '23%',
              render: (_: unknown, row: JstOrder) => <ShippedProducts goods={row.confirmed_goods} /> },
            { title: '业务员', dataIndex: 'salesperson_name', width: 136,
              render: (name: string | null, row: JstOrder) => name
                ? <div className="jst-orders-staff" title={name}>{assignee(name)}</div>
                : row.unmatched_staff_name
                  ? <div><div className="jst-orders-staff" title={row.unmatched_staff_name}>{row.unmatched_staff_name}</div>
                    <Button size="small" theme="borderless" onClick={() => setLinksOpen(true)}>待匹配</Button></div>
                : row.import_operator
                  ? <span className="jst-orders-muted" title={`聚水潭导入账号：${row.import_operator}；只是提示，不代表业绩归属`}>导入：{row.import_operator}</span>
                  : assignee(null) },
            { title: '首批出库', dataIndex: 'first_shipped_at', width: 124,
              render: (value: string | null, row: JstOrder) => <div title={value ?? undefined}>
                {value?.slice(0, 10) || '—'}
                {row.status && CANCELLED_STATUS[row.status] &&
                  <StatusDot label={CANCELLED_STATUS[row.status]} tone="grey" />}
              </div> },
            { title: <span className="jst-orders-column-title">整单应付 <HelpTip forLabel="整单应付"
              text="按聚水潭原订单计算，分批出库只计一次。未取得金额的订单标为待核实" /></span>, width: 130, align: 'center',
              render: (_: unknown, row: JstOrder) => (
                ['Cancelled', 'SentCancelled', 'Delete', 'cancelled'].includes(row.status ?? '') ? '—' : orderAmount(row)
              ) },
            { title: <span className="jst-orders-column-title">出库进度 <HelpTip forLabel="出库进度"
              text="按出库单状态汇总批次，产品数量仅统计已确认出库" /></span>,
              width: 116, render: (_: unknown, row: JstOrder) => <OutboundProgress {...row} /> },
            ...(can('payment:view') ? [{
              title: '回款', width: 98, render: (_: unknown, row: JstOrder) =>
                row.origin === 'jst' && row.from_quote && !CANCELLED_STATUS[row.status ?? '']
                  ? <Link to={`/receivables?order=${row.order_id}`}>查看回款</Link> : '—',
            }] : []),
          ]} /></div>}
        {orders.data && orders.data.total > pageSize && <div className="jst-orders-pagination">
          <AppPagination page={page} pageSize={pageSize} total={orders.data.total} showTotal
            onPageChange={(next) => { setPage(next) }}
            onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
        </div>}
      </SectionCard>
      <OrderLinksSheet visible={linksOpen} onClose={() => setLinksOpen(false)} />
    </div>
  )
}
