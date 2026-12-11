import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Banner, Button, DatePicker, Input, Modal, Select, SideSheet, Spin, Switch, Table, Tabs, Tag, Toast, Tooltip,
} from '@douyinfe/semi-ui'
import { IconChevronDown, IconChevronUp, IconInfoCircle, IconSetting } from '@douyinfe/semi-icons'

import { createCustomer, listCustomers } from '../../shared/api/customer'
import { AppPagination } from '../../shared/components/AppPagination'
import {
  changeShipmentItemPrice, claimShipment, exportShipments, getShipment, listBuyerLinks, listDrpLinks, listSalesLinks, listShipments,
  saveBuyerLink, saveDrpLink, saveSalesLink, shipmentFacets, shipmentOrderReconcile,
  shipmentSyncStatus, triggerShipmentSync,
  type ReconcileRow, type SalesLink, type Shipment, type ShipmentItem,
} from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'
import { formatBeijingTime } from '../../shared/beijing-time'
import SectionCard from '../../shared/components/SectionCard'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import { AMOUNT_LABEL, ATTR_LABEL, STATUS_LABEL, numCell, numTitle } from './shipment-shared'
import './shipment-ledger.css'

/** 买家/分销商对照共用的客户远程搜索选择器。 */
function CustomerSelect({ value, onChange }: { value?: number | null; onChange: (v: number | null) => void }) {
  const [keyword, setKeyword] = useState('')
  const query = useQuery({
    queryKey: ['shipment-customer-search', keyword],
    queryFn: () => listCustomers({ keyword: keyword || undefined, page: 1, page_size: 20 }),
  })
  return (
    <Select
      filter
      remote
      showClear
      placeholder="搜索客户名称"
      style={{ width: '100%' }}
      value={value ?? undefined}
      onSearch={setKeyword}
      onChange={(v) => onChange(typeof v === 'number' ? v : null)}
      loading={query.isLoading}
      optionList={(query.data?.items ?? []).map((c) => ({ label: c.name, value: c.id }))}
    />
  )
}

export default function ShipmentLedgerPage() {
  const { can } = usePermissions()
  // 改价：信息摆在详情里，业务员自己决定改不改；改就必填原因并留痕
  const [priceEdit, setPriceEdit] = useState<ShipmentItem | null>(null)
  const [newPrice, setNewPrice] = useState('')
  const [priceReason, setPriceReason] = useState('')
  const queryClient = useQueryClient()
  const [tab, setTab] = useState('ledger')
  // 口径说明默认收起：点小三角展开，不再铺一大块浅蓝横幅
  const [showNotice, setShowNotice] = useState(false)
  // 筛选行：店铺/类型/归属常驻第二行（2026-12-09 主人原型稿）
  const [shopFilter, setShopFilter] = useState<string | undefined>(undefined)
  const [typeFilter, setTypeFilter] = useState<string | undefined>(undefined)
  // 2026-12-09 主人拍板「作废的不算」：默认排除作废单，想看再打开
  const [showVoided, setShowVoided] = useState(false)
  // ---- 状态chips：台账按金额关区分情况（2026-12-09 主人「不同情况没有区分」）----
  const [ledgerStatus, setLedgerStatus] = useState<string>('all')
  // ---- 对照维护收进设置抽屉（配置不占业务页签）----
  const [sheetOpen, setSheetOpen] = useState(false)
  const [sheetTab, setSheetTab] = useState('buyers')
  const [recRange, setRecRange] = useState<[string, string] | null>(() => {
    const end = new Date(Date.now() + 8 * 3600_000)
    const start = new Date(end.getTime() - 29 * 86400_000)
    return [start.toISOString().slice(0, 10), end.toISOString().slice(0, 10)]
  })
  const [recShowUnlinked, setRecShowUnlinked] = useState(false)
  const recQuery = useQuery({
    queryKey: ['shipment-reconcile', recRange],
    queryFn: () => shipmentOrderReconcile(recRange ? { date_from: recRange[0], date_to: recRange[1] } : {}),
    enabled: tab === 'reconcile',
  })
  const recItems = recQuery.data?.items ?? []
  const recLinked = recItems.filter((r) => r.crm_order_id !== null)
  const recUnlinked = recItems.length - recLinked.length
  const recUnlinkedBatches = recItems.reduce((s, r) => (r.crm_order_id === null ? s + r.batch_count : s), 0)
  const recRows = recShowUnlinked ? recItems : recLinked
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [linkPageSize, setLinkPageSize] = useState(20)
  const [range, setRange] = useState<[string, string] | null>(null)
  const [attribution, setAttribution] = useState<string | undefined>(undefined)
  const [keyword, setKeyword] = useState('')
  const [keywordInput, setKeywordInput] = useState('')
  const [detailId, setDetailId] = useState<number | null>(null)
  const [claimTarget, setClaimTarget] = useState<Shipment | null>(null)
  const [claimCustomer, setClaimCustomer] = useState<number | null>(null)
  const [claimOwner, setClaimOwner] = useState<number | null>(null)
  // 2026-12-10 主人：「确实没有就新建一次」——认领弹窗内联建档，建完自动选中，不用跳走
  const [claimNewOpen, setClaimNewOpen] = useState(false)
  const [claimNew, setClaimNew] = useState({ name: '', type: '企业' as '企业' | '个人', phone: '', remark: '' })
  const [linkModal, setLinkModal] = useState<'buyer' | 'drp' | null>(null)
  const [linkForm, setLinkForm] = useState({ shop_id: '', buyer_id: '', drp_co_id: '', name: '' })
  const [linkCustomer, setLinkCustomer] = useState<number | null>(null)
  const [linkPage, setLinkPage] = useState(1)
  const [salesTarget, setSalesTarget] = useState<SalesLink | null>(null)
  const [salesUser, setSalesUser] = useState<number | null>(null)

  // 关键词搜索跨状态找单：有关键词时chips让位（等同「全部」），避免搜无价单搜不到
  const effectiveStatus = keyword ? undefined : (ledgerStatus === 'all' ? undefined : ledgerStatus)
  const listQuery = {
    page, page_size: pageSize,
    date_from: range?.[0], date_to: range?.[1],
    attribution, amount_status: effectiveStatus, keyword: keyword || undefined,
    shop_id: shopFilter, order_type: typeFilter,
    exclude_voided: !showVoided,
  }
  const query = useQuery({
    queryKey: ['shipments', page, pageSize, range, attribution, effectiveStatus, keyword, shopFilter, typeFilter, showVoided],
    queryFn: () => listShipments(listQuery),
    enabled: tab === 'ledger',
  })
  const facets = useQuery({
    queryKey: ['shipment-facets'],
    queryFn: shipmentFacets,
    enabled: tab === 'ledger',
  })
  const status = useQuery({ queryKey: ['shipment-sync-status'], queryFn: shipmentSyncStatus })
  const detail = useQuery({
    queryKey: ['shipment-detail', detailId],
    queryFn: () => getShipment(detailId as number),
    enabled: detailId != null,
  })
  const priceMutation = useMutation({
    mutationFn: () => changeShipmentItemPrice(detailId as number, priceEdit!.id, {
      sale_price: newPrice.trim(), reason: priceReason.trim(),
    }),
    onSuccess: () => {
      Toast.success('单价已改，原价、改动人、原因已留痕')
      setPriceEdit(null)
      setNewPrice('')
      setPriceReason('')
      void detail.refetch()
    },
    onError: (e: Error) => Toast.error(e.message || '改价失败'),
  })
  const users = useQuery({
    queryKey: ['shipment-owner-options'],
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: claimTarget != null || salesTarget != null || (sheetOpen && sheetTab === 'sales'),
  })
  const salesLinks = useQuery({
    queryKey: ['shipment-sales-links', linkPage],
    queryFn: () => listSalesLinks({ page: linkPage, page_size: linkPageSize }),
    enabled: sheetOpen && sheetTab === 'sales',
  })
  const buyerLinks = useQuery({
    queryKey: ['shipment-buyer-links', linkPage],
    queryFn: () => listBuyerLinks({ page: linkPage, page_size: linkPageSize }),
    enabled: sheetOpen && sheetTab === 'buyers',
  })
  const drpLinks = useQuery({
    queryKey: ['shipment-drp-links', linkPage],
    queryFn: () => listDrpLinks({ page: linkPage, page_size: linkPageSize }),
    enabled: sheetOpen && sheetTab === 'drp',
  })

  const sync = useMutation({
    mutationFn: triggerShipmentSync,
    onSuccess: () => {
      Toast.success('同步已在后台开始，稍后刷新查看')
      void queryClient.invalidateQueries({ queryKey: ['shipment-sync-status'] })
    },
    onError: (e: Error) => Toast.error(e.message || '触发同步失败'),
  })
  const claim = useMutation({
    mutationFn: () => claimShipment(claimTarget!.id, {
      customer_id: claimCustomer as number, sales_owner_id: claimOwner,
    }),
    onSuccess: (data) => {
      Toast.success(data.backfilled > 0
        ? `已认领，并回填同买家历史未归属单 ${data.backfilled} 张`
        : '已认领，之后这个买家的出货会自动挂到该客户')
      setClaimTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['shipments'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-sync-status'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-buyer-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-drp-links'] })
    },
    onError: (e: Error) => Toast.error(e.message || '认领失败'),
  })
  /* 认领时当场建客户（2026-12-10）：只填名称+类型，电话/备注可选。
     建完把新客户 id 塞进 claimCustomer，再点「确认认领」就完成挂接，
     不需要离开这个弹窗、也不用回台账重新找单。 */
  const createClaimCustomer = useMutation({
    mutationFn: () => createCustomer({
      name: claimNew.name.trim(),
      customer_type: claimNew.type,
      phone: claimNew.phone.trim() || null,
      remark: claimNew.remark.trim() || null,
    }),
    onSuccess: (created) => {
      setClaimCustomer(created.id)
      setClaimNewOpen(false)
      setClaimNew({ name: '', type: '企业', phone: '', remark: '' })
      Toast.success(`已建档「${created.name}」，点「确认认领」即可挂上`)
      void queryClient.invalidateQueries({ queryKey: ['shipment-customer-search'] })
    },
    onError: (e: Error) => Toast.error(e.message || '建档失败'),
  })
  const saveLink = useMutation({
    mutationFn: () => linkModal === 'buyer'
      ? saveBuyerLink({
        shop_id: linkForm.shop_id.trim(), buyer_id: linkForm.buyer_id.trim(),
        customer_id: linkCustomer as number, buyer_name: linkForm.name.trim() || null,
      })
      : saveDrpLink({
        drp_co_id: linkForm.drp_co_id.trim(), customer_id: linkCustomer as number,
        drp_name: linkForm.name.trim() || null,
      }),
    onSuccess: () => {
      Toast.success('对照已保存，之后同买家/分销商的出货自动挂该客户')
      setLinkModal(null)
      void queryClient.invalidateQueries({ queryKey: ['shipment-buyer-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipment-drp-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipments'] })
    },
    onError: (e: Error) => Toast.error(e.message || '保存失败'),
  })

  const saveSales = useMutation({
    mutationFn: () => saveSalesLink({ jst_name: salesTarget!.jst_name, user_id: salesUser as number }),
    onSuccess: (data) => {
      Toast.success(data.backfilled > 0 ? `已指认，并回填同名历史单 ${data.backfilled} 张的业务员` : '已指认，往后这个名字的单自动归他')
      setSalesTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['shipment-sales-links'] })
      void queryClient.invalidateQueries({ queryKey: ['shipments'] })
    },
    onError: (e: Error) => Toast.error(e.message || '指认失败'),
  })

  const rows = query.data?.items ?? []
  // chips 跟列表同口径：不含作废时用 counts，打开「含作废」时用 counts_all
  const counts = (showVoided ? status.data?.counts_all : status.data?.counts) ?? {}
  const amountCounts = counts.amount ?? {}
  const unattributed = counts.attribution?.unattributed ?? 0
  const canClaim = can('customer:update') || can('customer:assign')

  const columns = useMemo(() => [
    { title: '出库单号', dataIndex: 'io_id', width: 110 },
    {
      title: '出库日期', dataIndex: 'io_date', width: 150,
      render: (v: string | null) => (v ? formatBeijingTime(v) : '—'),
    },
    {
      // 店铺名常带平台前缀＋完整店名（头条放心购-抖音锦绣百货…），150px 只能显示半截，
      // 主人 2026-12-10：居中且要把全名放出来。宽度给到 220，仍放不下时单行省略 + 悬停看全名。
      title: '店铺', dataIndex: 'shop_name', width: 220, align: 'center' as const,
      render: (v: string | null) => (v
        ? (
          <Tooltip content={v} position="top">
            <span className="ledger-shop-name">{v}</span>
          </Tooltip>
        )
        : '—'),
    },
    {
      // 供销单优先显示分销商名（从聚水潭订单的 drp_from 带出来）；
      // 名字拿不到时退回编号，让人至少知道是哪一家。
      title: '买家 / 分销商', width: 170,
      render: (_: unknown, r: Shipment) => {
        if (r.distributor_name) {
          return (
            <span className="jst-drp-name" title={`分销商：${r.distributor_name}（编号 ${r.drp_co_id_from ?? '—'}）`}>
              {r.distributor_name}
            </span>
          )
        }
        return r.shop_buyer_id || r.receiver_name || r.drp_co_id_from || r.buyer_id || '—'
      },
    },
    {
      title: '业务员', width: 120,
      render: (_: unknown, r: Shipment) => {
        const name = r.sales_name || r.sales_staff_name
        if (name) return name
        // 没写业务员（外部系统导入单常见）：悬浮显示店铺全名，店铺名里常带业务员花名
        //（如「线下批发-木棉（Sally）」），让人一眼看出该归给谁，而不是干瞪着一个「—」。
        return r.shop_name
          ? (
            <Tooltip content={`店铺：${r.shop_name}`} position="top">
              <span style={{ color: 'var(--crm-text-3)' }}>—</span>
            </Tooltip>
          )
          : '—'
      },
    },
    {
      title: '客户', width: 160,
      render: (_: unknown, r: Shipment) => r.customer_name
        ? <span>{r.customer_name}</span>
        : <Tag color="orange" size="small">未归属</Tag>,
    },
    {
      title: 'CRM 订单', width: 130,
      render: (_: unknown, r: Shipment) => r.crm_order_id
        ? <Link to={`/orders/${r.crm_order_id}`} style={{ color: 'var(--crm-primary)' }}>{r.crm_order_no}</Link>
        : '—',
    },
    { dataIndex: 'pay_amount', width: 110, align: 'right' as const, title: numTitle('应付金额'), render: (v: string | null) => (v === null || v === undefined ? '—' : numCell(formatMoney(toTwoDecimals(v), 'CNY'))) },
    {
      title: '金额关', dataIndex: 'amount_status', width: 100,
      render: (v: string) => <Tag color={AMOUNT_LABEL[v]?.color ?? 'grey'} size="small">{AMOUNT_LABEL[v]?.text ?? v}</Tag>,
    },
    {
      title: '单据状态', dataIndex: 'status', width: 100,
      render: (v: string) => (v === 'Delete' || v === 'Cancelled'
        ? <Tag color="grey" size="small">{STATUS_LABEL[v] ?? v}</Tag>
        : <span>{STATUS_LABEL[v] ?? v}</span>),
    },
    {
      title: '归属', dataIndex: 'attribution_status', width: 100,
      render: (v: string) => <Tag color={ATTR_LABEL[v]?.color ?? 'grey'} size="small">{ATTR_LABEL[v]?.text ?? v}</Tag>,
    },
    {
      title: '操作', width: 130, fixed: 'right' as const,
      render: (_: unknown, r: Shipment) => (
        <span style={{ display: 'inline-flex', gap: 8 }}>
          <Button theme="light" type="primary" size="small" onClick={() => setDetailId(r.id)}>详情</Button>
          {canClaim && r.attribution_status === 'unattributed' && (
            <Button theme="light" type="primary" size="small" onClick={() => {
              setClaimTarget(r); setClaimCustomer(null); setClaimOwner(null)
              setClaimNewOpen(false); setClaimNew({ name: '', type: '企业', phone: '', remark: '' })
            }}>认领</Button>
          )}
        </span>
      ),
    },
  ], [canClaim])

  return (
    <SectionCard
      title="出货台账"
      extra={(
        <span style={{ display: 'inline-flex', gap: 8 }}>
          {can('product:manage') && (
            <Button size="small" loading={sync.isPending} onClick={() => sync.mutate()}>立即同步</Button>
          )}
          <Button size="small" theme="borderless" icon={<IconSetting />} style={{ color: 'var(--crm-text-3)' }} onClick={() => { setSheetOpen(true); setLinkPage(1) }}>对照维护</Button>
        </span>
      )}
    >
      <div className="shipment-ledger">
      <div style={{ marginBottom: 12 }}>
        <Button
          theme="borderless" size="small"
          icon={showNotice ? <IconChevronUp /> : <IconChevronDown />}
          onClick={() => setShowNotice(!showNotice)}
          style={{ color: 'var(--crm-text-3)', padding: 0, height: 22 }}
        >
          口径与同步说明
        </Button>
        {showNotice && (
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 4, lineHeight: '20px' }}>
            只抄业务单：线下批发店 / 供销Plus / 月结（业务用）标签；平台零售单不进 CRM。每天拉昨天出库并回看 7 天修正。当前未归属 {unattributed} 张{status.data?.enabled ? '' : '（定时同步未开启）'}。
          </div>
        )}
      </div>
      <Tabs
        type="line" activeKey={tab} onChange={(k) => { setTab(k); setLinkPage(1) }}
      >
        <Tabs.TabPane tab="台账" itemKey="ledger">
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12 }}>
            {[
              { key: 'all', label: '全部' },
              { key: 'verified', label: AMOUNT_LABEL.verified.text },
              { key: 'no_price', label: AMOUNT_LABEL.no_price.text },
              { key: 'pending', label: AMOUNT_LABEL.pending.text },
              { key: 'anomaly', label: AMOUNT_LABEL.anomaly.text },
            ].map((c) => {
              const active = keyword ? c.key === 'all' : ledgerStatus === c.key
              const n = c.key === 'all'
                ? Object.values(amountCounts).reduce((a, b) => a + b, 0)
                : (amountCounts[c.key] ?? 0)
              return (
                <Button
                  key={c.key} size="small"
                  theme={active ? 'light' : 'borderless'}
                  type={active ? 'primary' : 'tertiary'}
                  style={active ? undefined : { color: 'var(--crm-text-2)' }}
                  onClick={() => { setLedgerStatus(c.key); setPage(1) }}
                >{c.label}{typeof n === 'number' ? ` ${n}` : ''}</Button>
              )
            })}
            {keyword && (
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)', alignSelf: 'center' }}>搜索中：跨全部状态找单</span>
            )}
          </div>
          <div className="filter-row">
            <DatePicker
              type="dateRange"
              style={{ width: 260 }}
              value={range ?? undefined}
              onChange={(_, dateString) => {
                const arr = dateString as string[]
                setRange(arr && arr[0] && arr[1] ? [arr[0], arr[1]] : null)
                setPage(1)
              }}
            />
            <Input
              placeholder="单号 / 买家 / 店铺 / 业务员" className="filter-grow"
              value={keywordInput} onChange={setKeywordInput}
              onEnterPress={() => { setKeyword(keywordInput.trim()); setPage(1) }}
            />
            <Button type="primary" theme="light" onClick={() => { setKeyword(keywordInput.trim()); setPage(1) }}>查询</Button>
            <Button
              theme="borderless" size="small" style={{ color: 'var(--crm-text-3)' }}
              onClick={() => {
                setRange(null); setKeyword(''); setKeywordInput('')
                setAttribution(undefined); setShopFilter(undefined); setTypeFilter(undefined)
                setLedgerStatus('all'); setShowVoided(false); setPage(1)
              }}
            >重置</Button>
            <Button
              theme="borderless" size="small" style={{ color: 'var(--crm-text-3)' }}
              onClick={() => {
                void exportShipments({
                  date_from: range?.[0], date_to: range?.[1],
                  attribution, amount_status: effectiveStatus, keyword: keyword || undefined,
                  shop_id: shopFilter, order_type: typeFilter,
                  exclude_voided: !showVoided,
                })
              }}
            >导出</Button>
          </div>
          <div className="filter-row">
            <Select
              placeholder="店铺" style={{ width: 200 }} showClear filter
              value={shopFilter}
              onChange={(v) => { setShopFilter(v as string | undefined); setPage(1) }}
              optionList={(facets.data?.shops ?? []).map((s) => ({
                label: `${s.shop_name || s.shop_id}（${s.count}）`, value: s.shop_id,
              }))}
            />
            <Select
              placeholder="单据类型" style={{ width: 160 }} showClear
              value={typeFilter}
              onChange={(v) => { setTypeFilter(v as string | undefined); setPage(1) }}
              optionList={(facets.data?.order_types ?? []).map((t) => ({
                label: `${t.value}（${t.count}）`, value: t.value,
              }))}
            />
            <Select
              placeholder="归属" style={{ width: 160 }} showClear
              value={attribution}
              onChange={(v) => { setAttribution(v as string | undefined); setPage(1) }}
              optionList={[
                { label: '未归属', value: 'unattributed' },
                { label: '自动归属', value: 'auto' },
                { label: '人工认领', value: 'claimed' },
              ]}
            />
            <span className="filter-voided">
              <Switch size="small" checked={showVoided} onChange={(v) => { setShowVoided(v); setPage(1) }} />
              含作废
              {!showVoided && (status.data?.voided ?? 0) > 0 && (
                <span className="filter-voided-hint">已排除作废 {status.data?.voided} 张</span>
              )}
            </span>
          </div>
          {query.isError ? (
            <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
          ) : query.isLoading ? (
            <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在读取出库台账…</div>
          ) : (
            <>
              <Table
                rowKey="id" columns={columns} dataSource={rows} pagination={false}
                scroll={{ x: 1590 }} size="small" className="ledger-table"
                empty="没有符合条件的出库单"
              />
              <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
                <AppPagination page={page} pageSize={pageSize} total={query.data?.total ?? 0}
                  onPageChange={setPage}
                  onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
              </div>
            </>
          )}
        </Tabs.TabPane>
        <Tabs.TabPane tab="订单核账" itemKey="reconcile">
          <div className="filter-row">
            <DatePicker
              type="dateRange" style={{ width: 300 }} value={recRange ?? undefined}
              onChange={(_, ds) => { const a = ds as string[]; setRecRange(a && a[0] && a[1] ? [a[0], a[1]] : null) }}
            />
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
              <Switch size="small" checked={recShowUnlinked} onChange={(v) => setRecShowUnlinked(v)} />
              含未接号
            </span>
            <Tooltip content="货款取 CRM 订单总额、一单只算一次；出货额按批加总；差额＝出货－货款。">
              <IconInfoCircle style={{ color: 'var(--crm-text-3)', fontSize: 16 }} />
            </Tooltip>
          </div>
          {!recShowUnlinked && recUnlinked > 0 && (
            <div style={{ marginBottom: 12 }}>
              <Banner
                type="info" closeIcon={null}
                description={`另有 ${recUnlinked} 组未接号出库（${recUnlinkedBatches} 张单）不进核账表：去「台账」认领或接号后自动进表；打开「含未接号」可查看全部。`}
              />
            </div>
          )}
          {recQuery.isError ? (
            <Button onClick={() => void recQuery.refetch()}>读取失败，点击重试</Button>
          ) : recQuery.isLoading ? (
            <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在按订单核账…</div>
          ) : (
            <Table<ReconcileRow>
              rowKey={(r) => (r ? (r.crm_order_id !== null ? `crm-${r.crm_order_id}` : `jst-${r.shop_id}-${r.jst_o_id}`) : '')}
              size="small" pagination={{ pageSize: 50, showTotal: true }}
              dataSource={recRows}
              empty={recShowUnlinked ? '窗口内没有非作废出库单' : '窗口内没有已接号的出库——打开「含未接号」查看待认领部分'}
              columns={[
                { title: '订单', width: 160, render: (_: unknown, r: ReconcileRow) => (r.crm_order_id !== null && r.crm_order_no ? <Link to={`/orders/${r.crm_order_id}`}>{r.crm_order_no}</Link> : <span title={`聚水潭 o_id ${r.jst_o_id ?? '—'}`}>JST {r.jst_o_id ?? '—'}</span>) },
                { title: '客户', dataIndex: 'customer_name', width: 120, ellipsis: true, render: (v: string | null) => v || '—' },
                { title: '批次', dataIndex: 'batch_count', width: 60, align: 'right' as const, render: (v: number, r: ReconcileRow) => <span title={r.io_ids.join('、')}>{v} 批</span> },
                { dataIndex: 'goods_amount', width: 110, align: 'right' as const, title: numTitle('出货额（A）'), render: (v: string) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                { dataIndex: 'order_amount', width: 110, align: 'right' as const, title: numTitle('货款（只算一次）'), render: (v: string | null, r: ReconcileRow) => (v !== null ? numCell(formatMoney(toTwoDecimals(v), 'CNY')) : <span title={r.amount_note ?? undefined}><Tag color="orange" size="small">待核</Tag></span>) },
                { title: numTitle('差额'), width: 90, align: 'right' as const, render: (_: unknown, r: ReconcileRow) => {
                  if (r.order_amount === null) return <span style={{ color: 'var(--crm-text-3)' }}>—</span>
                  const d = Math.round((Number(r.goods_amount) - Number(r.order_amount)) * 100) / 100
                  if (Math.abs(d) < 0.005) return <Tag color="green" size="small">平</Tag>
                  return <span style={{ color: 'var(--semi-color-warning)' }}>{numCell(formatMoney(toTwoDecimals(String(d)), 'CNY'))}</span>
                } },
              ]}
            />
          )}
        </Tabs.TabPane>
      </Tabs>

      <SideSheet
        title="对照维护"
        width={760}
        visible={sheetOpen}
        onCancel={() => setSheetOpen(false)}
      >
        <Tabs type="line" activeKey={sheetTab} onChange={(k) => { setSheetTab(k); setLinkPage(1) }}>
        <Tabs.TabPane tab="买家对照" itemKey="buyers">
          <div style={{ marginBottom: 12 }}>
            <Button size="small" disabled={!canClaim} onClick={() => {
              setLinkModal('buyer'); setLinkForm({ shop_id: '', buyer_id: '', drp_co_id: '', name: '' }); setLinkCustomer(null)
            }}>新增对照</Button>
            <span style={{ marginLeft: 12, fontSize: 12, color: 'var(--crm-text-3)' }}>
              认领一次后自动建立；这里也可手工补。对照生效后同店铺同买家的出货自动挂该客户。
            </span>
          </div>
          <Table
            rowKey="id" size="small" pagination={false}
            dataSource={buyerLinks.data?.items ?? []}
            empty="还没有买家对照"
            columns={[
              { title: '店铺 ID', dataIndex: 'shop_id', width: 100 },
              { title: '买家 ID', dataIndex: 'buyer_id', width: 120 },
              { title: '买家名', dataIndex: 'buyer_name', render: (v: string | null) => v || '—' },
              { title: '客户 ID', dataIndex: 'customer_id', width: 100 },
              { title: '确认时间', dataIndex: 'confirmed_at', width: 160, render: (v: string | null) => (v ? formatBeijingTime(v) : '—') },
            ]}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
            <AppPagination page={linkPage} pageSize={linkPageSize} total={buyerLinks.data?.total ?? 0}
              onPageChange={setLinkPage} onPageSizeChange={(size) => { setLinkPageSize(size); setLinkPage(1) }} />
          </div>
        </Tabs.TabPane>
        <Tabs.TabPane tab="分销商对照" itemKey="drp">
          <div style={{ marginBottom: 12 }}>
            <Button size="small" disabled={!canClaim} onClick={() => {
              setLinkModal('drp'); setLinkForm({ shop_id: '', buyer_id: '', drp_co_id: '', name: '' }); setLinkCustomer(null)
            }}>新增对照</Button>
            <span style={{ marginLeft: 12, fontSize: 12, color: 'var(--crm-text-3)' }}>
              供销单按分销商公司 ID 挂客户；确认后同分销商的出货自动归属。
            </span>
          </div>
          <Table
            rowKey="id" size="small" pagination={false}
            dataSource={drpLinks.data?.items ?? []}
            empty="还没有分销商对照"
            columns={[
              { title: '分销商 ID', dataIndex: 'drp_co_id', width: 120 },
              { title: '分销商名', dataIndex: 'drp_name', render: (v: string | null) => v || '—' },
              { title: '客户 ID', dataIndex: 'customer_id', width: 100 },
              { title: '确认时间', dataIndex: 'confirmed_at', width: 160, render: (v: string | null) => (v ? formatBeijingTime(v) : '—') },
            ]}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
            <AppPagination page={linkPage} pageSize={linkPageSize} total={drpLinks.data?.total ?? 0}
              onPageChange={setLinkPage} onPageSizeChange={(size) => { setLinkPageSize(size); setLinkPage(1) }} />
          </div>
        </Tabs.TabPane>
        <Tabs.TabPane tab="业务员映射" itemKey="sales">
          <p style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 0 }}>
            聚水潭单上人名 → CRM 员工。同步认亲成功自动登记；认不出的名字排在前面等指认，指一次后同名历史单回填、往后新单直接按字典归人。人工指过的不被自动改判。
          </p>
          <Table
            rowKey="id" size="small" pagination={false}
            dataSource={salesLinks.data?.items ?? []}
            empty="还没有映射记录，跑一轮同步后自动登记"
            columns={[
              { title: '聚水潭单上人名', dataIndex: 'jst_name', width: 200 },
              {
                title: 'CRM 员工', dataIndex: 'user_name', width: 160,
                render: (v: string | null) => v
                  ? <span>{v}</span>
                  : <Tag color="orange" size="small">待指认</Tag>,
              },
              {
                title: '来源', dataIndex: 'source', width: 100,
                render: (v: string) => <Tag size="small" color={v === 'manual' ? 'blue' : 'green'}>{v === 'manual' ? '人工指认' : '自动认亲'}</Tag>,
              },
              { title: '确认时间', dataIndex: 'confirmed_at', width: 160, render: (v: string | null) => (v ? formatBeijingTime(v) : '—') },
              {
                title: '操作', width: 90,
                render: (_: unknown, r: SalesLink) => canClaim
                  ? <Button theme="borderless" size="small" onClick={() => { setSalesTarget(r); setSalesUser(r.user_id ?? null) }}>{r.user_id ? '改指' : '指认'}</Button>
                  : null,
              },
            ]}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
            <AppPagination page={linkPage} pageSize={linkPageSize} total={salesLinks.data?.total ?? 0}
              onPageChange={setLinkPage} onPageSizeChange={(size) => { setLinkPageSize(size); setLinkPage(1) }} />
          </div>
        </Tabs.TabPane>
        </Tabs>
      </SideSheet>

      <Modal
        title={`出库单详情 ${detail.data?.io_id ?? ''}`}
        visible={detailId != null}
        footer={null}
        width={860}
        onCancel={() => setDetailId(null)}
      >
        {detail.isLoading ? <Spin /> : detail.data ? (
          <div style={{ display: 'grid', gap: 12 }}>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, fontSize: 13 }}>
              <div>店铺：{detail.data.shop_name || '—'}</div>
              <div>出库日期：{detail.data.io_date ? formatBeijingTime(detail.data.io_date) : '—'}</div>
              <div>单据状态：{STATUS_LABEL[detail.data.status] ?? detail.data.status}</div>
              <div>业务员（单上）：{detail.data.sales_staff_name || '—'}</div>
              <div>录单人：{detail.data.creator_name || '—'}</div>
              <div>客户：{detail.data.customer_name || '未归属'}</div>
              <div>应付：{detail.data.pay_amount === null || detail.data.pay_amount === undefined ? '—' : formatMoney(toTwoDecimals(detail.data.pay_amount), 'CNY')}</div>
              <div>运费：{detail.data.freight === null || detail.data.freight === undefined ? '—' : formatMoney(toTwoDecimals(detail.data.freight), 'CNY')}</div>
              <div>优惠：{detail.data.free_amount === null || detail.data.free_amount === undefined ? '—' : formatMoney(toTwoDecimals(detail.data.free_amount), 'CNY')}</div>
            </div>
            {(detail.data.amount_issues ?? []).length > 0 && (
              <Banner type="warning" closeIcon={null} description={detail.data.amount_issues!.join('；')} />
            )}
            <Table
              rowKey="ioi_id" size="small" pagination={false}
              dataSource={detail.data.items ?? []}
              columns={[
                { title: 'SKU', dataIndex: 'sku_id', width: 140 },
                { title: '名称', dataIndex: 'name' },
                { title: '数量', dataIndex: 'qty', width: 90 },
                { title: '单价', dataIndex: 'sale_price', width: 90 },
                { title: '原价', dataIndex: 'original_price', width: 90,
                  render: (v: string | null) => v == null ? '—' : numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                { title: '当时报价', dataIndex: 'reference_price', width: 96,
                  render: (v: string | null) => v == null ? '—' : numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                { title: '差额', width: 84, align: 'right' as const,
                  render: (_: unknown, r: ShipmentItem) => {
                    if (r.reference_price == null || r.sale_price == null) return '—'
                    const diff = Number(r.sale_price) - Number(r.reference_price)
                    return `${diff > 0 ? '+' : ''}${diff.toFixed(2)}`
                  } },
                { title: '明细金额', dataIndex: 'sale_amount', width: 100 },
                { title: '操作', width: 62,
                  render: (_: unknown, r: ShipmentItem) => can('price:manage')
                    ? <a onClick={() => { setPriceEdit(r); setNewPrice(r.sale_price ?? ''); setPriceReason('') }}>改价</a>
                    : '—' },
                {
                  title: '单价×数量', dataIndex: 'line_ok', width: 100,
                  render: (v: boolean | null) => v == null
                    ? <Tag size="small" color="orange">缺输入</Tag>
                    : v ? <Tag size="small" color="green">平</Tag> : <Tag size="small" color="red">不平</Tag>,
                },
              ]}
            />
          </div>
        ) : <Button onClick={() => void detail.refetch()}>读取失败，点击重试</Button>}
      </Modal>
      <Modal title="改单价" visible={priceEdit != null} okText="确认改价"
        okButtonProps={{ disabled: !newPrice.trim() || !priceReason.trim() }}
        confirmLoading={priceMutation.isPending}
        onOk={() => priceMutation.mutate()}
        onCancel={() => { setPriceEdit(null); setNewPrice(''); setPriceReason('') }}>
        <div style={{ display: 'grid', gap: 10 }}>
          <div style={{ fontSize: 13 }}>
            SKU：{priceEdit?.sku_id ?? '—'}　原价：{priceEdit?.original_price ?? '—'}　当前：{priceEdit?.sale_price ?? '—'}
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>新单价</div>
            <Input value={newPrice} onChange={setNewPrice} placeholder="例如 38.00" />
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>改价原因（必填，会留痕）</div>
            <Input value={priceReason} onChange={setPriceReason} placeholder="例如：录入时小数点错位，按报价修正" />
          </div>
          {(priceEdit?.price_changes ?? []).length > 0 && (
            <div style={{ fontSize: 12, maxHeight: 120, overflowY: 'auto', color: 'var(--semi-color-text-2)' }}>
              <div style={{ marginBottom: 4 }}>这行改过 {priceEdit!.price_changes!.length} 次：</div>
              {priceEdit!.price_changes!.map((c, idx) => (
                <div key={idx}>{c.changed_at?.slice(0, 19) ?? '—'} · {c.changed_by} · {c.old_price ?? '—'} → {c.new_price} · {c.reason}</div>
              ))}
            </div>
          )}
        </div>
      </Modal>

      <Modal
        title={`认领出库单 ${claimTarget?.io_id ?? ''}`}
        visible={claimTarget != null}
        okText="确认认领"
        confirmLoading={claim.isPending}
        okButtonProps={{ disabled: claimCustomer == null }}
        onOk={() => { if (claimCustomer != null) claim.mutate() }}
        onCancel={() => setClaimTarget(null)}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <Banner type="info" closeIcon={null} description="第一次由负责该店的业务员确认客户；确认后同买家前后出货自动挂该客户。客户档案里没有这家，就在下面当场建档。" />
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>挂到客户</div>
            <CustomerSelect value={claimCustomer} onChange={setClaimCustomer} />
            {can('customer:create') && !claimNewOpen && (
              <Button
                theme="borderless" type="primary" size="small"
                style={{ paddingLeft: 0, marginTop: 2, height: 24 }}
                onClick={() => setClaimNewOpen(true)}
              >
                没有这家客户？当场建档
              </Button>
            )}
            {claimNewOpen && (
              <div className="claim-new-customer">
                <div className="claim-new-customer-title">新建客户，建完自动挂到这张单</div>
                <Input
                  value={claimNew.name} placeholder="客户名称（必填）"
                  onChange={(v) => setClaimNew({ ...claimNew, name: v })}
                />
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                  <Select
                    value={claimNew.type}
                    onChange={(v) => setClaimNew({ ...claimNew, type: (typeof v === 'string' ? v : '企业') as '企业' | '个人' })}
                    optionList={[{ label: '企业', value: '企业' }, { label: '个人', value: '个人' }]}
                  />
                  <Input
                    value={claimNew.phone} placeholder="电话（可选）"
                    onChange={(v) => setClaimNew({ ...claimNew, phone: v })}
                  />
                </div>
                <Input
                  value={claimNew.remark} placeholder="备注（可选，比如店铺/买家名）"
                  onChange={(v) => setClaimNew({ ...claimNew, remark: v })}
                />
                <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
                  <Button size="small" onClick={() => setClaimNewOpen(false)}>取消</Button>
                  <Button
                    size="small" theme="light" type="primary"
                    loading={createClaimCustomer.isPending}
                    disabled={!claimNew.name.trim()}
                    onClick={() => createClaimCustomer.mutate()}
                  >
                    建档并选中
                  </Button>
                </div>
              </div>
            )}
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>业务员（可选，单上没写时才需要定）</div>
            <Select
              showClear filter style={{ width: '100%' }} placeholder="选择业务员"
              value={claimOwner ?? undefined}
              onChange={(v) => setClaimOwner(typeof v === 'number' ? v : null)}
              optionList={(users.data?.items ?? []).map((u) => ({ label: u.name || u.username, value: u.id }))}
            />
          </div>
        </div>
      </Modal>

      <Modal
        title={linkModal === 'buyer' ? '新增买家对照' : '新增分销商对照'}
        visible={linkModal != null}
        okText="保存"
        confirmLoading={saveLink.isPending}
        okButtonProps={{
          disabled: linkCustomer == null
            || (linkModal === 'buyer' ? !linkForm.shop_id.trim() || !linkForm.buyer_id.trim() : !linkForm.drp_co_id.trim()),
        }}
        onOk={() => { if (linkCustomer != null) saveLink.mutate() }}
        onCancel={() => setLinkModal(null)}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          {linkModal === 'buyer' ? (
            <>
              <div>
                <div style={{ marginBottom: 6, fontSize: 13 }}>店铺 ID</div>
                <Input value={linkForm.shop_id} onChange={(v) => setLinkForm({ ...linkForm, shop_id: v })} />
              </div>
              <div>
                <div style={{ marginBottom: 6, fontSize: 13 }}>买家 ID</div>
                <Input value={linkForm.buyer_id} onChange={(v) => setLinkForm({ ...linkForm, buyer_id: v })} />
              </div>
            </>
          ) : (
            <div>
              <div style={{ marginBottom: 6, fontSize: 13 }}>分销商公司 ID</div>
              <Input value={linkForm.drp_co_id} onChange={(v) => setLinkForm({ ...linkForm, drp_co_id: v })} />
            </div>
          )}
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>名称（备注用，可选）</div>
            <Input value={linkForm.name} onChange={(v) => setLinkForm({ ...linkForm, name: v })} />
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>挂到客户</div>
            <CustomerSelect value={linkCustomer} onChange={setLinkCustomer} />
          </div>
        </div>
      </Modal>

      <Modal
        title={`指认业务员：${salesTarget?.jst_name ?? ''}`}
        visible={salesTarget != null}
        okText="确认指认"
        confirmLoading={saveSales.isPending}
        okButtonProps={{ disabled: salesUser == null }}
        onOk={() => { if (salesUser != null) saveSales.mutate() }}
        onCancel={() => setSalesTarget(null)}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <Banner type="info" closeIcon={null} description="聚水潭和天初 OA 是同一批成员，按真实姓名选即可；指认后同名历史单的业务员一并回填。" />
          <Select
            showClear filter style={{ width: '100%' }} placeholder="选择 CRM 员工"
            value={salesUser ?? undefined}
            onChange={(v) => setSalesUser(typeof v === 'number' ? v : null)}
            optionList={(users.data?.items ?? []).map((u) => ({ label: u.name || u.username, value: u.id }))}
          />
        </div>
      </Modal>
      </div>
    </SectionCard>
  )
}