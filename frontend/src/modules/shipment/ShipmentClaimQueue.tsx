import { ProductChoice } from '../../shared/components/ProductChoice'
import { useEffect, useState } from 'react'
import { Banner, Button, Checkbox, DatePicker, Input, Modal, Select, SideSheet, Table, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'

import { api } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import CustomerCreateModal from '../customer/CustomerCreateModal'
import { STATUS_LABEL } from './shipment-shared'
import { formatBeijingDate } from '../../shared/beijing-time'
import './shipment-claim-queue.css'
import { listCustomers } from '../../shared/api/customer'
import { useCustomerClaim } from './CustomerClaimPreview'
import { listRelatedShipments } from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'

type Kind = 'customer' | 'owner'
type Channel = 'offline' | 'supply' | 'all'

/** 去掉人名后的花名括号：「张晟源（阿福）」→「张晟源」。
 *  聚水潭写全名、账号只写本名，严格相等会把本人挡在认领门外（2026-12-11）。 */
const baseName = (name?: string | null) => (name ?? '').split(/[（(]/)[0].trim()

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
  endDay?: string
  /** 产品维度的状态口径，与工作台筛选保持一致（2026-12-11）。 */
  skuStatus?: 'all' | 'confirmed' | 'wait'
}

interface PendingShipment {
  item_previews?: { label: string; image?: string | null }[] | null
  id: number
  io_id: number
  o_id?: number | null
  shop_name?: string | null
  source_created_at?: string | null
  io_date?: string | null
  shop_buyer_id?: string | null
  receiver_name?: string | null
  /** 终端买家号：供销单收件人常为空，退一档用它区分每一行（2026-12-12） */
  buyer_id?: string | null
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
  refund_deduction?: string
  counted_amount?: string | null
  amount_status?: string
  amount_basis?: 'due' | 'goods'
  outbound_payable?: string | null
  outbound_freight?: string | null
  outbound_discount?: string | null
  sku_quantity?: string | null
  later_batch?: boolean
}

/** 待归属供销明细里的分销商分组：一家一行，点进去只看这家（2026-12-12）。 */
interface DrpGroup {
  drp_co_id: string
  name: string | null
  shipment_count: number
  amount: string
  missing_amount_count: number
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
  const [filterDay, setDay] = useState(initial.day)
  const day = breakdown?.day ?? filterDay
  const ranged = !!breakdown?.endDay && breakdown.endDay !== breakdown.day
  const [filterChannel, setChannel] = useState<Channel>(initial.channel ?? 'all')
  const channel = breakdown ? breakdown.channel ?? 'all' : filterChannel
  const [page, setPage] = useState(1)
  // 每页条数记住用户上次的选择（localStorage），刷新后沿用
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [target, setTarget] = useState<PendingShipment | null>(null)
  const [claimResultLink, setClaimResultLink] = useState<string>()
  type CustomerOption = { label: string; value: number }
  const [selected, setSelected] = useState<CustomerOption | null>(null)
  const customer = selected?.value ?? null
  const [keyword, setKeyword] = useState('')
  // 新建客户走客户中心的同一个弹窗（CustomerCreateModal），这里不再自建表单
  const [createVisible, setCreateVisible] = useState(false)
  // 认领客户的同时定业务员：默认本人，已归属的照常保留，改动下拉才覆盖（与订单中心认领口径一致）。
  const [claimOwner, setClaimOwner] = useState<number | null>(null)
  const [claimOwnerEdited, setClaimOwnerEdited] = useState(false)
  const [relatedChecked, setRelatedChecked] = useState<number[]>([])
  // 已挂客户的单：改挂/取消归属
  const [rebinding, setRebinding] = useState(false)
  const [replacement, setReplacement] = useState<CustomerOption | null>(null)
  const rebindCustomer = replacement?.value ?? null
  // 待归属供销明细按分销商下钻：空＝看全部，选了某家只看那一家的单（2026-12-12）
  const [drp, setDrp] = useState<string | null>(null)
  const drpMode = Boolean(breakdown && breakdown.view === 'customers' && breakdown.entry === 'unassigned'
    && breakdown.channel === 'supply')
  useEffect(() => {
    setDrp(null)
    setPage(1)
  }, [breakdown?.entry, breakdown?.channel, breakdown?.day, breakdown?.endDay, breakdown?.view, breakdown?.skuStatus])
  const queryClient = useQueryClient()
  /** 打开认领弹窗：清空上一次选择，按行的归属状态给业务员默认值。 */
  function openClaim(row: PendingShipment) {
    setTarget(row)
    setSelected(null)
    setKeyword('')
    setCreateVisible(false)
    // 聚水潭填报了业务员的单不再认领业务员，只有两边都空才默认本人。
    setClaimOwner(row.sales_owner_id == null && !row.sales_staff_name?.trim() ? (user?.id ?? null) : null)
    setClaimOwnerEdited(false)
    setRelatedChecked([])
    setRelatedInitFor(null)
    setRebinding(false)
    setReplacement(null)
  }
  const queue = useQuery({
    queryKey: ['shipment-claim-queue', breakdown, kind, day, channel, page, pageSize, filter, drp],
    queryFn: () => api.get<{
      items: PendingShipment[]; total: number; scoped?: boolean
      distributors?: DrpGroup[]
    }>(
      breakdown ? '/shipments/board-details' : '/shipments/claim-queue',
      {
        kind: breakdown ? undefined : kind, view: breakdown?.view, entry: breakdown?.entry, day, end_day: breakdown?.endDay, page,
        page_size: pageSize, sku_status: breakdown?.skuStatus,
        keyword: filter || undefined, supply_only: channel === 'all' ? undefined : channel === 'supply',
        drp_co_id: drp ?? undefined,
      },
    ),
  })
  // 分组条只在「待归属供销」出现；每家名字和单数由后端按同一金额口径算好。
  const drpGroups = drpMode ? (queue.data?.distributors ?? []) : []
  const drpAllCount = drpGroups.reduce((sum, group) => sum + group.shipment_count, 0)
  const needsCustomer = Boolean(target && !target.has_customer)
  const customers = useQuery({
    queryKey: ['shipment-claim-customer-search', keyword],
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
    enabled: (needsCustomer || rebinding) && can('customer:view'),
  })
  const preview = useCustomerClaim(needsCustomer && target ? [target.id] : [])
  // 批量认领仍限定在选中出库单的建单日，避免扩大勾选范围。
  const relatedDay = ranged ? target?.source_created_at?.slice(0, 10) : day
  const related = useQuery({
    queryKey: ['shipment-related', target?.id, relatedDay, channel, kind, !!breakdown],
    queryFn: () => listRelatedShipments(target!.id, {
      day: relatedDay,
      by_created: !!breakdown,
      supply_only: channel === 'all' ? undefined : channel === 'supply',
      // 认客户看「客户还空着」，认业务员看「业务员还空着」：口径要跟着入口走（2026-12-12）
      kind,
    }),
    enabled: target != null && kind === 'owner' && (!ranged || !!relatedDay),
  })
  const relatedRows = related.data?.items ?? []
  // 候选第一次拿到时默认全选（主人要"点一次清一批"）；同一张单只初始化一次，取消勾选后不会被重置。
  const [relatedInitFor, setRelatedInitFor] = useState<number | null>(null)
  useEffect(() => {
    if (!target || !related.data || relatedInitFor === target.id) return
    setRelatedChecked(related.data.items.map((item) => item.shipment_id))
    setRelatedInitFor(target.id)
  }, [target, related.data, relatedInitFor])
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
  const options = (customers.data?.items ?? []).map((item) => ({ label: item.name, value: item.id }))
  // 远程搜索清空后，默认页不一定包含刚选中的客户。
  const pinned = rebinding ? replacement : selected
  if (pinned && !options.some(option => option.value === pinned.value)) options.unshift(pinned)
  const selection = (value: unknown) => options.find(option => option.value === value) ?? null
  const claim = useMutation({
    mutationFn: async (row: PendingShipment) => {
      if (kind === 'owner') {
        // 管理员可以帮别人指定（claimOwner 改选别人）；不改就是认领给自己
        const payload = { kind, customer_id: customer, sales_owner_id: claimOwner, version: preview.version }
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
        return { done, backfilled: res.backfilled, skipped, customerId: row.customer_id ?? customer }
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
      const { done, backfilled } = await preview.confirm(payload)
      return { done, backfilled, skipped: 0, customerId: customer }
    },
    onSuccess: ({ done, backfilled, skipped, customerId }, row) => {
      const skippedText = skipped ? `，${skipped} 张已被别人认领` : ''
      Toast.success(backfilled
        ? `已认领 ${done} 张，同时关联同买家/分销商历史单 ${backfilled} 张${skippedText}`
        : `已认领 ${done} 张${skippedText}`)
      const orderFilter = done === 1 && !backfilled && row.o_id ? `&jst_order=${row.o_id}` : ''
      setClaimResultLink(customerId && can('customer:view') ? `/customers/${customerId}?tab=orders${orderFilter}` : undefined)
      setTarget(null)
      if (queue.data?.items.length === 1 && page > 1) setPage(page - 1)
      void queryClient.invalidateQueries({ queryKey: ['purchase-signals'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-related'] })
      for (const key of ['jst-orders', 'jst-distributors', 'jst-receivables', 'analysis-board', 'customers']) {
        void queryClient.invalidateQueries({ queryKey: [key] })
      }
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customer'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-shipments'] })
    },
    onError: (error: Error) => {
      if (kind === 'owner' && needsCustomer) void preview.refresh()
      Toast.error(error.message)
      void queryClient.invalidateQueries({ queryKey: ['shipment-claim-queue'] })
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customer'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-shipments'] })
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
      for (const key of ['jst-orders', 'jst-distributors', 'jst-receivables', 'analysis-board', 'customers']) {
        void queryClient.invalidateQueries({ queryKey: [key] })
      }
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customer'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-shipments'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const total = queue.data?.total ?? 0
  // 只有真正的「无主单」才给认领按钮：聚水潭写了别人名字的单（n: 桶）点了会被后端
  // 以「聚水潭已记录业务员，请先核对业务员映射」拒绝，不如不给按钮（2026-12-11）。
  const showClaimActions = !breakdown || (breakdown.view !== 'products' && breakdown.entry === 'unassigned')
  const showAmount = breakdown?.view === 'amount' || breakdown?.view === 'customers' 
  // 买家账号仅用于识别，认领沿用后端的分销商编号或买家编号。
  const buyerLabel = (row: PendingShipment) =>
    row.shop_buyer_id?.trim() || (row.buyer_id ? `买家尾号 ${row.buyer_id.slice(-4)}` : '')
  const clue = (row: PendingShipment) =>
    row.distributor_name || (row.drp_co_id_from ? '分销商待核对' : buyerLabel(row))
    || (showClaimActions ? '暂无买家信息' : '')

  return (
    <>
      <SideSheet title={breakdown ? `${breakdown.label} · 订单明细` : '待认领出库单'}
        className="claim-queue" visible onCancel={onClose} width="min(1400px, 96vw)">
        {claimResultLink && (
          <Banner type="success" fullMode={false}
            onClose={() => setClaimResultLink(undefined)}
            description={<Link to={claimResultLink} onClick={onClose}>在客户档案查看已认领订单</Link>} />
        )}
        {breakdown ? (
          <>
            <div className="claim-queue__meta">
              <span className="claim-queue__chip">{breakdown.day}{ranged && ` 至 ${breakdown.endDay}`}</span>
              {breakdown.channel && (
                <span className="claim-queue__chip">{breakdown.channel === 'supply' ? '供销渠道' : '线下批发'}</span>
              )}
              <span className="claim-queue__chip claim-queue__chip--count">共 {total} 张</span>
              {queue.data?.scoped && <span className="claim-queue__hint">仅显示你可查看的订单</span>}
              {breakdown.view === 'customers' && breakdown.entry !== 'unassigned' && (
                <Link className="claim-queue__link" to={`/customers/${breakdown.entry}?tab=orders`} onClick={onClose}>查看客户档案</Link>
              )}
            </div>
            {/* 待归属供销：先按分销商分堆，业务员不用在 290 张里翻（2026-12-12） */}
            {drpMode && drpGroups.length > 0 && (
              <div className="claim-queue__drps" role="group" aria-label="按分销商筛选">
                <button type="button"
                  className={`claim-queue__drp${drp === null ? ' claim-queue__drp--on' : ''}`}
                  onClick={() => { setDrp(null); setPage(1) }}>
                  全部分销商<small>{drpAllCount} 张</small>
                </button>
                {drpGroups.map((group) => (
                  <button type="button" key={group.drp_co_id}
                    className={`claim-queue__drp${drp === group.drp_co_id ? ' claim-queue__drp--on' : ''}`}
                    title={group.name ?? group.drp_co_id}
                    onClick={() => { setDrp(group.drp_co_id); setPage(1) }}>
                    <span className="claim-queue__ellipsis">{group.name ?? '分销商待核对'}</span>
                    <small>{group.shipment_count} 张</small>
                  </button>
                ))}
              </div>
            )}
            {drpMode && drp !== null && (
              <p className="claim-queue__drpHint">
                仅显示该分销商的订单。认领时，同一分销商未关联客户的订单将一并关联至所选客户
              </p>
            )}
          </>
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
          <Input aria-label="搜索待认领出库单" placeholder="单号 / 买家账号 / 店铺 / 商品 / 收件人"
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
                    {ranged && row.source_created_at && (
                      <span className="claim-queue__sub">{row.source_created_at.slice(0, 10)}</span>
                    )}
                    {!breakdown && row.io_date && (
                      <span className="claim-queue__sub">{formatBeijingDate(row.io_date).slice(5)}</span>
                    )}
                  </div>
                ) },
                { title: '分销商 / 买家', dataIndex: 'shop_name', width: 210, render: (name: string | null, row: PendingShipment) => {
                  const shop = name || ''
                  const primary = clue(row)
                  const primaryTitle = primary.startsWith('买家尾号') && row.buyer_id ? `买家号 ${row.buyer_id}` : primary
                  return (
                    <div className="claim-queue__stack claim-queue__buyer">
                      <span className="claim-queue__primary" title={primaryTitle || shop}>{primary || shop || '—'}</span>
                      {row.receiver_name && <span className="claim-queue__sub">收件人 {row.receiver_name}</span>}
                      {primary && shop && primary !== shop && <span className="claim-queue__sub">{shop}</span>}
                    </div>
                  )
                } },
                // SKU 维度下整页都是同一个 SKU，商品名列没有信息量，不显示
                ...(breakdown?.view !== 'products' ? [{ title: '出货商品',
                  className: 'claim-queue__product-column', align: 'left' as const,
                  render: (_: unknown, row: PendingShipment) => (
                    row.item_previews?.length ? (
                      <div className="claim-queue__product-list">
                        {row.item_previews.map((item, index) => (
                          <ProductChoice key={index} src={item.image}>{item.label}</ProductChoice>
                        ))}
                      </div>
                    ) : <span className="claim-queue__ellipsis claim-queue__product-summary" title={row.items_brief || ''}>{row.items_brief || '—'}</span>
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
                ...(showAmount ? [{ title: '建单金额',
                  width: 200, render: (_: unknown, row: PendingShipment) => {
                    const money = (value: string) => formatMoney(toTwoDecimals(value), 'CNY')
                    const note = row.amount_basis === 'goods' ? [
                      row.outbound_payable != null && `应付 ${money(row.outbound_payable)}`,
                      row.outbound_freight != null && Number(row.outbound_freight) !== 0 && `运费 ${money(row.outbound_freight)}`,
                      row.outbound_discount != null && Number(row.outbound_discount) !== 0 && `优惠 ${money(row.outbound_discount)}`,
                    ].filter(Boolean).join(' · ') : ''
                    return <div className="claim-queue__stack">
                      <span title={row.later_batch ? '同一订单分多次出库，货款已在第一批那张单上计入，本张不重复计' : undefined}>
                        {row.counted_amount != null ? money(row.counted_amount)
                        : row.later_batch ? '同单已计'
                        : row.amount_basis === 'due' ? '尚未取得应付金额'
                        : row.amount_status === 'anomaly' ? '金额待核对' : '货值待核实'}</span>
                      {row.refund_deduction && Number(row.refund_deduction) > 0 && <span className="claim-queue__sub">已扣售后 {money(row.refund_deduction)}</span>}
                      {note && <span className="claim-queue__sub">{note}</span>}
                    </div>
                  } }] : []),
                ...(showClaimActions ? [{ title: '操作', width: 96, render: (_: unknown, row: PendingShipment) => {
                  if (row.status === 'SentCancelled') return '已取消' 
                  if (!canClaim) return '查看'
                  if (kind === 'owner' && row.sales_staff_name && baseName(row.sales_staff_name) !== baseName(user?.name)) return '待核对业务员'
                  if (!row.has_customer && !can('customer:view')) return '待关联客户'
                  return <Button size="small" theme="borderless" type="primary" onClick={() => openClaim(row)}>
                    {kind === 'customer' ? '关联客户' : '认领'}</Button>
                } }] : []),
              ]} />
            {showAmount && <p className="claim-queue__footnote">
              金额按订单计一次：同一订单分多次出库时，货款只计入第一批那张出库单，其余批次显示「同单已计」，并非漏算
            </p>}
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
        okText="确认" cancelText="取消"
        confirmLoading={claim.isPending}
        okButtonProps={{ disabled: !needsCustomer || customer == null || !preview.ready }}
        onCancel={() => {
          if (claim.isPending) return
          setTarget(null)
        }}
        onOk={() => {
          if (!needsCustomer || !preview.ready) return
          if (target) claim.mutate(target)
        }}>
        {target && (
          <div className="claim-queue__context">
            <strong>{target.distributor_name || target.drp_co_id_from ? '分销商' : '买家账号'}：{clue(target)}</strong>
            <span>出库单 {target.io_id}{target.shop_name && ` · ${target.shop_name}`}</span>
            {target.receiver_name && <span>收件人：{target.receiver_name}</span>}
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
                        content: `确认取消出库单 ${target.io_id} 的客户归属？取消后恢复为未归属`,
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
                  onChange={(value) => setReplacement(selection(value))}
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
        {needsCustomer && (
          <>
            <div className="claim-queue__field">
              <div className="claim-queue__field-heading">
                <span>客户</span>
                {can('customer:create') && (
                  <Button size="small" theme="borderless" onClick={() => setCreateVisible(true)}>新建客户</Button>
                )}
              </div>
              <Select aria-label="客户" filter remote showClear placeholder="搜索已有客户档案" style={{ width: '100%' }}
                onSearch={setKeyword} loading={customers.isLoading} value={customer ?? undefined}
                onChange={(value) => setSelected(selection(value))} optionList={options} />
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
                      ? '默认本人；可指定其他业务员（需分配权限）'
                      : '默认本人；已有业务员保持不变'}
                  </span>
                )}
              </div>
            )}
            {preview.notice}
            {kind === 'owner' && relatedRows.length > 0 && (
              <div className="claim-queue__field">
                <div className="claim-queue__field-heading">
                  <span>{related.data?.scope === 'drp' ? '同分销商待认领业务员'
                    : related.data?.scope === 'buyer' ? '同买家待认领业务员' : '同收件人单据'}<em>{relatedChecked.length}/{relatedRows.length}</em></span>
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
                        {item.io_id}
                        <span className="claim-queue__related-sub">
                          {item.receiver_name
                          || (item.buyer_id ? `买家尾号 ${item.buyer_id.slice(-4)}` : '收件人未知')}
                          {item.pay_amount != null ? ` · ${formatMoney(toTwoDecimals(item.pay_amount), 'CNY')}` : ''}
                          {` · ${(item.status && STATUS_LABEL[item.status]) || '—'}`}
                          {day ? '' : ` · ${(item.io_date ?? '').slice(0, 10)}`}
                        </span>
                      </span>
                    </Checkbox>
                  ))}
                </div>
              </div>
            )}
          </>
        )}
      </Modal>
      {/* 新建客户：复用客户中心同一套表单（字段、校验、查重只有一份） */}
      {can('customer:create') && (
        <CustomerCreateModal
          visible={createVisible}
          onCancel={() => setCreateVisible(false)}
          onCreated={(item) => {
            setSelected({ value: item.id, label: item.name })
            setCreateVisible(false)
            void queryClient.invalidateQueries({ queryKey: ['shipment-claim-customer-search'] })
          }}
        />
      )}
    </>
  )
}
