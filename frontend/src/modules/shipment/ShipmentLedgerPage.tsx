import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Banner, Button, DatePicker, Dropdown, Input, Modal, Pagination, Select, Spin, Switch, Table, Tabs, Tag, Toast, Tooltip,
} from '@douyinfe/semi-ui'
import { IconChevronDown, IconChevronUp, IconInfoCircle } from '@douyinfe/semi-icons'

import { listCustomers } from '../../shared/api/customer'
import {
  claimShipment, getShipment, listBuyerLinks, listDrpLinks, listSalesLinks, listShipments,
  saveBuyerLink, saveDrpLink, saveSalesLink, shipmentDailyBoard, shipmentOrderReconcile,
  shipmentSyncStatus, triggerShipmentSync,
  type BoardRow, type ReconcileRow, type SalesLink, type Shipment,
} from '../../shared/api/shipment'
import { listUsers } from '../../shared/api/system'
import { formatBeijingTime } from '../../shared/beijing-time'
import SectionCard from '../../shared/components/SectionCard'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import './shipment-ledger.css'

/** 金额/张数单元格：右对齐＋等宽数字。全站表格默认居中且带 !important，
    故用块级 span 的内联对齐压过单元格继承，保证小数点纵向对齐。 */
const numCell = (text: string) => (
  <span style={{ display: 'block', textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>{text}</span>
)
const numTitle = (text: string) => (
  <span style={{ display: 'block', textAlign: 'right' }}>{text}</span>
)
/* 榜与看单子表共用同一套百分比列宽：两表容器同宽，列线逐条重合；
   不用像素宽＋横向滚动（窄屏会把操作列滚出屏外，父子表一滚就错开）。 */
const BOARD_GRID = ['20%', '15%', '24%', '28%', '13%']
const ellipsisCell = (text: string) => (
  <span title={text} style={{ display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{text}</span>
)

const ATTR_LABEL: Record<string, { text: string; color: 'green' | 'blue' | 'orange' }> = {
  auto: { text: '自动归属', color: 'green' },
  claimed: { text: '人工认领', color: 'blue' },
  unattributed: { text: '未归属', color: 'orange' },
}
const AMOUNT_LABEL: Record<string, { text: string; color: 'green' | 'orange' | 'red' | 'grey' }> = {
  verified: { text: '金额已核', color: 'green' },
  pending: { text: '待核', color: 'orange' },
  anomaly: { text: '异常', color: 'red' },
  no_price: { text: '无', color: 'grey' },
}
const STATUS_LABEL: Record<string, string> = {
  Confirmed: '已确认', WaitConfirm: '待确认', Delete: '已作废',
  Cancelled: '已取消', OuterConfirming: '外部确认中', Archive: '已归档',
}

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
  const queryClient = useQueryClient()
  const [tab, setTab] = useState('ledger')
  // 口径说明默认收起：点小三角展开，不再铺一大块浅蓝横幅
  const [showNotice, setShowNotice] = useState(false)
  // 次要筛选（归属/金额关）收进「更多筛选」，主行只留日期+关键词+查询
  const [showMoreFilters, setShowMoreFilters] = useState(false)
  // ---- 每日出货榜（A 出货额）与订单核账（货款只算一次），2026-12-09 主人拍板 ----
  const [boardDate, setBoardDate] = useState<string>(() =>
    new Date(Date.now() + 8 * 3600_000 - 86400_000).toISOString().slice(0, 10))
  const boardQuery = useQuery({
    queryKey: ['shipment-board', boardDate],
    queryFn: () => shipmentDailyBoard(boardDate),
    enabled: tab === 'board',
  })
  const [drillOwner, setDrillOwner] = useState<number | 'unattributed' | null>(null)
  const drillQuery = useQuery({
    queryKey: ['shipment-board-drill', boardDate, drillOwner],
    queryFn: () => listShipments({
      date_from: boardDate, date_to: boardDate, page: 1, page_size: 100,
      exclude_voided: true,
      sales_owner_id: typeof drillOwner === 'number' ? drillOwner : undefined,
      attribution: drillOwner === 'unattributed' ? 'unattributed' : undefined,
    }),
    enabled: tab === 'board' && drillOwner !== null,
  })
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
  const [range, setRange] = useState<[string, string] | null>(null)
  const [attribution, setAttribution] = useState<string | undefined>(undefined)
  const [amountStatus, setAmountStatus] = useState<string | undefined>(undefined)
  const [keyword, setKeyword] = useState('')
  const [keywordInput, setKeywordInput] = useState('')
  const [detailId, setDetailId] = useState<number | null>(null)
  const [claimTarget, setClaimTarget] = useState<Shipment | null>(null)
  const [claimCustomer, setClaimCustomer] = useState<number | null>(null)
  const [claimOwner, setClaimOwner] = useState<number | null>(null)
  const [linkModal, setLinkModal] = useState<'buyer' | 'drp' | null>(null)
  const [linkForm, setLinkForm] = useState({ shop_id: '', buyer_id: '', drp_co_id: '', name: '' })
  const [linkCustomer, setLinkCustomer] = useState<number | null>(null)
  const [linkPage, setLinkPage] = useState(1)
  const [salesTarget, setSalesTarget] = useState<SalesLink | null>(null)
  const [salesUser, setSalesUser] = useState<number | null>(null)

  const query = useQuery({
    queryKey: ['shipments', page, range, attribution, amountStatus, keyword],
    queryFn: () => listShipments({
      page, page_size: 20,
      date_from: range?.[0], date_to: range?.[1],
      attribution, amount_status: amountStatus, keyword: keyword || undefined,
    }),
    enabled: tab === 'ledger',
  })
  const status = useQuery({ queryKey: ['shipment-sync-status'], queryFn: shipmentSyncStatus })
  const detail = useQuery({
    queryKey: ['shipment-detail', detailId],
    queryFn: () => getShipment(detailId as number),
    enabled: detailId != null,
  })
  const users = useQuery({
    queryKey: ['shipment-owner-options'],
    queryFn: () => listUsers({ page: 1, page_size: 200, status: 'active' }),
    enabled: claimTarget != null || salesTarget != null || tab === 'sales',
  })
  const salesLinks = useQuery({
    queryKey: ['shipment-sales-links', linkPage],
    queryFn: () => listSalesLinks({ page: linkPage, page_size: 20 }),
    enabled: tab === 'sales',
  })
  const buyerLinks = useQuery({
    queryKey: ['shipment-buyer-links', linkPage],
    queryFn: () => listBuyerLinks({ page: linkPage, page_size: 20 }),
    enabled: tab === 'buyers',
  })
  const drpLinks = useQuery({
    queryKey: ['shipment-drp-links', linkPage],
    queryFn: () => listDrpLinks({ page: linkPage, page_size: 20 }),
    enabled: tab === 'drp',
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
  const counts = (status.data?.counts ?? {}) as Record<string, Record<string, number>>
  const unattributed = counts.attribution?.unattributed ?? 0
  const canClaim = can('customer:update') || can('customer:assign')

  const columns = useMemo(() => [
    { title: '出库单号', dataIndex: 'io_id', width: 110 },
    {
      title: '出库日期', dataIndex: 'io_date', width: 150,
      render: (v: string | null) => (v ? formatBeijingTime(v) : '—'),
    },
    { title: '店铺', dataIndex: 'shop_name', width: 150, render: (v: string | null) => v || '—' },
    {
      title: '买家 / 分销商', width: 160,
      render: (_: unknown, r: Shipment) => r.shop_buyer_id || r.receiver_name || r.drp_co_id_from || r.buyer_id || '—',
    },
    {
      title: '业务员', width: 120,
      render: (_: unknown, r: Shipment) => r.sales_name || r.sales_staff_name || '—',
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
            }}>认领</Button>
          )}
        </span>
      ),
    },
  ], [canClaim])

  return (
    <SectionCard
      title="出货台账"
      extra={can('product:manage') ? (
        <Button size="small" loading={sync.isPending} onClick={() => sync.mutate()}>立即同步</Button>
      ) : undefined}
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
        tabBarExtraContent={(
          <Dropdown
            trigger="click" position="bottomRight"
            render={(
              <Dropdown.Menu>
                <Dropdown.Item onClick={() => { setTab('buyers'); setLinkPage(1) }}>买家对照</Dropdown.Item>
                <Dropdown.Item onClick={() => { setTab('drp'); setLinkPage(1) }}>分销商对照</Dropdown.Item>
                <Dropdown.Item onClick={() => { setTab('sales'); setLinkPage(1) }}>业务员映射</Dropdown.Item>
              </Dropdown.Menu>
            )}
          >
            <Button size="small" theme="borderless" icon={<IconChevronDown />} style={{ color: 'var(--crm-text-3)' }}>对照维护</Button>
          </Dropdown>
        )}
      >
        <Tabs.TabPane tab="台账" itemKey="ledger">
          <div className="filter-row">
            <DatePicker
              type="dateRange"
              style={{ width: 260 }}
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
              theme="borderless" size="small"
              icon={showMoreFilters ? <IconChevronUp /> : <IconChevronDown />}
              style={{ color: 'var(--crm-text-3)' }}
              onClick={() => setShowMoreFilters(!showMoreFilters)}
            >
              更多筛选
            </Button>
          </div>
          {showMoreFilters && (
            <div className="filter-row">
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
              <Select
                placeholder="金额关" style={{ width: 160 }} showClear
                value={amountStatus}
                onChange={(v) => { setAmountStatus(v as string | undefined); setPage(1) }}
                optionList={[
                  { label: '金额已核', value: 'verified' },
                  { label: '待核', value: 'pending' },
                  { label: '异常', value: 'anomaly' },
                  { label: '无', value: 'no_price' },
                ]}
              />
            </div>
          )}
          {query.isError ? (
            <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
          ) : query.isLoading ? (
            <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在读取出库台账…</div>
          ) : (
            <>
              <Table
                rowKey="id" columns={columns} dataSource={rows} pagination={false}
                scroll={{ x: 1400 }} size="small" className="ledger-table"
                empty="没有符合条件的出库单"
              />
              <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
                <Pagination
                  currentPage={page} pageSize={20} total={query.data?.total ?? 0}
                  onPageChange={setPage}
                />
              </div>
            </>
          )}
        </Tabs.TabPane>
        <Tabs.TabPane tab="每日出货榜" itemKey="board">
          <div className="filter-row">
            <DatePicker
              type="date" style={{ width: 160 }} value={boardDate}
              onChange={(_, ds) => { if (typeof ds === 'string' && ds) { setBoardDate(ds); setDrillOwner(null) } }}
            />
            <Tooltip content="口径 A：当天非作废出库单明细货值加总，只算金额已核；待核/异常/无张数单列、金额不进合计；无＝聚水潭源单未带金额（正常态，不是漏填、无需补价）；未归属桶排最后。">
              <IconInfoCircle style={{ color: 'var(--crm-text-3)', fontSize: 16 }} />
            </Tooltip>
            {boardQuery.data && (
              <span style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>
                当日合计 <b style={{ color: 'var(--crm-text-1)', fontVariantNumeric: 'tabular-nums' }}>{formatMoney(toTwoDecimals(boardQuery.data.total_goods_amount), 'CNY')}</b> ／ {boardQuery.data.shipment_count} 张
              </span>
            )}
          </div>
          {boardQuery.isError ? (
            <Button onClick={() => void boardQuery.refetch()}>读取失败，点击重试</Button>
          ) : boardQuery.isLoading ? (
            <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在汇总当日出货…</div>
          ) : (
            <Table<BoardRow>
              rowKey={(r) => (r ? (r.sales_owner_id === null ? 'unattributed' : String(r.sales_owner_id)) : '')}
              size="small" pagination={false} className="board-table"
              expandIcon={() => <span />}
              dataSource={boardQuery.data?.items ?? []}
              empty="当天没有非作废出库单"
              expandedRowKeys={drillOwner === null ? [] : [drillOwner === 'unattributed' ? 'unattributed' : String(drillOwner)]}
              onExpandedRowsChange={(keys) => {
                const first = (keys ?? [])[0]
                const k = typeof first === 'string' || typeof first === 'number' ? String(first) : undefined
                setDrillOwner(k === undefined ? null : k === 'unattributed' ? 'unattributed' : Number(k))
              }}
              expandedRowRender={() => (
                drillQuery.isLoading ? <div style={{ padding: 12 }}><Spin />正在读取当日单据…</div> : (
                  <Table<Shipment>
                    rowKey="id" size="small" pagination={false} className="drill-table"
                    dataSource={drillQuery.data?.items ?? []}
                    empty="当天没有单据"
                    columns={[
                      { title: '出库单号', dataIndex: 'io_id', width: BOARD_GRID[0] },
                      { title: '客户', dataIndex: 'customer_name', width: BOARD_GRID[1], render: (v: string | null) => ellipsisCell(v || '—') },
                      { dataIndex: 'pay_amount', width: BOARD_GRID[2], align: 'right' as const, title: numTitle('应付金额'), render: (v: string | null) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                      { title: '金额关', dataIndex: 'amount_status', width: BOARD_GRID[3], render: (v: string) => { const m = AMOUNT_LABEL[v]; return m ? <Tag color={m.color} size="small">{m.text}</Tag> : v } },
                      { title: '订单', dataIndex: 'crm_order_no', width: BOARD_GRID[4], render: (v: string | null, rec: Shipment) => (v && rec.crm_order_id ? <Link to={`/orders/${rec.crm_order_id}`} title={v}>{ellipsisCell(v)}</Link> : '—') },
                    ]}
                  />
                )
              )}
              columns={[
                { title: '业务员', dataIndex: 'sales_name', width: BOARD_GRID[0], render: (v: string | null, r: BoardRow) => (r.sales_owner_id === null ? <Tag color="orange" size="small">未归属</Tag> : (v || `#${r.sales_owner_id}`)) },
                { title: '出库张数', dataIndex: 'shipment_count', width: BOARD_GRID[1], align: 'right' as const, render: (v: number) => numCell(String(v)) },
                { dataIndex: 'goods_amount', width: BOARD_GRID[2], align: 'right' as const, title: numTitle('出货额（已核）'), render: (v: string) => numCell(formatMoney(toTwoDecimals(v), 'CNY')) },
                { title: '待核 / 异常 / 无', width: BOARD_GRID[3], render: (_: unknown, r: BoardRow) => (
                  <span style={{ display: 'inline-flex', gap: 6 }}>
                    {r.pending_count > 0 && <Tag color="orange" size="small">待核 {r.pending_count}</Tag>}
                    {r.anomaly_count > 0 && <Tag color="red" size="small">异常 {r.anomaly_count}</Tag>}
                    {r.no_price_count > 0 && <Tag color="grey" size="small">无 {r.no_price_count}</Tag>}
                    {r.pending_count === 0 && r.anomaly_count === 0 && r.no_price_count === 0 && <span style={{ color: 'var(--crm-text-3)' }}>—</span>}
                  </span>
                ) },
                { title: '', width: BOARD_GRID[4], render: (_: unknown, r: BoardRow) => (
                  <Button size="small" theme="light" type="primary" onClick={(event) => {
                    // 阻断冒泡：看单/收起只走按钮自身逻辑，不触发任何行级点击行为
                    event.stopPropagation()
                    const key = r.sales_owner_id === null ? 'unattributed' : r.sales_owner_id
                    setDrillOwner(drillOwner === key ? null : key)
                  }}>{drillOwner === (r.sales_owner_id === null ? 'unattributed' : r.sales_owner_id) ? '收起' : '看单'}</Button>
                ) },
              ]}
            />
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
        {tab === 'buyers' && (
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
            <Pagination currentPage={linkPage} pageSize={20} total={buyerLinks.data?.total ?? 0} onPageChange={setLinkPage} />
          </div>
        </Tabs.TabPane>
        )}
        {tab === 'drp' && (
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
            <Pagination currentPage={linkPage} pageSize={20} total={drpLinks.data?.total ?? 0} onPageChange={setLinkPage} />
          </div>
        </Tabs.TabPane>
        )}
        {tab === 'sales' && (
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
            <Pagination currentPage={linkPage} pageSize={20} total={salesLinks.data?.total ?? 0} onPageChange={setLinkPage} />
          </div>
        </Tabs.TabPane>
        )}
      </Tabs>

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
                { title: '明细金额', dataIndex: 'sale_amount', width: 100 },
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
          <Banner type="info" closeIcon={null} description="第一次由负责该店的业务员确认客户；确认后同买家前后出货自动挂该客户，没档案的先建档案再认领。" />
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>挂到客户</div>
            <CustomerSelect value={claimCustomer} onChange={setClaimCustomer} />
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