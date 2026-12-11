import { useEffect, useState } from 'react'
import { Button, Checkbox, DatePicker, Input, Modal, Select, SideSheet, Table, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import { api } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { STATUS_LABEL } from './shipment-shared'
import { formatBeijingDate } from '../../shared/beijing-time'
import './shipment-claim-queue.css'
import { createCustomer, listCustomers } from '../../shared/api/customer'
import { claimShipment, listRelatedShipments } from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'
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
  customer_id?: number | null
  customer_name?: string | null
  items_brief?: string | null
  status?: string
  counted_amount?: string | null
  amount_status?: string
  amount_basis?: 'paid' | 'goods'
  outbound_payable?: string | null
  outbound_freight?: string | null
  outbound_discount?: string | null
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
  // 每页条数记住用户上次的选择（localStorage），刷新后沿用
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [target, setTarget] = useState<PendingShipment | null>(null)
  const [customer, setCustomer] = useState<number | null>(null)
  const [keyword, setKeyword] = useState('')
  const [creating, setCreating] = useState(false)
  const [newName, setNewName] = useState('')
  const [newType, setNewType] = useState<'企业' | '个人'>('企业')
  const [newPhone, setNewPhone] = useState('')
  const [newRemark, setNewRemark] = useState('')
  const [created, setCreated] = useState<{ id: number; name: string } | null>(null)
  // 认领客户的同时定业务员：默认本人，已归属的照常保留，改动下拉才覆盖（与订单中心认领口径一致）。
  const [claimOwner, setClaimOwner] = useState<number | null>(null)
  const [claimOwnerEdited, setClaimOwnerEdited] = useState(false)
  const [relatedChecked, setRelatedChecked] = useState<number[]>([])
  // 已挂客户的单：改挂/取消归属
  const [rebinding, setRebinding] = useState(false)
  const [rebindCustomer, setRebindCustomer] = useState<number | null>(null)
  const queryClient = useQueryClient()
  /** 打开认领弹窗：清空上一次选择，按行的归属状态给业务员默认值。 */
  function openClaim(row: PendingShipment) {
    setTarget(row)
    setCustomer(null)
    setKeyword('')
    setCreated(null)
    setCreating(false)
    setNewName('')
    setNewType('企业')
    setNewPhone('')
    setNewRemark('')
    // 聚水潭填报了业务员的单不再认领业务员，只有两边都空才默认本人。
    setClaimOwner(row.sales_owner_id == null && !row.sales_staff_name?.trim() ? (user?.id ?? null) : null)
    setClaimOwnerEdited(false)
    setRelatedChecked([])
    setRebinding(false)
    setRebindCustomer(null)
  }
  const queue = useQuery({
    queryKey: ['shipment-claim-queue', breakdown, kind, day, channel, page, pageSize, filter],
    queryFn: () => api.get<{ items: PendingShipment[]; total: number; scoped?: boolean }>(
      breakdown ? '/shipments/board-details' : '/shipments/claim-queue',
      {
        kind: breakdown ? undefined : kind, view: breakdown?.view, entry: breakdown?.entry, day, page,
        page_size: pageSize,
        keyword: filter || undefined, supply_only: channel === 'all' ? undefined : channel === 'supply',
      },
    ),
  })
  const needsCustomer = Boolean(target && !target.has_customer)
  const customers = useQuery({
    queryKey: ['shipment-claim-customer-search', keyword],
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
    enabled: (needsCustomer || rebinding) && can('customer:view'),
  })
  // 同一买家（没有买家号时回退同收件人）的其它未归属出库单：两个入口都查，勾中的一起算这个业务员。
  // 带当前清单的日期和渠道：同买家历史旧单可能有上千张，不能一次全带出来。
  const related = useQuery({
    queryKey: ['shipment-related', target?.id, day, channel],
    queryFn: () => listRelatedShipments(target!.id, {
      day,
      supply_only: channel === 'all' ? undefined : channel === 'supply',
    }),
    enabled: target != null,
  })
  const relatedRows = related.data?.items ?? []
  // 候选第一次拿到时默认全选（主人要"点一次清一批"）；同一张单只初始化一次，取消勾选后不会被重置。
  const [relatedInitFor, setRelatedInitFor] = useState<number | null>(null)
  useEffect(() => {
    if (!target || !related.data || relatedInitFor === target.id) return
    setRelatedChecked(related.data.items.map((item) => item.shipment_id))
    setRelatedInitFor(target.id)
  }, [target, related.data, relatedInitFor])
  const mobileTail = relatedRows[0]?.receiver_mobile?.slice(-4) ?? ''
  const users = useQuery({
    queryKey: ['claim-owner-options'],
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: target != null,
  })
  const ownerOptions = (users.data?.items ?? []).map((item) => ({
    label: item.name || item.username, value: item.id,
  }))
  if (user && !ownerOptions.some((option) => option.value === user.id)) {
    ownerOptions.unshift({ label: user.name || user.username, value: user.id })
  }
  const create = useMutation({
    mutationFn: () => createCustomer({
      name: newName.trim(), customer_type: newType,
      phone: newPhone.trim() || null, remark: newRemark.trim() || null,
    }),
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
    mutationFn: async (row: PendingShipment) => {
      if (kind === 'owner') {
        // 管理员可以帮别人指定（claimOwner 改选别人）；不改就是认领给自己
        const payload = { kind, customer_id: customer, sales_owner_id: claimOwner }
        const res = await api.post<{ backfilled: number }>(`/shipments/claim-queue/${row.id}`, payload)
        // 勾中的同买家未归属单逐张认领：第一张挂好客户后，后端已按买家回填其余单的客户，
        // 后续每张都走「客户已挂、只写业务员」的快速路径。
        let done = 1
        let skipped = 0
        for (const sid of relatedChecked) {
          if (sid === row.id) continue
          try {
            await api.post(`/shipments/claim-queue/${sid}`, { kind, customer_id: null, sales_owner_id: claimOwner })
            done += 1
          } catch {
            skipped += 1 // 别人刚认领或状态变了：跳过，不打断整批
          }
        }
        return { done, backfilled: res.backfilled, skipped }
      }
      if (customer == null) throw new Error('请先选择客户')
      // 聚水潭已填报业务员的单：只挂客户，业务员一律不动（不让再认领）。
      const staffFilled = Boolean(row.sales_staff_name?.trim())
      // 认领客户的正式接口（订单中心同款）：挂客户 + 定业务员 + 建对照 + 回填同买家历史未归属单。
      const payload = {
        customer_id: customer,
        sales_owner_id: staffFilled ? null : claimOwner,
        preserve_sales_owner: staffFilled ? true : !claimOwnerEdited,
      }
      const first = await claimShipment(row.id, payload)
      let done = 1
      let backfilled = first.backfilled
      // 勾中的同收件人相关单沿用本次客户和业务员设置。
      for (const sid of relatedChecked) {
        if (sid === row.id) continue
        const next = await claimShipment(sid, payload)
        done += 1
        backfilled += next.backfilled
      }
      return { done, backfilled, skipped: 0 }
    },
    onSuccess: ({ done, backfilled, skipped }) => {
      const skippedText = skipped ? `，${skipped} 张已被别人认领` : ''
      Toast.success(backfilled
        ? `已认领 ${done} 张，关联同买家历史单 ${backfilled} 张${skippedText}`
        : `已认领 ${done} 张${skippedText}`)
      setTarget(null)
      if (queue.data?.items.length === 1 && page > 1) setPage(page - 1)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-related'] })
      void queryClient.invalidateQueries({ queryKey: ['workbench-shipment-board'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
    },
    onError: (error: Error) => {
      Toast.error(error.message)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
    },
  })
  // 改挂客户 / 取消客户归属：只动这一张单，后端不回填历史单
  const rebind = useMutation({
    mutationFn: (payload: { shipmentId: number; customerId: number | null }) =>
      api.post(`/shipments/${payload.shipmentId}/customer`, { customer_id: payload.customerId }),
    onSuccess: () => {
      Toast.success('客户归属已更新')
      setTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['workbench-shipment-board'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const total = queue.data?.total ?? 0
  // 只有真正的「无主单」才给认领按钮：聚水潭写了别人名字的单（n: 桶）点了会被后端
  // 以「聚水潭已记录业务员，请先核对业务员映射」拒绝，不如不给按钮（2026-12-11）。
  const showClaimActions = !breakdown || (breakdown.view !== 'products' && breakdown.entry === 'unassigned')
  const showAmount = breakdown?.view === 'amount' || breakdown?.view === 'customers' 
  const clue = (row: PendingShipment) => row.distributor_name
    || (row.drp_co_id_from ? `分销商 ${row.drp_co_id_from}` : row.receiver_name) || (showClaimActions ? '暂无线索' : '')

  return (
    <>
      <SideSheet title={breakdown ? `${breakdown.label} · 订单明细` : '待认领出库单'}
        className="claim-queue" visible onCancel={onClose} width="min(1400px, 96vw)">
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
                // 只留内部订单号（o_id）：出库单号在侧滑标题和认领弹窗顶部都有，表里不重复占列
                { title: '内部单号', width: 104, render: (_: unknown, row: PendingShipment) => (
                  <div className="claim-queue__stack">
                    <span className="claim-queue__primary">{row.o_id || '—'}</span>
                    {/* 跨日期的待认领队列里补日期小字 */}
                    {!breakdown && row.io_date && (
                      <span className="claim-queue__sub">{formatBeijingDate(row.io_date).slice(5)}</span>
                    )}
                  </div>
                ) },
                { title: '店铺 / 客户线索', dataIndex: 'shop_name', width: 190, render: (name: string | null, row: PendingShipment) => (
                  <div className="claim-queue__stack">
                    <span className="claim-queue__ellipsis" title={name || ''}>{name || '—'}</span>
                    {clue(row) && <span className="claim-queue__sub claim-queue__ellipsis" title={clue(row)}>{clue(row)}</span>}
                  </div>
                ) },
                // SKU 维度下整页都是同一个 SKU，商品名列没有信息量，不显示
                ...(breakdown?.view !== 'products' ? [{ title: '出货商品',
                  render: (_: unknown, row: PendingShipment) => (
                    <span className="claim-queue__ellipsis" title={row.items_brief || ''}>{row.items_brief || '—'}</span>
                  ),
                }] : []),
                { title: '业务员', width: 130, render: (_: unknown, row: PendingShipment) => {
                  // 2026-12-11 主人口径：CRM 归属优先；没有账号的，聚水潭单上写了谁就直接写谁。
                  const owner = row.sales_name || row.sales_staff_name
                  return owner
                    ? <span className="claim-queue__ellipsis" title={owner}>{owner}</span>
                    : <span><span className="claim-queue__unassigned">未归属</span></span>
                } },
                ...(breakdown ? [{ title: '出库状态', width: 88, render: (_: unknown, row: PendingShipment) => (
                  STATUS_LABEL[row.status ?? ''] ?? '—'
                ) }] : []),
                ...(breakdown?.view === 'products' ? [{ title: '该 SKU 出库量', width: 100,
                  render: (_: unknown, row: PendingShipment) => row.sku_quantity == null ? '—'
                    : Number(row.sku_quantity).toLocaleString('zh-CN', { maximumFractionDigits: 4 }),
                }] : []),
                ...(showAmount ? [{ title: breakdown?.channel === 'supply' ? '计入的已付金额' : '计入的已核货值',
                  width: 200, render: (_: unknown, row: PendingShipment) => {
                    const money = (value: string) => formatMoney(toTwoDecimals(value), 'CNY')
                    const note = row.amount_basis === 'goods' ? [
                      row.outbound_payable != null && `应付 ${money(row.outbound_payable)}`,
                      row.outbound_freight != null && Number(row.outbound_freight) !== 0 && `运费 ${money(row.outbound_freight)}`,
                      row.outbound_discount != null && Number(row.outbound_discount) !== 0 && `优惠 ${money(row.outbound_discount)}`,
                    ].filter(Boolean).join(' · ') : ''
                    return <div className="claim-queue__stack">
                      <span>{row.counted_amount != null ? money(row.counted_amount)
                        : row.later_batch ? '已在首批计入'
                        : row.amount_basis === 'paid' ? (row.status === 'Confirmed' ? '尚未取得已付金额' : '出库待确认')
                        : row.amount_status === 'anomaly' ? '金额待核对' : '货值待核实'}</span>
                      {note && <span className="claim-queue__sub">{note}</span>}
                    </div>
                  } }] : []),
                ...(showClaimActions ? [{ title: '操作', width: 96, render: (_: unknown, row: PendingShipment) => {
                  if (row.status === 'SentCancelled') return '已取消' 
                  if (!canClaim) return '查看'
                  if (kind === 'owner' && row.sales_staff_name && row.sales_staff_name !== user?.name) return '待核对业务员'
                  if (!row.has_customer && !can('customer:view')) return '待关联客户'
                  return <Button size="small" theme="borderless" type="primary" onClick={() => openClaim(row)}>
                    {kind === 'customer' ? '关联客户' : '认领'}</Button>
                } }] : []),
              ]} />
            {total > 0 && <div className="claim-queue__footer">
              <span>共 {total} 张出库单</span>
              {/* 分页条常驻：选了每页 100 条时如果按 total > pageSize 隐藏，
                  用户就再也没法把条数改回来 */}
              <AppPagination page={page} pageSize={pageSize} total={total}
                onPageChange={(next) => setPage(next)}
                onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
            </div>}
          </>
        )}
      </SideSheet>
      <Modal title={kind === 'customer' ? '关联客户' : '认领归属'} visible={target !== null}
        okText={creating ? '建档并选中' : '确认'} cancelText={creating ? '返回选择客户' : '取消'}
        confirmLoading={claim.isPending || create.isPending}
        okButtonProps={{ disabled: creating ? !newName.trim() : !needsCustomer || customer == null }}
        onCancel={() => {
          if (claim.isPending || create.isPending) return
          if (creating) setCreating(false)
          else setTarget(null)
        }}
        onOk={() => {
          if (!needsCustomer) return
          if (creating && newName.trim()) create.mutate()
          else if (target) claim.mutate(target)
        }}>
        {target && (
          <div className="claim-queue__context">
            <strong>出库单 {target.io_id} · {target.shop_name || clue(target)}</strong>
            {kind === 'customer' && target.distributor_name && <span>分销商：{target.distributor_name}</span>}
            {kind === 'customer' && !target.distributor_name && target.receiver_name && (
              <span>收件人：{target.receiver_name}{mobileTail ? ` · 尾号 ${mobileTail}` : ''}</span>
            )}
            {kind === 'customer' && !target.distributor_name && !target.receiver_name && (
              <span>暂无客户线索，请核对原订单。</span>
            )}
            {!needsCustomer && (
              <span>当前客户：{target.customer_name || `#${target.customer_id ?? '—'}`}</span>
            )}
          </div>
        )}
        {/* 已挂客户的单：支持改挂/取消归属（挂错了能改回来） */}
        {!needsCustomer && target && (
          <div className="claim-queue__field">
            <div className="claim-queue__field-heading">
              <span>客户归属</span>
              {canClaim && (
                <span style={{ display: 'inline-flex', gap: 8 }}>
                  <Button size="small" onClick={() => setRebinding((value) => !value)}>
                    {rebinding ? '收起' : '改挂客户'}
                  </Button>
                  <Button size="small" type="danger" loading={rebind.isPending}
                    onClick={() => {
                      Modal.confirm({
                        title: '取消客户归属',
                        content: `确认取消出库单 ${target.io_id} 的客户归属？取消后恢复为未归属。`,
                        okText: '确定取消',
                        cancelText: '再想想',
                        onOk: () => rebind.mutate({ shipmentId: target.id, customerId: null }),
                      })
                    }}>取消归属</Button>
                </span>
              )}
            </div>
            {rebinding && (
              <div style={{ marginTop: 8 }}>
                <Select aria-label="改挂客户" filter remote showClear placeholder="搜索要改挂的客户"
                  style={{ width: '100%' }} onSearch={setKeyword} loading={customers.isLoading}
                  value={rebindCustomer ?? undefined}
                  onChange={(value) => setRebindCustomer(typeof value === 'number' ? value : null)}
                  optionList={options} />
                <div style={{ marginTop: 8, textAlign: 'right' }}>
                  <Button size="small" theme="solid" type="primary" disabled={!rebindCustomer}
                    loading={rebind.isPending}
                    onClick={() => rebind.mutate({ shipmentId: target.id, customerId: rebindCustomer })}>
                    保存改挂
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}
        {needsCustomer && (creating ? (
          <div className="claim-queue__form">
            <label className="claim-queue__field">
              <span>客户名称 <span className="claim-queue__required">*</span></span>
              <Input autoFocus value={newName} placeholder="输入客户名称" onChange={setNewName} />
            </label>
            <div className="claim-queue__grid">
              <div className="claim-queue__field">
                <span>客户类型</span>
                <Select aria-label="客户类型" value={newType}
                  optionList={[{ label: '企业', value: '企业' }, { label: '个人', value: '个人' }]}
                  onChange={(value) => setNewType(value === '个人' ? '个人' : '企业')} />
              </div>
              <label className="claim-queue__field">
                <span>联系电话</span>
                <Input value={newPhone} placeholder="输入联系电话" onChange={setNewPhone} />
              </label>
            </div>
            <label className="claim-queue__field">
              <span>备注</span>
              <Input value={newRemark} placeholder="如店铺或买家名称" onChange={setNewRemark} />
            </label>
          </div>
        ) : (
          <>
            <div className="claim-queue__field">
              <div className="claim-queue__field-heading">
                <span>客户</span>
                {can('customer:create') && (
                  <Button size="small" theme="borderless" onClick={() => setCreating(true)}>新建客户</Button>
                )}
              </div>
              <Select aria-label="客户" filter remote showClear placeholder="搜索已有客户档案" style={{ width: '100%' }}
                onSearch={setKeyword} loading={customers.isLoading} value={customer ?? undefined}
                onChange={(value) => setCustomer(typeof value === 'number' ? value : null)} optionList={options} />
            </div>
            {/* 聚水潭填了业务员的单，业务员整栏不显示（没得选也不必提示） */}
            {!target?.sales_staff_name?.trim() && (
              <div className="claim-queue__field">
                <span>业务员</span>
                <Select aria-label="业务员" showClear filter
                  placeholder={kind === 'owner' ? '默认本人' : '保留原归属'}
                  value={claimOwner ?? undefined}
                  onChange={(value) => {
                    setClaimOwner(typeof value === 'number' ? value : null)
                    setClaimOwnerEdited(true)
                  }}
                  optionList={ownerOptions} />
                {!claimOwnerEdited && claimOwner != null && (
                  <span className="claim-queue__hint">
                    {kind === 'owner'
                      ? '默认本人；可指定其他业务员（需分配权限）。'
                      : '默认本人；已有业务员保持不变。'}
                  </span>
                )}
              </div>
            )}
            {relatedRows.length > 0 && (
              <div className="claim-queue__field">
                <div className="claim-queue__field-heading">
                  <span>{related.data?.scope === 'buyer' ? '同买家未归属单' : '同收件人单据'}（已选 {relatedChecked.length}/{relatedRows.length}，计入该业务员）</span>
                  <Button size="small" theme="borderless" onClick={() => setRelatedChecked(
                    relatedChecked.length === relatedRows.length ? [] : relatedRows.map((item) => item.shipment_id),
                  )}>{relatedChecked.length === relatedRows.length ? '取消全选' : '一键全选'}</Button>
                </div>
                <div className="claim-queue__related">
                  {relatedRows.map((item) => (
                    <Checkbox key={item.shipment_id} checked={relatedChecked.includes(item.shipment_id)}
                      onChange={() => setRelatedChecked((prev) => prev.includes(item.shipment_id)
                        ? prev.filter((id) => id !== item.shipment_id)
                        : [...prev, item.shipment_id])}>
                      <span className="claim-queue__related-row">
                        {item.io_id}{day ? '' : ` · ${(item.io_date ?? '').slice(0, 10)}`} · {item.shop_name ?? '—'}
                      </span>
                    </Checkbox>
                  ))}
                </div>
              </div>
            )}
          </>
        ))}
      </Modal>
    </>
  )
}
