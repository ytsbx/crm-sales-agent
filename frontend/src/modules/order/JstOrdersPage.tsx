import { useEffect, useState } from 'react'
import {
  Banner, Button, Checkbox, DatePicker, Input, Modal, Pagination, Select, Table, Toast,
} from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import type { TagTone } from '../../shared/types'
import './jst-orders.css'

import { formatBeijingDate } from '../../shared/beijing-time'
import { STATUS_LABEL, numCell } from '../shipment/shipment-shared'
import { api } from '../../shared/api/client'
import { createCustomer, listCustomers } from '../../shared/api/customer'
import { claimShipment, exportShipments, listRelatedShipments } from '../../shared/api/shipment'
import OrderLinksSheet from './OrderLinksSheet'
import type { RelatedShipment } from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import HelpTip from '../../shared/components/HelpTip'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

interface JstOrder {
  origin: 'crm' | 'jst'
  order_id: string
  order_no: string
  online_order_no: string | null
  shop: string | null
  ordered_at: string | null
  status: string | null
  channel: string
  customer_name: string | null
  distributor_name?: string | null
  distributor_id?: string | null
  receiver_hints?: { name: string; phone_tail: string }[]
  salesperson_name: string | null
  /** 聚水潭「导入订单」操作账号：只作待认领提示，不代表业绩归属。 */
  import_operator?: string | null
  amount: string | null
  paid_amount?: string | null
  unsupported_currency: boolean
  crm_order_id: number | null
  crm_order_no: string | null
  items: { sku: string | null; name: string | null; quantity: string | null }[]
  shipments: {
    id: number
    outbound_no: string
    status: string
    customer_id: number | null
    attribution_status: string | null
  }[]
  confirmed_goods: { sku: string; name: string | null; quantity: string }[]
}

const STATUS: Record<string, string> = {
  pending: '待生产', in_production: '生产中', shipped: '已发货',
  delivered: '已签收', completed: '已完成', cancelled: '已取消',
  WaitPay: '待付款', WaitConfirm: '已付款待审核', WaitFConfirm: '待财务审核',
  WaitSend: '待发货', Delivering: '发货中', WaitOuterSent: '待外仓发货',
  Sent: '已发货', OuterSent: '外仓已发货', SentCancelled: '发货后取消',
  Cancelled: '已取消', Question: '异常', Merged: '已合并', Split: '已拆分',
  Delete: '已作废', Archive: '已归档', Finished: '已完成',
}
const STATUS_TONE: Record<string, TagTone> = {
  WaitPay: 'amber', WaitConfirm: 'amber', WaitFConfirm: 'amber', WaitSend: 'blue',
  Delivering: 'blue', WaitOuterSent: 'blue', Sent: 'green', OuterSent: 'green',
  Finished: 'green', Question: 'red',
}
const orderMoney = (value: string | null | undefined, unsupported: boolean) => {
  if (unsupported) return '币种待核'
  return value == null ? '未提供' : formatMoney(toTwoDecimals(value), 'CNY')
}
const newCustomerFields = () => ({ name: '', type: '企业' as '企业' | '个人', phone: '', remark: '' })

const orderAmount = (order: JstOrder) => orderMoney(order.amount, order.unsupported_currency)
const paidAmount = (order: JstOrder) => order.origin === 'jst'
  ? orderMoney(order.paid_amount, order.unsupported_currency)
  : '—'
const assignee = (name: string | null) => name || <span className="jst-orders-muted">待确认</span>

/** 认领弹窗的客户远程搜索选择器，交互与出货台账保持一致。 */
function CustomerSelect({ value, created, onChange }: {
  value: number | null
  created: { id: number; name: string } | null
  onChange: (v: number | null) => void
}) {
  const [keyword, setKeyword] = useState('')
  const query = useQuery({
    queryKey: ['jst-order-customer-search', keyword],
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
  return (order.receiver_hints ?? []).map(({ name, phone_tail }) =>
    [name && `收件人：${name}`, phone_tail && `尾号 ${phone_tail}`].filter(Boolean).join(' · '),
  )
}

function claimableBatches(order: JstOrder) {
  return order.shipments.filter(
    (batch) => batch.customer_id == null && !['Delete', 'Cancelled', 'SentCancelled'].includes(batch.status),
  )
}

function OutboundProgress({ shipments, confirmed_goods }: JstOrder) {
  if (!shipments.length) return <span className="jst-orders-muted">暂无记录</span>
  const confirmed = shipments.filter(batch => batch.status === 'Confirmed').length
  const pending = shipments.filter(batch => ['WaitConfirm', 'OuterConfirming'].includes(batch.status)).length
  const other = shipments.length - confirmed - pending
  const headline = [
    confirmed ? `已确认 ${confirmed} 批` : '',
    pending ? `待确认 ${pending} 批` : '',
    other ? `其他状态 ${other} 批` : '',
  ].filter(Boolean).join(' · ')
  const first = confirmed_goods[0]
  const item = first && `${first.name || first.sku} × ${first.quantity}`
  return <div className="jst-orders-progress">
    <span>{headline}</span>
    {first && <span className="jst-orders-progress-quantity"
      title={confirmed_goods.map(goods => `${goods.name || goods.sku} × ${goods.quantity}`).join('、')}>
      {item}{confirmed_goods.length > 1 ? ` 等 ${confirmed_goods.length} 种` : ''}
    </span>}
  </div>
}

export default function JstOrdersPage() {
  const currentUser = useAuthStore((state) => state.user)
  const scope = currentUser?.data_scope
  const today = formatBeijingDate(new Date())
  const yesterday = formatBeijingDate(new Date(Date.now() - 86_400_000))
  const [range, setRange] = useState<[string, string] | null>([yesterday, today])
  const [onlineNo, setOnlineNo] = useState('')
  const [filters, setFilters] = useState({ date_from: yesterday, date_to: today, online_no: '' })
  const [page, setPage] = useState(1)
  const [mine, setMine] = useState(false)
  const [includeCancelled, setIncludeCancelled] = useState(false)
  const [sort, setSort] = useState<'newest' | 'oldest'>('newest')
  const [detail, setDetail] = useState<JstOrder | null>(null)
  const [shipmentId, setShipmentId] = useState<number | null>(null)
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const canClaim = can('customer:update') || can('customer:assign')
  // 认领：可以单张点「待确认」，也可以勾选多张一次挂同一个客户
  const [claimRows, setClaimRows] = useState<JstOrder[] | null>(null)
  const [relatedRows, setRelatedRows] = useState<RelatedShipment[]>([])
  const [relatedChecked, setRelatedChecked] = useState<number[]>([])
  const [linksOpen, setLinksOpen] = useState(false)
  const [selectedKeys, setSelectedKeys] = useState<(string | number)[]>([])
  const [claimCustomer, setClaimCustomer] = useState<number | null>(null)
  const [claimOwner, setClaimOwner] = useState<number | null>(null)
  const [claimOwnerEdited, setClaimOwnerEdited] = useState(false)
  const [createdCustomer, setCreatedCustomer] = useState<{ id: number; name: string } | null>(null)
  const [claimNewOpen, setClaimNewOpen] = useState(false)
  const [claimNew, setClaimNew] = useState(newCustomerFields)

  function openClaim(rows: JstOrder[]) {
    setClaimRows(rows)
    setClaimCustomer(null)
    setClaimOwner(rows.some((row) => !row.salesperson_name) ? currentUser?.id ?? null : null)
    setClaimOwnerEdited(false)
    setCreatedCustomer(null)
    setClaimNewOpen(false)
    setClaimNew(newCustomerFields())
  }
  const orders = useQuery({
    queryKey: ['jst-orders', filters, page, mine, sort, includeCancelled],
    queryFn: () => api.get<{
      items: JstOrder[]
      has_next: boolean
      total: number
    }>('/orders/jst', {
      ...filters, online_no: filters.online_no || undefined, page, mine, sort, include_cancelled: includeCancelled,
    }),
    retry: false, refetchOnWindowFocus: false,
  })
  // 输入即查：停止输入 300ms 后自动查询，日期区间变更同样立即生效
  useEffect(() => {
    if (!range) return
    const [date_from, date_to] = range
    const online_no = onlineNo.trim()
    const timer = setTimeout(() => {
      setFilters((prev) =>
        prev.date_from === date_from && prev.date_to === date_to && prev.online_no === online_no
          ? prev
          : { date_from, date_to, online_no },
      )
      setPage(1)
    }, 300)
    return () => clearTimeout(timer)
  }, [onlineNo, range])

  const shipment = useQuery({
    queryKey: ['jst-order-outbound', detail?.order_id, shipmentId],
    queryFn: () => api.get<{ items: { ioi_id: number; sku_id: string | null; name: string | null; qty: string | number | null }[] }>(
      `/orders/jst/${detail?.order_id}/shipments/${shipmentId}`,
    ),
    enabled: detail !== null && shipmentId !== null,
  })

  const singleClaimShipmentId = claimRows?.length === 1
    ? claimableBatches(claimRows[0])[0]?.id ?? null
    : null
  useEffect(() => {
    if (singleClaimShipmentId == null) {
      setRelatedRows([])
      setRelatedChecked([])
      return
    }
    let alive = true
    void listRelatedShipments(singleClaimShipmentId)
      .then((res) => {
        if (!alive) return
        const items = res.items ?? []
        setRelatedRows(items)
        setRelatedChecked(items.map((item) => item.shipment_id))
      })
      .catch(() => { if (alive) { setRelatedRows([]); setRelatedChecked([]) } })
    return () => { alive = false }
  }, [singleClaimShipmentId])

  const users = useQuery({
    queryKey: ['jst-order-owner-options'],
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: claimRows != null && (can('user:manage') || can('customer:assign') || can('lead:assign')),
  })
  const ownerOptions = (users.data?.items ?? []).map((user) => ({ label: user.name || user.username, value: user.id }))
  if (currentUser && !ownerOptions.some((option) => option.value === currentUser.id)) {
    ownerOptions.unshift({ label: currentUser.name || currentUser.username, value: currentUser.id })
  }
  /* 每张订单认一批就够：认领会建买家对照，同买家其余批次和历史单由后端自动回填，
     所以勾 50 单只需要 50 次调用，不再按批次翻倍。 */
  const claim = useMutation({
    mutationFn: async () => {
      const rows = claimRows ?? []
      const payload = {
        customer_id: claimCustomer as number,
        sales_owner_id: claimOwner,
        preserve_sales_owner: !claimOwnerEdited,
      }
      let rowDone = 0
      let relatedDone = 0
      let backfilled = 0
      const claimedIds = new Set<number>()
      for (const row of rows) {
        const pending = claimableBatches(row)
        if (!pending.length) continue
        const res = await claimShipment(pending[0].id, payload)
        claimedIds.add(pending[0].id)
        rowDone += 1
        backfilled += res.backfilled
      }
      // 勾中的相关单沿用本次认领的客户和业务员设置。
      for (const sid of relatedChecked) {
        if (claimedIds.has(sid)) continue
        const res = await claimShipment(sid, payload)
        relatedDone += 1
        backfilled += res.backfilled
      }
      return { done: rowDone + relatedDone, backfilled, skipped: rows.length - rowDone }
    },
    onSuccess: ({ done, backfilled, skipped }) => {
      const tail = skipped > 0 ? `，${skipped} 单本来就有主或没有可挂批次` : ''
      Toast.success(backfilled > 0
        ? `已挂 ${done} 单，并回填同买家历史未归属单 ${backfilled} 张${tail}`
        : `已挂 ${done} 单，之后这些买家的新单自动挂到该客户${tail}`)
      setClaimRows(null)
      setSelectedKeys([])
      setRelatedRows([])
      setRelatedChecked([])
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
    },
    onError: (e: Error) => Toast.error(e.message || '认领失败'),
  })
  /* 认领时当场建档：建完自动选中，不离开弹窗也不用回客户中心 */
  const createClaimCustomer = useMutation({
    mutationFn: () => createCustomer({
      name: claimNew.name.trim(),
      customer_type: claimNew.type,
      phone: claimNew.phone.trim() || null,
      remark: claimNew.remark.trim() || null,
    }),
    onSuccess: (created) => {
      setCreatedCustomer(created)
      setClaimCustomer(created.id)
      setClaimNewOpen(false)
      setClaimNew(newCustomerFields())
      Toast.success(`已建档「${created.name}」，点「确认认领」即可挂上`)
      void queryClient.invalidateQueries({ queryKey: ['jst-order-customer-search'] })
    },
    onError: (e: Error) => Toast.error(e.message || '建档失败'),
  })

  return (
    <div className="page-container">
      <PageHeader title="订单中心" subtitle="CRM 销售订单与已同步的聚水潭业务订单"
        extra={<div style={{ display: 'flex', gap: 8 }}>
          <Button size="small" theme="light" onClick={() => setLinksOpen(true)}>对照维护</Button>
          <Button size="small" theme="light"
            onClick={() => exportShipments({ date_from: filters.date_from, date_to: filters.date_to })}>导出出货明细</Button>
        </div>} />
      <SectionCard className="jst-orders-card auto-height">
        <form className="jst-orders-filters"
          onSubmit={(event) => {
            event.preventDefault()
            if (!range || orders.isFetching) return
            const [date_from, date_to] = range
            const online_no = onlineNo.trim()
            const next = { date_from, date_to, online_no }
            if (page === 1 && date_from === filters.date_from && date_to === filters.date_to && online_no === filters.online_no) {
              void orders.refetch()
            }
            setFilters(next)
            setPage(1)
          }}>
          <div className="jst-orders-filter-field jst-orders-filter-date">
            <span id="jst-order-date-label">下单日期</span>
            <DatePicker type="dateRange" value={range ?? undefined} aria-labelledby="jst-order-date-label"
              onChange={(_, value) => {
                if (Array.isArray(value) && typeof value[0] === 'string' && typeof value[1] === 'string' && value[0] && value[1]) {
                  setRange([value[0], value[1]])
                }
                else setRange(null)
              }} />
          </div>
          <div className="jst-orders-filter-field">
            <label htmlFor="jst-order-search">搜索</label>
            <Input id="jst-order-search" value={onlineNo} onChange={setOnlineNo}
              maxLength={100} placeholder="订单号 / 收件人 / 分销商 / 店铺 / 业务员" showClear />
          </div>
          <Button htmlType="submit" type="primary" theme="light" loading={orders.isFetching} disabled={!range}>查询</Button>
          <Checkbox checked={scope === 'self' || mine} disabled={scope === 'self'}
            onChange={(event) => { setMine(!!event.target.checked); setPage(1) }}>只看我的</Checkbox>
          <Checkbox checked={includeCancelled}
            onChange={(event) => { setIncludeCancelled(!!event.target.checked); setPage(1) }}>含已取消</Checkbox>
          <Select aria-label="下单时间排序" value={sort} style={{ width: 142 }}
            optionList={[{ label: '下单时间从新到旧', value: 'newest' }, { label: '下单时间从旧到新', value: 'oldest' }]}
            onChange={(value) => { setSort(value === 'oldest' ? 'oldest' : 'newest'); setPage(1) }} />
        </form>
        {orders.isError && <Banner type="warning" description={orders.error.message} />}
        {orders.data && <div className="jst-orders-meta">
          <span>共 <strong>{orders.data.total}</strong> 单</span>
          {selectedKeys.length > 0 && <div className="jst-orders-bulk">
            <span>已选 <strong>{selectedKeys.length}</strong> 单</span>
            <Button size="small" theme="light" type="primary" onClick={() => {
              const rows = (orders.data?.items ?? []).filter((row) => selectedKeys.includes(row.order_id))
              openClaim(rows)
            }}>批量挂客户</Button>
            <Button size="small" theme="borderless" onClick={() => setSelectedKeys([])}>清空</Button>
          </div>}
        </div>}
        {!orders.isError && <div className="jst-orders-scroll"><Table<JstOrder> className="jst-orders-table" size="small" rowKey="order_id" dataSource={orders.data?.items ?? []}
          rowSelection={{
            selectedRowKeys: selectedKeys,
            onChange: (keys) => setSelectedKeys(keys as (string | number)[]),
            getCheckboxProps: (row: JstOrder) => ({
              // 已经有客户的单不用勾：勾了也不会重复挂
              disabled: !canClaim || row.customer_name != null || claimableBatches(row).length === 0,
            }),
          }}
          loading={orders.isFetching} pagination={false} empty={mine || scope === 'self'
            ? '当前条件下没有归属给你的订单'
            : includeCancelled ? '当前条件下没有查到订单' : '当前条件下没有查到订单，可勾选「含已取消」查询'}
          columns={[
            { title: '订单号', dataIndex: 'order_id', width: 108,
              render: (value: string, row: JstOrder) => <Button theme="borderless" size="small" className="jst-orders-number-link" onClick={() => {
                setShipmentId(null)
                setDetail(row)
              }}>{value}</Button> },
            { title: <span className="jst-orders-shop">店铺</span>, dataIndex: 'shop', width: 140,
              render: (name: string | null) => <span className="jst-orders-shop" title={name ?? undefined}>{name || '—'}</span> },
            { title: '下单时间', dataIndex: 'ordered_at', width: 182,
              render: (value: string | null) => <time className="jst-orders-time">{value || '—'}</time> },
            { title: '订单状态', dataIndex: 'status', width: 118,
              render: (value: string | null) => value ? <StatusDot label={STATUS[value] ?? '其他状态'} tone={STATUS_TONE[value]} /> : '—' },
            { title: '业务类型', dataIndex: 'channel', width: 88 },
            { title: '客户', dataIndex: 'customer_name', width: 174,
              render: (_: string | null, row: JstOrder) => {
                if (row.customer_name) return <span title={row.customer_name}>{row.customer_name}</span>
                if (row.origin !== 'jst') return <span className="jst-orders-muted">—</span>
                const hints = orderCustomerHints(row)
                const hasBatch = claimableBatches(row).length > 0
                return (
                  <div className="jst-orders-customer-context">
                    <span className="jst-orders-customer-hint" title={hints.length ? hints.join('、') : undefined}>
                      {hints[0] || '暂无客户线索'}{hints.length > 1 ? `（另 ${hints.length - 1} 条）` : ''}
                    </span>
                    {canClaim && hasBatch
                      ? <button type="button" className="jst-orders-claim-link" onClick={() => openClaim([row])}>认领客户</button>
                      : <span className="jst-orders-muted">{hasBatch ? '待认领' : '暂无可认领批次'}</span>}
                  </div>
                )
              } },
            { title: '业务员', dataIndex: 'salesperson_name', width: 112,
              render: (name: string | null, row: JstOrder) => name
                ? assignee(name)
                : row.import_operator
                  ? <span className="jst-orders-muted" title={`聚水潭导入账号：${row.import_operator}；只是提示，不代表业绩归属`}>导入：{row.import_operator}</span>
                  : assignee(null) },
            { title: <span className="jst-orders-column-title">整单应付 <HelpTip forLabel="整单应付"
              text="聚水潭原订单的应付金额。每笔订单显示一次，空值表示接口未提供。" /></span>, width: 102, align: 'right',
              render: (_: unknown, row: JstOrder) => numCell(
                ['Cancelled', 'SentCancelled', 'Delete', 'cancelled'].includes(row.status ?? '') ? '—' : orderAmount(row),
              ) },
            { title: <span className="jst-orders-column-title">出库进度 <HelpTip forLabel="出库进度"
              text="按本地已同步的批次状态显示。商品数量只汇总已确认出库的 SKU，其他状态可在订单详情查看。" /></span>,
              width: 114, render: (_: unknown, row: JstOrder) => <OutboundProgress {...row} /> },
          ]} /></div>}
        {/* 2026-12-11 主人：分页常驻，不管多少条都要显示（含总数），不再以 20 条为门槛 */}
        {orders.data && <div className="jst-orders-pagination">
          <Pagination
            currentPage={page}
            pageSize={20}
            total={orders.data.total}
            showTotal
            onPageChange={(next: number) => setPage(next)}
          />
        </div>}
      </SectionCard>
      <Modal title={`聚水潭订单 ${detail?.order_id ?? ''}`} visible={detail !== null} width={720}
        footer={null} onCancel={() => setDetail(null)}>
        {detail && <>
          <div className="jst-orders-detail-summary">
            <div><span>客户</span><strong>{assignee(detail.customer_name)}</strong></div>
            <div><span>业务员</span><strong>{assignee(detail.salesperson_name)}</strong></div>
            <div><span>整单应付</span><strong>{orderAmount(detail)}</strong></div>
            {detail.origin === 'jst' && <div><span>订单实付 <HelpTip forLabel="订单实付" text="聚水潭订单记录的实付金额。财务到账以回款或结算记录为准。" /></span><strong>{paidAmount(detail)}</strong></div>}
            {detail.crm_order_id && <Link to={`/orders/${detail.crm_order_id}`}>{detail.crm_order_no}</Link>}
          </div>
          {!detail.customer_name && orderCustomerHints(detail).length > 0 && (
            <p className="jst-orders-claim-hint">{orderCustomerHints(detail).join(' / ')}</p>
          )}
          <Table rowKey="key" dataSource={detail.items.map((item, key) => ({ ...item, key: String(key) }))} pagination={false}
            empty="聚水潭未返回商品明细" columns={[
              { title: '商品', dataIndex: 'name' }, { title: 'SKU', dataIndex: 'sku' },
              { title: '下单数量', dataIndex: 'quantity', align: 'right' },
            ]} />
          <h4>已同步的出库批次</h4>
          {detail.shipments.length ? detail.shipments.map((batch) => (
            <Button key={batch.id} theme={shipmentId === batch.id ? 'solid' : 'light'}
              onClick={() => setShipmentId(batch.id)}>{batch.outbound_no} · {STATUS_LABEL[batch.status] ?? '其他状态'}</Button>
          )) : <p>暂无已同步的出库批次</p>}
          {shipmentId !== null && (shipment.isError ? <Banner type="warning" description="出库明细加载失败" /> : (
            <Table rowKey="ioi_id" dataSource={shipment.data?.items ?? []} loading={shipment.isLoading}
              pagination={false} empty="这张出库单没有商品明细" columns={[
                { title: '商品', dataIndex: 'name' }, { title: 'SKU', dataIndex: 'sku_id' },
                { title: '出库数量', dataIndex: 'qty', align: 'right' },
              ]} />
          ))}
        </>}
      </Modal>
      <Modal
        title={claimNewOpen ? '新建客户' : claimRows && claimRows.length > 1
          ? `认领 ${claimRows.length} 张订单的客户`
          : `认领订单 ${claimRows?.[0]?.order_id ?? ''} 的客户`}
        visible={claimRows != null}
        okText={claimNewOpen ? '建档并选中' : '确认认领'}
        cancelText={claimNewOpen ? '返回选择客户' : '取消'}
        confirmLoading={claimNewOpen ? createClaimCustomer.isPending : claim.isPending}
        okButtonProps={{ disabled: claimNewOpen ? !claimNew.name.trim() : claimCustomer == null }}
        onOk={() => {
          if (claimNewOpen && claimNew.name.trim()) createClaimCustomer.mutate()
          if (!claimNewOpen && claimCustomer != null) claim.mutate()
        }}
        onCancel={() => {
          if (createClaimCustomer.isPending || claim.isPending) return
          if (claimNewOpen) setClaimNewOpen(false)
          else setClaimRows(null)
        }}
      >
        <div className="jst-orders-claim">
          {claimRows?.length === 1 && (
            <div className="jst-orders-claim-context">
              {claimRows[0].shop && <strong>{claimRows[0].shop}</strong>}
              {orderCustomerHints(claimRows[0]).map((hint) => <span key={hint}>{hint}</span>)}
              {!orderCustomerHints(claimRows[0]).length && <span>暂无客户线索，请核对原订单。</span>}
            </div>
          )}
          {!claimNewOpen && (claimRows?.length ?? 0) > 1 && (
            <p className="jst-orders-claim-hint">请确认选中的订单属于同一个客户。</p>
          )}
          {claimNewOpen ? (
            <div className="jst-orders-claim-new">
              <label className="jst-orders-claim-field">
                <span>客户名称 <span className="jst-orders-claim-required">*</span></span>
                <Input autoFocus value={claimNew.name} placeholder="输入客户名称"
                  onChange={(name) => setClaimNew({ ...claimNew, name })} />
              </label>
              <div className="jst-orders-claim-grid">
                <div className="jst-orders-claim-field">
                  <span>客户类型</span>
                  <Select aria-label="客户类型" value={claimNew.type}
                    onChange={(value) => setClaimNew({ ...claimNew, type: value === '个人' ? '个人' : '企业' })}
                    optionList={[{ label: '企业', value: '企业' }, { label: '个人', value: '个人' }]} />
                </div>
                <label className="jst-orders-claim-field">
                  <span>联系电话</span>
                  <Input value={claimNew.phone} placeholder="输入联系电话"
                    onChange={(phone) => setClaimNew({ ...claimNew, phone })} />
                </label>
              </div>
              <label className="jst-orders-claim-field">
                <span>备注</span>
                <Input value={claimNew.remark} placeholder="如店铺或买家名称"
                  onChange={(remark) => setClaimNew({ ...claimNew, remark })} />
              </label>
            </div>
          ) : (
            <>
              <div className="jst-orders-claim-field">
                <div className="jst-orders-claim-field-heading">
                  <span>客户</span>
                  {can('customer:create') && (
                    <Button theme="borderless" type="primary" size="small"
                      onClick={() => setClaimNewOpen(true)}>新建客户</Button>
                  )}
                </div>
                <CustomerSelect value={claimCustomer} created={createdCustomer} onChange={setClaimCustomer} />
              </div>
              <div className="jst-orders-claim-field">
                <span>业务员</span>
                <Select aria-label="业务员" showClear filter placeholder="保留原归属"
                  value={claimOwner ?? undefined}
                  onChange={(value) => {
                    setClaimOwner(typeof value === 'number' ? value : null)
                    setClaimOwnerEdited(true)
                  }}
                  optionList={ownerOptions} />
                {!claimOwnerEdited && claimOwner != null && (
                  <span className="jst-orders-claim-hint">默认本人，已填写的业务员照常保留。</span>
                )}
              </div>
            </>
          )}
          {!claimNewOpen && relatedRows.length > 0 && (
            <div>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
                <span style={{ fontSize: 13 }}>
                  同一收件人的相关单（已勾 {relatedChecked.length}/{relatedRows.length} 张，勾中的算这个业务员）
                </span>
                <Button theme="borderless" size="small" onClick={() => setRelatedChecked(
                  relatedChecked.length === relatedRows.length ? [] : relatedRows.map((item) => item.shipment_id),
                )}>{relatedChecked.length === relatedRows.length ? '取消全选' : '一键全选'}</Button>
              </div>
              <div style={{ maxHeight: 180, overflowY: 'auto', display: 'grid', gap: 4 }}>
                {relatedRows.map((item) => (
                  <Checkbox key={item.shipment_id}
                    checked={relatedChecked.includes(item.shipment_id)}
                    onChange={() => setRelatedChecked((prev) => prev.includes(item.shipment_id)
                      ? prev.filter((id) => id !== item.shipment_id)
                      : [...prev, item.shipment_id])}>
                    <span style={{ fontSize: 12 }}>{item.io_id} · {(item.io_date ?? '').slice(0, 10)} · {item.shop_name ?? '—'}</span>
                  </Checkbox>
                ))}
              </div>
            </div>
          )}
        </div>
      </Modal>
      <OrderLinksSheet visible={linksOpen} onClose={() => setLinksOpen(false)} />
    </div>
  )
}
