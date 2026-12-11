import { useState } from 'react'
import { Button, DatePicker, Input, Modal, Pagination, Select, SideSheet, Table, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import { api } from '../../shared/api/client'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { STATUS_LABEL } from './shipment-shared'
import { formatBeijingDate } from '../../shared/beijing-time'
import './shipment-claim-queue.css'
import { createCustomer, listCustomers } from '../../shared/api/customer'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'

type Kind = 'customer' | 'owner'
type Channel = 'offline' | 'supply' | 'all'

export interface ClaimQueueFilter {
  kind: Kind
  channel?: Channel
  day?: string
}

export interface BoardBreakdown {
  view: 'amount' | 'count' | 'customers' | 'products'
  entry: string
  label: string
  channel?: Exclude<Channel, 'all'>
  day: string
}

interface PendingShipment {
  id: number
  io_id: number
  o_id?: number | null
  shop_name?: string | null
  io_date?: string | null
  receiver_name?: string | null
  distributor_name?: string | null
  drp_co_id_from?: string | null
  sales_owner_id?: number | null
  sales_name?: string | null
  sales_staff_name?: string | null
  has_customer: boolean
  items_brief?: string | null
  status?: string
  counted_amount?: string | null
  sku_quantity?: string | null
  later_batch?: boolean
}

export default function ShipmentClaimQueue({ initial, breakdown, onClose }: {
  initial: ClaimQueueFilter
  breakdown?: BoardBreakdown
  onClose: () => void
}) {
  const { can } = usePermissions()
  const user = useAuthStore((state) => state.user)
  const canClaim = can('customer:update') || can('customer:assign')
  const [kind, setKind] = useState(initial.kind)
  const [day, setDay] = useState(initial.day)
  const [channel, setChannel] = useState<Channel>(initial.channel ?? 'all')
  const [page, setPage] = useState(1)
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [target, setTarget] = useState<PendingShipment | null>(null)
  const [customer, setCustomer] = useState<number | null>(null)
  const [keyword, setKeyword] = useState('')
  const [creating, setCreating] = useState(false)
  const [newName, setNewName] = useState('')
  const [newType, setNewType] = useState<'企业' | '个人'>('企业')
  const [created, setCreated] = useState<{ id: number; name: string } | null>(null)
  const queryClient = useQueryClient()
  const queue = useQuery({
    queryKey: ['shipment-claim-queue', breakdown, kind, day, channel, page, filter],
    queryFn: () => api.get<{ items: PendingShipment[]; total: number; scoped?: boolean }>(
      breakdown ? '/shipments/board-details' : '/shipments/claim-queue',
      {
        kind: breakdown ? undefined : kind, view: breakdown?.view, entry: breakdown?.entry, day, page,
        keyword: filter || undefined, supply_only: channel === 'all' ? undefined : channel === 'supply',
      },
    ),
  })
  const needsCustomer = Boolean(target && !target.has_customer)
  const customers = useQuery({
    queryKey: ['shipment-claim-customer-search', keyword],
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
    enabled: needsCustomer && can('customer:view'),
  })
  const create = useMutation({
    mutationFn: () => createCustomer({ name: newName.trim(), customer_type: newType }),
    onSuccess: (item) => {
      setCreated(item)
      setCustomer(item.id)
      setCreating(false)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-customer-search'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const options = (customers.data?.items ?? []).map((item) => ({ label: item.name, value: item.id }))
  if (created && !options.some((option) => option.value === created.id)) {
    options.unshift({ label: created.name, value: created.id })
  }
  const claim = useMutation({
    mutationFn: (row: PendingShipment) => api.post<{ backfilled: number }>(
      `/shipments/claim-queue/${row.id}`, { kind, customer_id: customer },
    ),
    onSuccess: ({ backfilled }) => {
      Toast.success(backfilled ? `已认领，并关联同一买家的 ${backfilled} 张历史出库单` : '已认领')
      setTarget(null)
      if (queue.data?.items.length === 1 && page > 1) setPage(page - 1)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['workbench-shipment-board'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
    },
    onError: (error: Error) => {
      Toast.error(error.message)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
    },
  })
  const total = queue.data?.total ?? 0
  const showClaimActions = !breakdown || (breakdown.view !== 'products' && breakdown.entry === 'unassigned')
  const showAmount = breakdown?.view === 'amount' || breakdown?.view === 'customers' 
  const clue = (row: PendingShipment) => row.distributor_name
    || (row.drp_co_id_from ? `分销商 ${row.drp_co_id_from}` : row.receiver_name) || (showClaimActions ? '暂无线索' : '')

  return (
    <>
      <SideSheet title={breakdown ? `${breakdown.label} · 订单明细` : '待认领出库单'}
        className="claim-queue" visible onCancel={onClose} width="min(1200px, 96vw)">
        {breakdown ? (
          <div className="claim-queue__meta">
            <span className="claim-queue__chip">{breakdown.day}</span>
            {breakdown.channel && (
              <span className="claim-queue__chip">{breakdown.channel === 'supply' ? '供销渠道' : '线下批发'}</span>
            )}
            <span className="claim-queue__chip claim-queue__chip--count">共 {total} 张</span>
            {queue.data?.scoped && <span className="claim-queue__hint">仅显示你可查看的订单</span>}
            {breakdown.view === 'customers' && breakdown.entry !== 'unassigned' && (
              <Link className="claim-queue__link" to={`/customers/${breakdown.entry}`} onClick={onClose}>查看客户档案</Link>
            )}
          </div>
        ) : <form style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 16 }}
          onSubmit={(event) => { event.preventDefault(); setFilter(search.trim()); setPage(1) }}>
          <Select aria-label="待认领类型" value={kind}
            optionList={[{ value: 'customer', label: '待关联客户' }, { value: 'owner', label: '待认领业务员' }]}
            onChange={(value) => { setKind(value === 'owner' ? 'owner' : 'customer'); setPage(1) }} />
          <Select aria-label="渠道" value={channel}
            optionList={[{ value: 'all', label: '全部渠道' }, { value: 'offline', label: '线下批发' },
              { value: 'supply', label: '供销渠道' }]}
            onChange={(value) => {
              setChannel(value === 'offline' || value === 'supply' ? value : 'all')
              setPage(1)
            }} />
          <DatePicker type="date" aria-label="出库日期" value={day ?? ''} placeholder="全部出库日期"
            onChange={(_, value) => { setDay(typeof value === 'string' && value ? value : undefined); setPage(1) }} />
          <Input aria-label="搜索待认领出库单" placeholder="单号 / 店铺 / 商品 / 收件人"
            value={search} style={{ width: 220 }} maxLength={100} showClear
            onChange={(value) => {
              setSearch(value)
              if (!value.trim()) { setFilter(''); setPage(1) }
            }} />
          <Button htmlType="submit" theme="light">查询</Button>
        </form>}
        {queue.isError ? (
          <Button onClick={() => void queue.refetch()}>清单读取失败，点击重试</Button>
        ) : (
          <>
            <Table<PendingShipment> size="small" rowKey="id" pagination={false} loading={queue.isPending}
              className="claim-queue__table"
              scroll={{ y: breakdown ? 'calc(100vh - 250px)' : 'calc(100vh - 300px)' }}
              empty={breakdown ? "没有可查看的出库明细" : "当前筛选下没有待认领出库单"} dataSource={queue.data?.items ?? []}
              columns={[
                { title: '出库单 / 订单', dataIndex: 'io_id', width: 136, render: (id: number, row: PendingShipment) => (
                  <div className="claim-queue__stack">
                    <span className="claim-queue__primary">{id}</span>
                    <span className="claim-queue__sub">
                      {row.o_id ? `订单 ${row.o_id}` : '—'}
                      {row.io_date ? ` · ${formatBeijingDate(row.io_date).slice(5)}` : ''}
                    </span>
                  </div>
                ) },
                { title: '店铺 / 客户线索', dataIndex: 'shop_name', width: 196, render: (name: string | null, row: PendingShipment) => (
                  <div className="claim-queue__stack">
                    <span className="claim-queue__ellipsis" title={name || ''}>{name || '—'}</span>
                    {clue(row) && <span className="claim-queue__sub claim-queue__ellipsis" title={clue(row)}>{clue(row)}</span>}
                  </div>
                ) },
                { title: '出货商品', dataIndex: 'items_brief', ellipsis: true, render: (value: string | null) => value || '—' },
                { title: '业务员归属', width: 158, render: (_: unknown, row: PendingShipment) => (
                  <div className="claim-queue__stack">
                    {row.sales_owner_id != null
                      ? <span className="claim-queue__ellipsis" title={row.sales_name ?? `#${row.sales_owner_id}`}>
                          {row.sales_name ?? `#${row.sales_owner_id}`}
                        </span>
                      : <span><span className="claim-queue__unassigned">未归属</span></span>}
                    {row.sales_owner_id == null && row.sales_staff_name && (
                      <span className="claim-queue__sub claim-queue__ellipsis" title={`聚水潭填报：${row.sales_staff_name}`}>
                        聚水潭填报：{row.sales_staff_name}
                      </span>
                    )}
                  </div>
                ) },
                ...(breakdown ? [{ title: '出库状态', width: 92, render: (_: unknown, row: PendingShipment) => (
                  STATUS_LABEL[row.status ?? ''] ?? '—'
                ) }] : []),
                ...(breakdown?.view === 'products' ? [{ title: '该 SKU 出库量', width: 112,
                  render: (_: unknown, row: PendingShipment) => row.sku_quantity == null ? '—'
                    : Number(row.sku_quantity).toLocaleString('zh-CN', { maximumFractionDigits: 4 }),
                }] : []),
                ...(showAmount ? [{ title: '计入榜单', width: 116, render: (_: unknown, row: PendingShipment) => (
                  row.counted_amount != null ? formatMoney(toTwoDecimals(row.counted_amount), 'CNY')
                    : row.later_batch ? '本批未重复计入' : '未计入'
                ) }] : []),
                ...(showClaimActions ? [{ title: '操作', width: 108, render: (_: unknown, row: PendingShipment) => {
                  if (row.status === 'SentCancelled') return '已取消' 
                  if (!canClaim) return '查看'
                  if (kind === 'owner' && row.sales_staff_name && row.sales_staff_name !== user?.name) return '待核对业务员'
                  if (!row.has_customer && !can('customer:view')) return '待关联客户'
                  return <Button size="small" theme="borderless" type="primary" onClick={() => {
                    setTarget(row)
                    setCustomer(null)
                    setKeyword('')
                    setCreated(null)
                    setCreating(false)
                    setNewName('')
                    setNewType('企业')
                  }}>{kind === 'customer' ? '关联客户' : '认领到我'}</Button>
                } }] : []),
              ]} />
            {total > 0 && <div className="claim-queue__footer">
              <span>共 {total} 张出库单{total > 20 ? ` · 第 ${page} / ${Math.ceil(total / 20)} 页` : ''}</span>
              {total > 20 && <Pagination size="small" currentPage={page} pageSize={20} total={total}
                showQuickJumper onPageChange={(next) => setPage(next)} />}
            </div>}
          </>
        )}
      </SideSheet>
      <Modal title={kind === 'customer' ? '关联客户' : '认领到我'} visible={target !== null}
        okText={creating ? '建档并选中' : '确认'} cancelText={creating ? '返回选择客户' : '取消'}
        confirmLoading={claim.isPending || create.isPending}
        okButtonProps={{ disabled: creating ? !newName.trim() : needsCustomer && customer == null }}
        onCancel={() => {
          if (claim.isPending || create.isPending) return
          if (creating) setCreating(false)
          else setTarget(null)
        }}
        onOk={() => {
          if (creating && newName.trim()) create.mutate()
          else if (target) claim.mutate(target)
        }}>
        {target && <p>出库单 {target.io_id} · {target.shop_name || clue(target)}</p>}
        {needsCustomer && (creating ? (
          <div style={{ display: 'grid', gap: 8 }}>
            <Input aria-label="新客户名称" placeholder="输入客户名称" value={newName} onChange={setNewName} autoFocus />
            <Select aria-label="客户类型" value={newType}
              optionList={[{ label: '企业', value: '企业' }, { label: '个人', value: '个人' }]}
              onChange={(value) => setNewType(value === '个人' ? '个人' : '企业')} />
          </div>
        ) : (
          <>
            <Select aria-label="客户" filter remote showClear placeholder="搜索已有客户档案" style={{ width: '100%' }}
              onSearch={setKeyword} loading={customers.isLoading} value={customer ?? undefined}
              onChange={(value) => setCustomer(typeof value === 'number' ? value : null)} optionList={options} />
            {can('customer:create') && <Button size="small" theme="borderless" onClick={() => setCreating(true)}>新建客户</Button>}
          </>
        ))}
      </Modal>
    </>
  )
}
