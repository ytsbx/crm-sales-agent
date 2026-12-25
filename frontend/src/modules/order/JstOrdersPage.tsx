import { amountGap } from './verification'
import { useEffect, useState } from 'react'
import {
  Banner, Button, Checkbox, DatePicker, Input, Popover, Table, Tabs,
} from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import './jst-orders.css'

import { api } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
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
  product_gross: string | null
  cost_adjustment?: {original:string; adjustment:string; adjusted:string} | null
  quote_refs?: { quote_id: number; quote_no: string; version_id: number }[]
  payment_status?: string | null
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

const orderAmount = (order: JstOrder) => order.amount != null
  ? orderMoney(order.amount, order.unsupported_currency) : amountGap(order)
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

function ShippedProducts({ row }: { row: JstOrder }) {
  const goods = row.confirmed_goods
  if (!goods.length) return <span className="jst-orders-muted">—</span>
  const line = (item: typeof goods[number], preview = false) => (
    <div className="jst-product-line">
      <div>
        <div>{item.name || item.sku}</div>
        <div className="jst-product-meta">
          {item.name && <span>{item.sku}</span>}
          {preview && <span className="jst-product-count">共 {goods.length} 项 · 悬浮查看</span>}
        </div>
      </div>
      <strong>{item.quantity}</strong>
    </div>
  )
  if (goods.length === 1) return line(goods[0])
  return <Popover trigger="hover" position="bottom" autoAdjustOverflow closeOnEsc
    mouseEnterDelay={150} mouseLeaveDelay={220} spacing={4}
    content={<section className="jst-goods-panel">
      <header><b>订单 {row.order_id}</b><span>共 {goods.length} 项</span></header>
      <div className="jst-product-line jst-product-heading"><span>产品名称 / 编码</span><span>销售数量</span></div>
      <div className="jst-goods-list" tabIndex={0} aria-label="全部商品明细">
        {goods.map((item, index) => <div key={index}>{line(item)}</div>)}
      </div>
    </section>}>
    <div className="jst-product-preview" tabIndex={0}>{line(goods[0], true)}</div>
  </Popover>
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
  const showQuoteLinks = quoteTab === 'matched' && can('quote:view')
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
      <PageHeader
        title={(
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
            订单中心
            <HelpTip
              forLabel="订单中心展示规则"
              text="订单中心仅展示截至昨日出库的订单；当天出库的订单次日自动进入列表，商品毛利也会在日结后显示。"
            />
          </span>
        )}
        subtitle="查看截至昨日已出库的线下订单和报价转单，分销数据请到客户档案查看"
      />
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
        {!orders.isError && <div className="jst-orders-scroll"><Table<JstOrder> className={showQuoteLinks ? "jst-orders-table jst-orders-with-quotes" : "jst-orders-table"} size="small" rowKey="order_id" dataSource={orders.data?.items ?? []}
          loading={orders.isLoading} pagination={false} empty={mine || scope === 'self'
            ? '当前条件下没有归属给你的订单'
            : filters.online_no || filters.date_from ? '没有符合条件的订单' : quoteTab === 'matched' ? '暂无已匹配报价的订单' : '暂无未匹配报价的订单'}
          columns={[
            { title: '订单号', dataIndex: 'order_id', width: 90, align: 'center',
              render: (value: string, row: JstOrder) =>
                <div><Link className="jst-orders-number-link" to={`/orders/jst/${value}`}>{value}</Link>
                  {row.status && CANCELLED_STATUS[row.status] &&
                    <div><StatusDot label={CANCELLED_STATUS[row.status]} tone="grey" /></div>}
                </div> },
            ...(showQuoteLinks ? [{
              title: '对应报价', width: 140, align: 'center' as const,
              render: (_: unknown, row: JstOrder) => row.quote_refs?.length ? row.quote_refs.map(ref =>
                <div key={ref.version_id}>
                  <Link className="jst-orders-quote-link" to={`/quotes/${ref.quote_id}?version=${ref.version_id}`}>
                    {ref.quote_no}
                  </Link>
                </div>) : <span className="jst-orders-muted">报价详情不可用</span>,
            }] : []),
            { title: <div style={{textAlign:'left'}}>客户</div>, dataIndex: 'customer_name',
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
            { title: <div className="jst-product-line jst-product-heading"><span>产品名称 / 编码</span><span>销售数量</span></div>,
              width: '32%', render: (_: unknown, row: JstOrder) => <ShippedProducts row={row} /> },
            { title: '业务员', dataIndex: 'salesperson_name', width: 96,
              render: (name: string | null, row: JstOrder) => name
                ? <div className="jst-orders-staff" title={name}>{assignee(name)}</div>
                : row.unmatched_staff_name
                  ? <div className="jst-orders-staff" title="聚水潭业务员，尚未关联 CRM 账号">{row.unmatched_staff_name}</div>
                : row.import_operator
                  ? <span className="jst-orders-muted" title={`聚水潭导入账号：${row.import_operator}；只是提示，不代表业绩归属`}>导入：{row.import_operator}</span>
                  : assignee(null) },
            { title: <span className="jst-orders-column-title">总金额 <HelpTip forLabel="总金额"
              text="按聚水潭整单应付计算，分批出库只计一次。缺少应付金额时标明缺项" /></span>, width: 104, align: 'center',
              render: (_: unknown, row: JstOrder) => (
                ['Cancelled', 'SentCancelled', 'Delete', 'cancelled'].includes(row.status ?? '') ? '—' : orderAmount(row)
              ) },
            { title: <span className="jst-orders-column-title">商品毛利 <HelpTip forLabel="商品毛利"
              text="销售净额减去商品成本，未扣实际运费。缺少净额或商品成本时无法计算。" /></span>,
              width: 132, render: (_: unknown, row: JstOrder) =>
                CANCELLED_STATUS[row.status ?? ''] ? '—' : row.product_gross == null
                  ? <span className="jst-orders-muted">{row.unsupported_currency ? '仅支持人民币' : '净额或成本待核'}</span>
                  : <>{orderMoney(row.product_gross, row.unsupported_currency)}
                    {row.cost_adjustment && <div><HelpTip forLabel="成本已调整"
                      text={`聚胜算原始成本 ¥${row.cost_adjustment.original}，手动调整 ¥${row.cost_adjustment.adjustment}，调整后成本 ¥${row.cost_adjustment.adjusted}`} /> 成本已调整</div>}</> },
            ...(can('payment:view') ? [{
              title: '回款', width: 92, render: (_: unknown, row: JstOrder) =>
                CANCELLED_STATUS[row.status ?? ''] ? '已取消' : row.payment_status
                  ? <Link to={`/receivables?order=${row.order_id}`}>
                      {['已结清', '未结清'].includes(row.payment_status) ? '月结' : ''}{row.payment_status}
                    </Link> : <span className="jst-orders-muted">暂无记录</span>,
            }] : []),
          ]} /></div>}
        {orders.data && orders.data.total > pageSize && <div className="jst-orders-pagination">
          <AppPagination page={page} pageSize={pageSize} total={orders.data.total} showTotal
            onPageChange={(next) => { setPage(next) }}
            onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
        </div>}
      </SectionCard>
    </div>
  )
}
