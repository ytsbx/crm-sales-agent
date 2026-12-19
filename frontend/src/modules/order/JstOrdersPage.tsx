import { subtotal, type PartialTotals } from './OrderSubtotal'
import DistributorOrders from './DistributorOrders'
import { useEffect, useState } from 'react'
import {
  Tabs, Tooltip, Banner, Button, Checkbox, DatePicker, Input, Modal, Select, Table, Toast,
} from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import './jst-orders.css'

import { api } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { listCustomers } from '../../shared/api/customer'
import CustomerCreateModal from '../customer/CustomerCreateModal'
import { exportShipments } from '../../shared/api/shipment'
import OrderLinksSheet from './OrderLinksSheet'
import ShipmentClaimQueue from '../shipment/ShipmentClaimQueue'
import { useCustomerClaim } from '../shipment/CustomerClaimPreview'
import { listUsers } from '../../shared/api/system'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import HelpTip from '../../shared/components/HelpTip'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

type CustomerGroup = PartialTotals & {
  code: string; name: string; latest: string; count: number
  zero_cost?: boolean; freight?: string | null; product_gross?: string | null; missing_cost?: number; missing_freight?: number
  latest_buyer?: string | null; latest_order?: string; shop?: string; shops?: string[]; staff?: string
  batch_count?: number; refund_count?: number
  net: string | null; refund: string; gross: string | null
}

type Overview = {
  net: string | null; refund: string | null; product_gross: string | null
  net_missing: number; refund_missing: number; product_gross_missing: number
}

function groupMargin(row: CustomerGroup, actual: boolean) {
  const amount = actual ? row.gross : row.product_gross
  if (amount != null) return orderMoney(amount)
  const partial = subtotal(row, actual ? 'gross' : 'product_gross')
  if (partial) return partial
  const reasons = [
    row.net == null && '缺销售净额',
    (row.zero_cost || row.missing_cost) && '成本待核实',
    actual && row.missing_freight && '待运费结算',
  ].filter(Boolean)
  return <span className="drp-muted">{reasons.map(reason =>
    <span style={{display:'block'}} key={String(reason)}>{reason}</span>
  )}{!reasons.length && '待核实'}</span>
}

interface JstOrder {
  origin: 'jst'
  order_id: string
  order_no: string
  online_order_no: string | null
  shop: string | null
  ordered_at: string | null
  first_shipped_at: string | null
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

/** 认领弹窗的客户远程搜索选择器，交互与出货台账保持一致。 */
function CustomerSelect({ value, created, onChange }: {
  value: number | null
  created: { id: number; name: string } | null
  onChange: (v: number | null) => void
}) {
  const [keyword, setKeyword] = useState('')
  const query = useQuery({
    queryKey: ['jst-order-customer-search', keyword], staleTime: 30000,
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
  })
  const options = (query.data?.items ?? []).map((customer) => ({ label: customer.name, value: customer.id }))
  if (created?.id === value && !options.some((option) => option.value === created.id)) {
    options.unshift({ label: created.name, value: created.id })
  }
  return (
    <Select
      aria-label="客户"
      filter
      remote
      showClear
      placeholder="搜索客户名称"
      style={{ width: '100%' }}
      value={value ?? undefined}
      onSearch={setKeyword}
      onChange={(v) => onChange(typeof v === 'number' ? v : null)}
      loading={query.isLoading}
      optionList={options}
    />
  )
}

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

function claimableBatches(order: JstOrder) {
  return order.shipments.filter(
    (batch) => batch.customer_id == null && !['Delete', 'Cancelled', 'SentCancelled'].includes(batch.status),
  )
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
  const [view, setView] = useState('customers')
  const dailyFee = view === 'daily-fee'
  const distribution = view === 'distribution'
  const [ownership, setOwnership] = useState('all')
  const pending = ownership === 'pending'
  const [group, setGroup] = useState<CustomerGroup>()
  const [summaryPage, setSummaryPage] = useState(1)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [mine, setMine] = useState(false)
  const [includeCancelled, setIncludeCancelled] = useState(false)
  const sort = 'newest'
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const canClaim = can('customer:update') || can('customer:assign')
  // 认领：可以单张点「待确认」，也可以勾选多张一次挂同一个客户
  const [selectedOrders, setSelectedOrders] = useState<JstOrder[] | null>(null)
  const [claimBuyer, setClaimBuyer] = useState<CustomerGroup | null>(null)
  const [linksOpen, setLinksOpen] = useState(false)
  const [queueOpen, setQueueOpen] = useState(false)
  const [selectedKeys, setSelectedKeys] = useState<(string | number)[]>([])
  const [claimCustomer, setClaimCustomer] = useState<number | null>(null)
  const [chosenOwner, setClaimOwner] = useState<number | null>(null)
  const [claimOwnerEdited, setClaimOwnerEdited] = useState(false)
  const [createdCustomer, setCreatedCustomer] = useState<{ id: number; name: string } | null>(null)
  const [claimNewOpen, setClaimNewOpen] = useState(false)
  const [claimResultLink, setClaimResultLink] = useState<string>()

  function closeClaim() {
    setSelectedOrders(null)
    setClaimBuyer(null)
  }
  function openClaim(rows: JstOrder[], buyer: CustomerGroup | null = null) {
    setSelectedOrders(rows)
    setClaimBuyer(buyer)
    setClaimCustomer(null)
    setClaimOwner(null)
    setClaimOwnerEdited(false)
    setCreatedCustomer(null)
    setClaimNewOpen(false)
  }
  const params = {...filters, online_no: filters.online_no || undefined, mine, sort,
    include_cancelled: includeCancelled, group_view: ownership, page, page_size: pageSize}
  const overviewParams = {...params, page:1, page_size:1, group_overview:true}
  const overviewKey = ['jst-orders', 'overview', overviewParams]
  const groups = useQuery({
    enabled: !distribution && !dailyFee && !group,
    queryKey: ['jst-orders', 'groups', params],
    queryFn: async ({signal}) => {
      const result = await api.get<{items: CustomerGroup[]; count: number; total: number; overview?: Overview}>(
        '/orders/jst', {...params, include_overview: page === 1}, {signal, timeout:60000})
      if (result.overview && !signal.aborted) queryClient.setQueryData(overviewKey, result.overview)
      return result
    },
    staleTime:30000, retry:false, refetchOnWindowFocus:false,
  })
  const overview = useQuery({
    enabled: !distribution && !dailyFee && !group && !!groups.data?.count && !groups.data.overview,
    queryKey: overviewKey,
    queryFn: ({signal}) => api.get<Overview>('/orders/jst', overviewParams, {signal, timeout:60000}),
    staleTime: 180000, retry:false, refetchOnWindowFocus:false,
  })
  const detailParams = {...overviewParams, group_key:group?.code}
  const customerSummary = useQuery({
    enabled: !distribution && !!group,
    queryKey: ['jst-orders', 'customer-summary', detailParams],
    queryFn: ({signal}) => api.get<{items:CustomerGroup[]}>('/orders/jst', detailParams, {signal, timeout:60000}),
    retry:false, refetchOnWindowFocus:false,
  })
  const current = customerSummary.data?.items[0]
  function metric(field: 'net' | 'refund' | 'product_gross') {
    if (!groups.data?.count) return orderMoney('0')
    if (!overview.data) return overview.isError
      ? <Button size="small" theme="borderless" onClick={()=>void overview.refetch()}>重试</Button> : '计算中…'
    const missing = overview.data[(field + '_missing') as 'net_missing' | 'refund_missing' | 'product_gross_missing']
    const value = overview.data[field]
    return <>{value == null ? '待核实' : orderMoney(value)}
      {missing > 0 && <small>{missing} 单未计入</small>}</>
  }
  const prepareClaim = useQuery({
    queryKey: ['buyer-claim-order', claimBuyer?.code, claimBuyer?.latest_order, params],
    enabled: !!claimBuyer,
    retry: false, gcTime: 0, refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      const result = await api.get<{items: JstOrder[]}>('/orders/jst', {
        ...params, group_view: 'pending', group_key: claimBuyer!.code,
        claim_order_id: claimBuyer!.latest_order, page: 1, page_size: 1,
      }, { signal })
      const order = result.items[0]
      if (!order || (claimBuyer?.latest_order && String(order.order_id) !== claimBuyer.latest_order)
          || order.customer_name || !claimableBatches(order).length) {
        throw new Error('订单归属已变化，请刷新列表后再试')
      }
      return [order]
    },
  })
  const claimRows = claimBuyer ? (prepareClaim.data ?? []) : selectedOrders
  const claimReady = !claimBuyer || prepareClaim.isSuccess && !prepareClaim.isFetching
  const ownerNames = [...new Set((claimRows ?? []).map(row =>
    row.salesperson_name || row.unmatched_staff_name).filter(Boolean))]
  const canFillOwner = claimReady && claimRows?.some(row => claimableBatches(row).some(batch =>
    !(batch.has_sales_owner ?? !!(row.salesperson_name || row.unmatched_staff_name))))
  const claimOwner = !canFillOwner ? null : claimOwnerEdited ? chosenOwner : currentUser?.id ?? null
  function showGroup(row: CustomerGroup) {
    setSummaryPage(page)
    setGroup(row)
    setSelectedKeys([])
    setPage(1)
  }
  function backToGroups() {
    setGroup(undefined)
    setSelectedKeys([])
    setPage(summaryPage)
  }
  const orders = useQuery({
    enabled: dailyFee || (!distribution && !!group),
    queryKey: ['jst-orders', filters, page, pageSize, mine, sort, includeCancelled, dailyFee, ownership, group?.code],
    queryFn: () => api.get<{
      items: JstOrder[]
      has_next: boolean
      total: number
    }>('/orders/jst', {
      ...filters, online_no: filters.online_no || undefined, page, page_size: pageSize, mine, sort,
      include_cancelled: includeCancelled, daily_fee:dailyFee, group_view:dailyFee ? undefined : ownership, group_key:group?.code,
    }),
    retry: false, refetchOnWindowFocus: false,
  })
  // 输入即查：停止输入 300ms 后自动查询，日期区间变更同样立即生效
  useEffect(() => {
    const online_no = onlineNo.trim()
    if (online_no === filters.online_no) return
    const timer = setTimeout(() => {
      setSelectedKeys([])
      setFilters(prev => ({ ...prev, online_no }))
      setPage(1)
    }, 300)
    return () => clearTimeout(timer)
  }, [onlineNo, filters.online_no])

  function applyDates(date_from?: string, date_to?: string) {
    setFilters({date_from, date_to, online_no: onlineNo.trim()})
    setSelectedKeys([])
    setPage(1)
  }

  const preview = useCustomerClaim((claimRows ?? []).flatMap(row => claimableBatches(row).map(batch => batch.id)))

  const users = useQuery({
    queryKey: ['jst-order-owner-options'], staleTime: 60000,
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: !!canFillOwner && (can('user:manage') || can('customer:assign') || can('lead:assign')),
  })
  const ownerOptions = (users.data?.items ?? []).map((user) => ({ label: user.name || user.username, value: user.id }))
  if (currentUser && !ownerOptions.some((option) => option.value === currentUser.id)) {
    ownerOptions.unshift({ label: currentUser.name || currentUser.username, value: currentUser.id })
  }
  const claim = useMutation({
    mutationFn: async () => {
      const rows = claimRows ?? []
      const payload = {
        customer_id: claimCustomer as number,
        sales_owner_id: claimOwner,
        preserve_sales_owner: true,
      }
      const { done, backfilled } = await preview.confirm(payload)
      const sourceOrderId = rows.length === 1 && rows[0].origin === 'jst' && !backfilled ? rows[0].order_id : undefined
      return { done, backfilled, customerId: payload.customer_id, sourceOrderId }
    },
    onSuccess: ({ done, backfilled, customerId, sourceOrderId }) => {
      Toast.success(`已关联 ${done + backfilled} 批出库，其中历史出库 ${backfilled} 批`)
      void queryClient.invalidateQueries({ queryKey: ['purchase-signals'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-shipments'] })
      void queryClient.invalidateQueries({ queryKey: ['analysis-board'] })
      const orderFilter = sourceOrderId ? `&jst_order=${encodeURIComponent(sourceOrderId)}` : ''
      setClaimResultLink(done && can('customer:view') ? `/customers/${customerId}?tab=orders${orderFilter}` : undefined)
      closeClaim()
      setGroup(undefined)
      setPage(1)
      setSelectedKeys([])
      void queryClient.invalidateQueries({ queryKey: ['jst-distributors'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-receivables'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
    },
    onError: (e: Error) => Toast.error(e.message || '认领失败'),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customer'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-shipments'] })
    },
  })

  return (
    <div className="page-container">
      {queueOpen && <ShipmentClaimQueue initial={{ kind: 'customer' }} onClose={() => setQueueOpen(false)} />}
      <PageHeader title="订单中心" subtitle="按首批出库日期查询，供销Plus 月结单归入分销订单，已关联报价的订单归入业务订单"
        extra={<div style={{ display: 'flex', gap: 8 }}>
          <Button size="small" theme="light" type="primary" onClick={() => setQueueOpen(true)}>待认领</Button>
          <Button size="small" theme="light" onClick={() => setLinksOpen(true)}>归属设置</Button>
          <Button size="small" theme="light"
            onClick={() => exportShipments({ date_from: filters.date_from, date_to: filters.date_to, status: 'Confirmed' })}>导出全部出货明细</Button>
        </div>} />
      {claimResultLink && (
        <Banner type="success" fullMode={false}
          onClose={() => setClaimResultLink(undefined)}
          description={<Link to={claimResultLink} onClick={() => setClaimResultLink(undefined)}>在客户档案查看已认领订单</Link>} />
      )}
      <SectionCard className="jst-orders-card auto-height">
        <Tabs activeKey={view} onChange={key => {
          setView(key)
          setGroup(undefined)
          setSelectedKeys([])
          setPage(1)
          setOnlineNo('')
          setFilters(f => ({...f, online_no:''}))
        }} style={{marginBottom:16}}>
          <Tabs.TabPane itemKey="customers" tab="业务订单" />
          <Tabs.TabPane itemKey="distribution" tab="分销订单" />
          <Tabs.TabPane itemKey="daily-fee" tab="日发快递费" />
        </Tabs>
        <form className="jst-orders-filters"
          onSubmit={(event) => {
            event.preventDefault()
            const {date_from, date_to} = filters
            const online_no = onlineNo.trim()
            const next = { date_from, date_to, online_no }
            if (page === 1 && date_from === filters.date_from && date_to === filters.date_to && online_no === filters.online_no) {
              if (distribution) void queryClient.invalidateQueries({queryKey:['jst-distributors']})
              else if (dailyFee) void orders.refetch()
              else if (group) { void orders.refetch(); void customerSummary.refetch() }
              else { void groups.refetch({cancelRefetch:false}); if (groups.data?.count && !groups.data.overview) void overview.refetch({cancelRefetch:false}) }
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
              maxLength={100} placeholder={distribution ? '分销商名称 / 编号 / 原订单号' : '客户 / 买家账号 / 订单号 / 收件人'} showClear />
          </div>
          {!distribution && !dailyFee && !group && <div className="jst-orders-filter-field">
            <span>客户归属</span>
            <Select aria-label="客户归属" value={ownership} style={{width:128}}
              optionList={[{value:'all',label:'全部'},{value:'customers',label:'已认领'},{value:'pending',label:'待认领'}]}
              onChange={value=>{ setOwnership(String(value)); setPage(1); setSelectedKeys([]) }} />
          </div>}
          <Button htmlType="submit" type="primary" theme="light" loading={orders.isFetching || groups.isFetching}>查询</Button>
          <Checkbox checked={scope === 'self' || mine} disabled={scope === 'self'}
            onChange={(event) => { setMine(!!event.target.checked); setSelectedKeys([]); setPage(1) }}>只看我的</Checkbox>
          <Checkbox checked={includeCancelled}
            onChange={(event) => { setIncludeCancelled(!!event.target.checked); setSelectedKeys([]); setPage(1) }}>含已取消</Checkbox>
        </form>
        {distribution ? <DistributorOrders params={{date_from:filters.date_from,date_to:filters.date_to,
          keyword:filters.online_no || undefined, mine, include_cancelled:includeCancelled, page, page_size:pageSize}}
          change={setPage} resize={size => {setPageSize(size); setPage(1)}} /> : <>
        {!group && !dailyFee ? <>
          {groups.error && <Banner type="warning" description={groups.error.message} />}
          {groups.data && <div className="customer-overview">
            <div>客户及买家（组）<strong>{groups.data.total.toLocaleString('zh-CN')}</strong></div>
            <div>订单数<strong>{groups.data.count.toLocaleString('zh-CN')}</strong></div>
            <div>销售净额<strong>{metric('net')}</strong></div>
            <div>退款金额<strong>{metric('refund')}</strong></div>
            <div>商品毛利<strong>{metric('product_gross')}</strong></div>
          </div>}
          {pending && <p className="drp-muted">平台共用账号请先确认实际客户，再认领。</p>}
          <div className="customer-ledger">
            <Table<CustomerGroup> rowKey="code" loading={groups.isLoading} pagination={false}
              dataSource={groups.data?.items ?? []} empty={pending ? '暂无待认领客户' : '暂无符合条件的业务订单'}
              columns={[
                {title:pending ? '买家账号' : '客户名称 / 买家账号',render:(_,row) =>
                  <button type="button" className="drp-name" onClick={()=>showGroup(row)}>
                    <strong>{row.name}</strong>
                    {row.latest_buyer && row.latest_buyer !== row.name && <small>买家 {row.latest_buyer}</small>}
                    {row.code.startsWith('order:') && <small>单独核对 · 订单 {row.code.slice(6)}</small>}
                  </button>},
                {title:'下单店铺',width:'21%',render:(_,row)=>
                  <span className="customer-shop-names">{row.shops?.join('、') || row.shop || '待确认'}</span>},
                {title:'业务员',width:152,render:(_,row)=>row.staff || <span className="drp-muted">待确认</span>},
                {title:'订单数',width:90,render:(_,row)=>
                  <>{row.count.toLocaleString('zh-CN')}
                    {row.batch_count != null && row.batch_count > row.count && <small>出库 {row.batch_count.toLocaleString('zh-CN')} 批</small>}</>},
                {title:'销售净额',width:138,render:(_,row)=>
                  row.net == null ? subtotal(row, "net") ?? <span className="drp-muted">待补销售额</span> : <strong>{orderMoney(row.net)}</strong>},
                {title:'退款金额',width:116,render:(_,row)=>
                  <>{row.refund == null ? '待核实' : orderMoney(row.refund)}
                    {!!row.refund_count && <small>{row.refund_count} 单退款</small>}</>},
                {title:<Tooltip content="销售净额减去商品成本，尚未扣除运费"><span>商品毛利</span></Tooltip>,
                  width:145,render:(_,row)=>groupMargin(row,false)},
                {title:'操作',width:146,render:(_,row)=>
                  <div className="jst-group-actions">
                    {canClaim && row.code.startsWith('buyer:') && <Button theme="borderless" size="small"
                      onClick={() => openClaim([], row)}>认领</Button>}
                    <Button theme="borderless" size="small" onClick={()=>showGroup(row)}>查看订单</Button>
                  </div>},
              ]} />
          </div>
          {groups.data && groups.data.total > pageSize && <div className="jst-orders-pagination">
            <AppPagination page={page} pageSize={pageSize} total={groups.data.total} showTotal
              onPageChange={setPage} onPageSizeChange={size=>{setPageSize(size); setPage(1)}} />
          </div>}
        </> : <>
        {group ? <div className="jst-group-heading">
          <Button theme="borderless" size="small" onClick={backToGroups}>← 返回{pending ? '待认领客户' : '客户汇总'}</Button>
          <strong>{group.name}</strong>
          {canClaim && group.code.startsWith('buyer:') && orders.data?.items[0] &&
            claimableBatches(orders.data.items[0]).length > 0 &&
            <Button size="small" theme="solid" onClick={()=>openClaim([orders.data!.items[0]])}>认领此买家</Button>}
        </div> : <Banner type="info" description="日发快递费只统计建单数量，不计入销售金额和利润。" />}
        {customerSummary.isError && <Banner type="warning" description="客户金额汇总加载失败，请重新查询" />}
        {current && <div className="customer-overview">
          <div>下单店铺<strong className="customer-shop-names">{current.shops?.join('、') || '待确认'}</strong></div>
          <div>销售净额<strong>{subtotal(current, "net") ?? orderMoney(current.net)}</strong></div>
          <div>商品毛利<strong>{groupMargin(current,false)}</strong></div>
          <div>实际运费<strong>{current.freight == null ? '待运费结算' : orderMoney(current.freight)}</strong></div>
          <div>实际毛利<strong>{groupMargin(current,true)}</strong></div>
        </div>}
        {orders.isError && <Banner type="warning" description={orders.error.message} />}
        {orders.data && <div className="jst-orders-meta">
          <span>共 <strong>{orders.data.total}</strong> 单</span>
          {selectedKeys.length > 0 && <div className="jst-orders-bulk">
            <span>已选 <strong>{selectedKeys.length}</strong> 单</span>
            <Button size="small" theme="light" type="primary" onClick={() => {
              const rows = (orders.data?.items ?? []).filter((row) => selectedKeys.includes(row.order_id))
              openClaim(rows)
            }}>批量认领</Button>
            <Button size="small" theme="borderless" onClick={() => setSelectedKeys([])}>清空</Button>
          </div>}
        </div>}
        {!orders.isError && <div className="jst-orders-scroll"><Table<JstOrder> className="jst-orders-table" size="small" rowKey="order_id" dataSource={orders.data?.items ?? []}
          rowSelection={canClaim && group && !group.code.startsWith('buyer:') ? {
            selectedRowKeys: selectedKeys,
            onChange: (keys) => setSelectedKeys(keys as (string | number)[]),
            getCheckboxProps: (row: JstOrder) => ({
              // 已经有客户的单不用勾：勾了也不会重复挂
              disabled: !canClaim || row.customer_name != null || claimableBatches(row).length === 0,
            }),
          } : undefined}
          loading={orders.isLoading} pagination={false} empty={mine || scope === 'self'
            ? '当前条件下没有归属给你的订单'
            : includeCancelled ? '当前条件下没有已出库订单' : '当前条件下没有已出库订单，可勾选「含已取消」查询'}
          columns={[
            { title: '订单号', dataIndex: 'order_id', width: 120,
              render: (value: string, row: JstOrder) =>
                <Link className="jst-orders-number-link" to={`/orders/jst/${row.order_id}`}>{value}</Link> },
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
                const hasBatch = claimableBatches(row).length > 0
                return (
                  <div className="jst-orders-customer-context">
                    {hasBuyer && <strong className="jst-orders-customer-hint" title={hints[0]}>{hints[0]}</strong>}
                    {(!hasBuyer || secondary.length > 0) && (
                      <span className="jst-orders-customer-hint" title={secondary.join('、')}>
                        {secondary[0] || '暂无客户线索'}{secondary.length > 1 ? `（另 ${secondary.length - 1} 条）` : ''}
                      </span>
                    )}
                    {group && !group.code.startsWith('buyer:') && (canClaim && hasBatch
                      ? <button type="button" className="jst-orders-claim-link" onClick={() => openClaim([row])}>认领客户</button>
                      : <span className="jst-orders-muted">{hasBatch ? '待认领' : '暂无可认领批次'}</span>)}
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
              text="优先取聚水潭原单应付，供销原单缺金额时按同一内部订单号读取导出应付。未取得金额的订单标为待核实" /></span>, width: 130, align: 'center',
              render: (_: unknown, row: JstOrder) => (
                ['Cancelled', 'SentCancelled', 'Delete', 'cancelled'].includes(row.status ?? '') ? '—' : orderAmount(row)
              ) },
            { title: <span className="jst-orders-column-title">出库进度 <HelpTip forLabel="出库进度"
              text="按出库单状态汇总批次，产品数量仅统计已确认出库" /></span>,
              width: 116, render: (_: unknown, row: JstOrder) => <OutboundProgress {...row} /> },
            ...(can('payment:view') ? [{
              title: '回款', width: 98, render: (_: unknown, row: JstOrder) =>
                row.origin === 'jst' && !CANCELLED_STATUS[row.status ?? '']
                  ? <Link to={`/receivables?order=${row.order_id}`}>查看回款</Link> : '—',
            }] : []),
          ]} /></div>}
        {orders.data && orders.data.total > pageSize && <div className="jst-orders-pagination">
          <AppPagination page={page} pageSize={pageSize} total={orders.data.total} showTotal
            onPageChange={(next) => { setSelectedKeys([]); setPage(next) }}
            onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
        </div>}
        </>}
        </>}
      </SectionCard>
      <Modal
        width="min(580px, calc(100vw - 24px))"
        title={(claimRows?.length ?? 0) > 1 ? `认领客户 · ${claimRows!.length} 张订单` : '认领客户'}
        visible={claimRows != null}
        okText="确认认领"
        confirmLoading={claim.isPending}
        okButtonProps={{ disabled: !claimReady || !preview.ready || claimNewOpen || claimCustomer == null }}
        onOk={() => {
          if (claimReady && preview.ready && !claimNewOpen && claimCustomer != null) claim.mutate()
        }}
        onCancel={() => {
          if (!claimNewOpen && !claim.isPending) closeClaim()
        }}
      >
        <div className="jst-orders-claim">
          {claimBuyer && prepareClaim.isError
            ? <Banner type="warning" closeIcon={null} description={<>{prepareClaim.error.message}
                <Button theme="borderless" onClick={() => void prepareClaim.refetch()}>重试</Button></>} />
            : (claimBuyer || claimRows?.length === 1) && (
              <div className="jst-orders-claim-context">
                <div className="jst-claim-identity">
                  <strong>{claimRows?.[0]?.buyer_accounts?.join('、') || claimBuyer?.name ||
                    claimRows?.[0]?.distributor_name || '订单信息'}</strong>
                  <span>订单 {claimRows?.[0]?.order_id ?? claimBuyer?.latest_order}</span>
                </div>
                <dl>
                  <div><dt>下单店铺</dt><dd>{claimRows?.[0]?.shop || claimBuyer?.shop || '未填写'}</dd></div>
                  <div><dt>业务员</dt><dd>{ownerNames.join('、') || (!claimReady ? '核对中…' :
                    canFillOwner ? '未填写' : '保留原归属')}</dd></div>
                  {claimRows?.[0]?.receiver_hints?.length ? <div className="jst-claim-recipient">
                    <dt>收件人</dt><dd>{claimRows[0].receiver_hints.map(h =>
                      [h.name, h.phone_tail && `尾号 ${h.phone_tail}`].filter(Boolean).join(' · ')).join('、')}</dd>
                  </div> : null}
                </dl>
              </div>
            )}
          {(claimRows?.length ?? 0) > 1 && (
            <p className="jst-orders-claim-hint">请确认选中的订单属于同一个客户</p>
          )}
          <div className="jst-orders-claim-field">
            <div className="jst-orders-claim-field-heading">
              <strong>关联客户 <span className="jst-claim-required">*</span></strong>
              {can('customer:create') && (
                <Button theme="borderless" type="primary" size="small"
                  onClick={() => setClaimNewOpen(true)}>＋ 新建客户</Button>
              )}
            </div>
            <CustomerSelect value={claimCustomer} created={createdCustomer} onChange={setClaimCustomer} />
          </div>
          {canFillOwner && <div className="jst-orders-claim-field">
            <strong>补充业务员</strong>
            <Select aria-label="业务员" showClear filter placeholder="保留原归属"
              value={claimOwner ?? undefined}
              onChange={(value) => {
                setClaimOwner(typeof value === 'number' ? value : null)
                setClaimOwnerEdited(true)
              }}
              optionList={ownerOptions} />
            {!claimOwnerEdited && claimOwner != null && (
              <span className="jst-orders-claim-hint">仅补充空缺的业务员，已有归属不变</span>
            )}
          </div>}
          {claimReady ? preview.compactNotice : !prepareClaim.isError &&
            <div className="jst-orders-claim-scope" role="status">正在核对订单和关联范围…</div>}
        </div>
      </Modal>
      {can('customer:create') && (
        <CustomerCreateModal
          visible={claimNewOpen}
          onCancel={() => setClaimNewOpen(false)}
          onCreated={(customer) => {
            setCreatedCustomer(customer)
            setClaimCustomer(customer.id)
            setClaimNewOpen(false)
            void queryClient.invalidateQueries({ queryKey: ['jst-order-customer-search'] })
          }}
        />
      )}
      <OrderLinksSheet visible={linksOpen} onClose={() => setLinksOpen(false)} />
    </div>
  )
}
