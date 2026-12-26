import { OrderReviews } from './OrderReviews'
import { SpecialOrders, useSpecialOrders } from './SpecialOrders'
import { ShipmentBoardCard, TeamOverview } from './SalesBoard'
import { PeriodFilter, usePeriod } from './PeriodFilter'
import { detailFields, downloadContribution } from './contributionCsv'
import { type ContributionDetailItem, getContributionDetail, type ContributionRow, getCustomerMargin, type MarginRow, type ReturnDifference, getDashboardTrend } from '../../shared/api/analytics'
import { customerLevelLabel } from '../../shared/customer-level'
import SurveyResultsPanel from '../satisfaction/SurveyResultsPanel'
import SalesPlanningPage from './SalesPlanningPage'
import { surveyLinkRoles } from '../satisfaction/api'
import { useAuthStore } from '../../shared/store/auth'
import { useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, DatePicker, Modal, Select, Table } from '@douyinfe/semi-ui'

import { formatBeijingDate } from '../../shared/beijing-time'
import { formatMoney } from '../../shared/components/money'
import PageHeader from '../../shared/components/PageHeader'
import KpiStrip, { type KpiItem } from '../../shared/components/KpiStrip'
import { ApiError } from '../../shared/api/client'
import HelpTip from '../../shared/components/HelpTip'
import EChart from '../../shared/components/charts/EChart'
import DonutLegend from '../../shared/components/charts/DonutLegend'
import {
  asMoney,
  compactMoney,
  donutChartOption,
  lineChartOption,
  plainNumber,
  type ValueFormat,
} from '../../shared/components/charts/options'
import {
  getCustomerStats,
  getFreightReport,
  getLeadStats,
  getPricingStats,
  getQuoteStats,
  type NameValue,
  type DashboardFreightRow,
  type FreightReportKind,
} from '../../shared/api/analytics'
import { usePermissions } from '../../shared/hooks/permissions'

/**
 * 一列一排的格子：同一行**等高**（grid 默认就是拉伸的），所以用几列由内容定，
 * 窄屏自动掉成一列。整页的排版都靠它，别各写各的 grid。
 */
function Row({ columns = 4, children }: { columns?: 1 | 2 | 3 | 4; children: ReactNode }) {
  // 列数由 CSS 类按断点控制（见 index.css 的 .row-*）：用 auto-fit 会在某个宽度
  // 把最后一张卡挤到下一行、自成一行，那一张就不跟别人等高了。
  return <div className={`row-${columns}`}>{children}</div>
}

interface AnalyticsRead {
  isError: boolean
  isPending: boolean
  isFetching: boolean
  error: unknown
  refetch: () => Promise<unknown>
}

function readIssue(query?: AnalyticsRead): ReactNode {
  if (query?.isError) {
    if (query.error instanceof ApiError && query.error.status === 403) {
      return <span role="status">没有权限查看这项数据</span>
    }
    return <span role="status">数据加载失败 <Button size="small" theme="borderless"
      loading={query.isFetching} onClick={() => void query.refetch()}>重试</Button></span>
  }
  return query?.isPending ? <span role="status">正在读取数据…</span> : null
}

function AnalyticsKpis({ items, ...props }: Omit<Parameters<typeof KpiStrip>[0], 'items'> & {
  items: (KpiItem & { query: AnalyticsRead })[]
}) {
  return <KpiStrip {...props} items={items.map(({ query, ...item }) => {
    const issue = readIssue(query)
    return issue ? { ...item, value: '—', hint: issue } : item
  })} />
}

function ReportSection({ title, note, children, extra, id, query }: {
  title: string
  note?: string
  children: ReactNode
  extra?: ReactNode
  id?: string
  query?: AnalyticsRead
}) {
  return (
    <section className="analytics-section" id={id}>
      <div className="analytics-section-heading">
        <div>
          {/* 口径说明默认不占版面：收进标题后面的问号，鼠标悬停才展开。
              这些小字每张卡都挂一条，四条一起把卡片撑高、还把视线从图上拽走。 */}
          <h3>
            {title}
            {note && <HelpTip forLabel={title} text={note} />}
          </h3>
        </div>
        {extra}
      </div>
      {readIssue(query) ?? children}
    </section>
  )
}

const marginViews = { contribution: '客户贡献', by_customer: '客户毛利', by_owner: '业务员', by_shipment: '单据', review_reasons: '核查原因', external_orders: '外部系统订单', return_differences: '退货商品不一致' } as const
type MarginView = keyof typeof marginViews

function ReturnDifferences({ rows }: { rows: ReturnDifference[] }) {
  const { can } = usePermissions()
  const reference = can('price:manage')
  const money = (value: string | null) => value == null
    ? <span className="margin-pending">待核实</span> : '¥' + value
  return <div className="margin-grid">
    <p>共 {rows.length} 单 · 业务员已冲回 {rows.filter(row => row.reversed_cost != null).length} 单
      {reference && ' · 参考差额为差异商品发货成本减退回商品在价格中心的当前出厂成本，仅供核查，不计入公司毛利'}</p>
    <Table<ReturnDifference> rowKey="io_id" size="small" scroll={{ x: reference ? 1340 : 1050 }}
      pagination={{ pageSize: 10, hideOnSinglePage: true }} dataSource={rows}
      empty="本期未发现退货商品编码不一致的订单" columns={[
        { title: '订单号', dataIndex: 'order_id', width: 110 },
        { title: '出库单号', dataIndex: 'io_id', width: 120 },
        { title: '发货编码 × 数量', dataIndex: 'sent' },
        { title: '退回编码 × 数量', dataIndex: 'received' },
        { title: '换商品依据', dataIndex: 'replaced_io_id', width: 185,
          render: (id: string | null) => id ? <span>疑似换商品（同价同量）<br />原出库单 {id} 已取消</span> : '待核实' },
        { title: '差异商品发货成本', dataIndex: 'sent_cost', render: money },
        ...(reference ? [
          { title: '退回商品参考成本', dataIndex: 'reference_cost', render: money },
          { title: '参考差额', dataIndex: 'reference_difference', render: money },
        ] : []),
        { title: '业务员整单冲回成本', dataIndex: 'reversed_cost', render: money },
      ]} />
  </div>
}

function ContributionDrill({ id, start, end, close }: {
  id: number; start: string; end: string; close: () => void
}) {
  const userId = useAuthStore(state => state.user?.id)
  const query = useQuery({
    queryKey: ['customer-contribution', userId, id, start, end],
    queryFn: () => getContributionDetail(id, start, end),
    gcTime: 0,
    retry: false,
  })
  const detail = query.data
  return <Modal visible title="客户贡献明细" width="min(1180px, 96vw)" footer={null} onCancel={close}>
    {readIssue(query) ?? (detail && <>
      <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 12, marginBottom: 16 }}>
        <strong>{detail.customer.name}</strong>
        <Link to={`/customers/${id}`}>客户档案 →</Link>
        <span style={{ color: 'var(--crm-text-3)' }}>{start} 至 {end} · {detail.items.length} 张出库单</span>
        {detail.items.length > 0 && <Button size="small" style={{ marginLeft: 'auto' }}
          onClick={() => downloadContribution(detail)}>导出本期明细</Button>}
      </div>
      <Table<ContributionDetailItem> size="small" rowKey="io_id" dataSource={detail.items}
        scroll={{ x: 1090, y: '52vh' }} pagination={{ pageSize: 15, hideOnSinglePage: true }}
        empty="本期暂无出库明细" columns={detailFields.map(([dataIndex, title], index) => ({
          title, dataIndex, width: index === 0 ? 170 : index < 3 ? 130 : 110,
          align: index < 3 ? 'left' : 'right',
          render: (v: string | null) => index < 3 ? v ?? '—' : v == null
            ? <span className="margin-pending">待核实</span> : formatMoney(v, 'CNY'),
        }))} />
    </>)}
  </Modal>
}

function CustomerMargin({start, end: today}: {start: string; end: string}) {
  const viewer = useAuthStore(state => state.user)
  const [drill, setDrill] = useState<{ id: number; start: string; end: string } | null>(null)
  const [view, setView] = useState<MarginView>('contribution')
  const query = useQuery({
    queryKey: ['customer-margin', start, today, viewer?.id, viewer?.data_scope, viewer?.department, viewer?.roles, viewer?.permissions],
    queryFn: () => getCustomerMargin(start, today),
  })
  const report = query.data
  const reasons = report?.review_reasons ?? []
  const external = report?.external_orders ?? []
  const pending = external.filter(row => row.review).length
  const contribution = report?.contribution
  const rate = (value: string | null) => value == null ? '—' : (Number(value) * 100).toFixed(2) + '%'
  const assessment = view === 'by_owner' && report?.owner_missing_margin_count != null
  const waitingBills = (assessment ? report?.owner_waiting_bill_count : report?.waiting_bill_count) ?? 0
  const missingMargin = (assessment ? report?.owner_missing_margin_count : report?.missing_margin_count) ?? 0
  const amount = (value: number | string | null) => value == null
    ? <span className="margin-pending">待核实</span> : formatMoney(value, 'CNY')
  const settledAmount = (value: number | null, row: MarginRow) =>
    value == null && row.waiting_bill_count && row.sales != null && row.cost != null
      ? '待对账' : amount(value)
  return (
    <ReportSection title="客户贡献与毛利" note={view === 'contribution'
      ? '按出库建单日统计，含待出库，销售净额已扣确认退款。占比以可见范围全部销售净额为基数，含未关联订单。期内复购为本期净额为正的不同订单除首单外的次数，退款率为退款额除以退款前销售额'
      : view === 'review_reasons' ? '按出库建单日列出待确认售后和更换运单后尚未匹配账单的订单。售后状态或账单更新后自动复核。'
      : view === 'external_orders' ? '按出库建单日筛选带外部系统订单标签的已出库记录，拆单按原单归集。退货入库后仍有收入、商品成本为零时，请核对外部发货记录。关联补发成本入账后自动更新。'
      : view === 'return_differences' ? '按出库建单日列出单批出库中退回编码与发货编码不同的商品。整单已全额退款、仓库已收齐且能唯一对应时，业务员按原发货成本冲回，运费照常扣除。公司毛利待入库成本核实'
      : assessment ? '全额退货且编码差异已核对的订单按原发货成本冲回。质量问题、供应商补发产生的补换货商品成本及运费由公司承担，退款仍冲减原销售额' : report?.note} query={query}
      extra={<div className="contribution-controls">
        <div className="margin-views" role="group" aria-label="查看毛利">
        {(Object.keys(marginViews) as MarginView[]).map(key =>
          <button type="button" key={key} aria-pressed={view === key}
            onClick={() => setView(key)}>{marginViews[key]}{key === 'review_reasons' && reasons.length > 0 ? ' (' + reasons.length + ')' : ''}</button>)}
        </div>
      </div>}>
      {drill && <ContributionDrill {...drill} close={() => setDrill(null)} />}
      {report && view === 'contribution' && (contribution ? <>
        <dl className="margin-summary">
          <div><dt>销售净额</dt><dd>{amount(contribution.total)}</dd></div>
          <div><dt>已关联客户</dt><dd>{contribution.rows.length} 家</dd></div>
          <div><dt>未关联销售净额</dt><dd>{amount(contribution.unassigned)}</dd></div>
          <div><dt>已确认退款</dt><dd>{amount(report.refund_total)}</dd></div>
        </dl>
        {Number(contribution.restricted) !== 0 && <p>客户档案不可见的销售净额 {amount(contribution.restricted)}</p>}
        {report.missing_created_count > 0 && <p>另有 {report.missing_created_count} 张出库单缺少建单日期，暂未计入</p>}
        {contribution.total == null && <p>部分订单金额待核实，暂不显示贡献占比</p>}
        <div className="margin-grid">
          <Table<ContributionRow> rowKey="customer_id" key={start} size="small" scroll={{ x: 930 }}
            pagination={{ pageSize: 10, hideOnSinglePage: true }} dataSource={contribution.rows}
            empty="本期暂无已关联的客户订单" columns={[
              { title: '客户', dataIndex: 'name', width: 240, fixed: 'left', render: (name: string, row) =>
                row && <button type="button" className="crm-text-action" style={{ color: 'var(--crm-primary)' }}
                  onClick={() => setDrill({ id: row.customer_id, start, end: today })}>{name}</button> },
              { title: '销售净额', dataIndex: 'net_sales', align: 'right', render: amount },
              { title: '贡献占比', dataIndex: 'share', align: 'right', render: rate },
              { title: '已核毛利', dataIndex: 'gross', align: 'right', render: amount },
              { title: '期内复购', dataIndex: 'period_repeats', align: 'right', render: v => v ?? '—' },
              { title: '退款金额', dataIndex: 'refund', align: 'right', render: amount },
              { title: '退款率', dataIndex: 'refund_rate', align: 'right', render: rate },
            ]} />
        </div>
      </> : <p>暂无客户贡献数据</p>)}
      {report && view === 'return_differences' && <ReturnDifferences rows={report.return_differences ?? []} />}
      {pending > 0 && view !== 'external_orders' && <Button theme="borderless" type="warning" onClick={() => setView('external_orders')}>
        {pending} 单外部订单退货后仍有收入，首次发货成本待核实 ›
      </Button>}
      {report && view === 'external_orders' && <>
        <p>共 {external.length} 单 · {pending} 单需核对外部发货成本</p>
        <Table<(typeof external)[number]> rowKey="root" size="small" dataSource={external}
          pagination={{ pageSize: 10, hideOnSinglePage: true }} empty="本期没有外部系统订单" columns={[
            { title: '原单号', dataIndex: 'root' },
            { title: '出库对应订单', render: (_, row) => row.orders.join('、') },
            { title: '销售净额', render: (_, row) => amount(row.net) },
            { title: '商品净成本', render: (_, row) => amount(row.cost) },
            { title: '核查提示', render: (_, row) => row.review
              ? <span className="margin-pending">有收入，退货后成本归零，请核对首次发货</span>
              : row.cost == null || row.net == null ? '数据待核实' : '—' },
          ]} />
      </>}
      {report && view === 'review_reasons' && <Table<(typeof reasons)[number]> size="small"
        rowKey="id" dataSource={reasons.map((r, i) => ({ ...r, id: String(i) }))}
        pagination={{ pageSize: 10, hideOnSinglePage: true }} empty="本期暂无待确认售后或运单更换待核查记录"
        columns={[
          { title: '订单号', width: 120, render: (_, r) => <Link to={`/orders/jst/${r.order_id}`}>{r.order_id}</Link> },
          { title: '核查原因', width: 145, render: (_, r) => <span className="margin-pending">{r.title}</span> },
          { title: '售后单号', width: 150, render: (_, r) => r.case_id || '—' },
          { title: '当前情况', dataIndex: 'detail' },
        ]} />}
      {report && view !== 'review_reasons' && view !== 'external_orders' && view !== 'contribution' && view !== 'return_differences' && <>
        <dl className="margin-summary margin-summary-bills">
          <div><dt>出库单</dt><dd>{report.shipment_count.toLocaleString('zh-CN')} 张</dd></div>
          <div><dt>新客户</dt><dd>{report.new_customer_count} 家</dd></div>
          <div><dt>退款合计</dt><dd>{amount(report.refund_total)}</dd></div>
          <div><dt>仅待运费对账</dt><dd>{waitingBills.toLocaleString('zh-CN')} 张</dd></div>
          <div><dt>其他待核实</dt><dd>{Math.max(0, missingMargin - waitingBills).toLocaleString('zh-CN')} 张</dd></div>
        </dl>
        {report.missing_created_count > 0 && <p>另有 {report.missing_created_count} 张出库单缺少建单日期，暂未计入</p>}
        <div className="margin-grid">
          <Table<MarginRow> key={view} size="small" scroll={{ x: 900 }}
            dataSource={report[view].map((row, key) => ({ ...row, key }))}
            pagination={{ pageSize: 10, hideOnSinglePage: true }}
            empty="本期暂无记录"
            columns={[
              { title: marginViews[view], dataIndex: 'name', width: 220, fixed: 'left' },
              { title: '销售额', dataIndex: 'sales', align: 'right', render: amount },
              { title: '成本', dataIndex: 'cost', align: 'right', render: amount },
              { title: '实际运费', dataIndex: 'freight', align: 'right', render: settledAmount },
              { title: '退款', dataIndex: 'refund', align: 'right', render: amount },
              ...(assessment ? [{ title: '商品毛利', dataIndex: 'product_gross', align: 'right' as const, render: amount }] : []),
              { title: assessment ? '考核毛利' : '实际毛利', dataIndex: 'gross', align: 'right', render: settledAmount },
              { title: assessment ? '考核毛利率' : '毛利率', dataIndex: 'margin_rate', align: 'right',
                render: (rate: number | null) => rate == null ? '—' : (rate * 100).toFixed(1) + '%' },
            ]} />
        </div>
      </>}
    </ReportSection>
  )
}

/** 数量 + 单位：`12 家`。图和提示里都用它，免得一处写"家"一处写"个"。 */
const asCount = (unit: string) => (value: number) =>
  `${Math.round(value).toLocaleString('zh-CN')} ${unit}`

/** 环形图：图 + 右侧图例（名字 / 数量 / 占比）。 */
function Donut({
  data,
  format,
  centerLabel,
  centerValueFormat,
}: {
  data: NameValue[]
  format: ValueFormat
  centerLabel: string
  centerValueFormat?: ValueFormat
}) {
  if (!data.length) return <NoData />
  const total = data.reduce((sum, item) => sum + item.value, 0)
  return (
    /* 环图与图例左右并排：这个区改成 2 列后卡宽 570，图例有 400 可用，
       名字 / 数量 / 占比三样都放得下，不需要再堆成上下两块（那会把卡撑高）。 */
    <div className="analytics-donut">
      <div style={{ width: 150, flex: 'none' }}>
        <EChart
          height={150}
          ariaLabel={`占比环形图，共 ${format(total)}`}
          option={donutChartOption({
            data,
            format,
            // 中间那两行**一个给数、一个给名**：`4 家` 配 `家客户`。
            // 两个都带上单位会出现「4 家 / 家」这种重复。
            centerLabel,
            centerValue: (centerValueFormat ?? plainNumber)(total),
          })}
        />
      </div>
      <DonutLegend data={data} format={format} />
    </div>
  )
}

function StatusCounts({ title, note, data, unit, query }: {
  title: string
  note?: string
  data: NameValue[]
  unit: string
  query?: AnalyticsRead
}) {
  return (
    <section className="analytics-status-group" aria-label={title}>
      <div>
        <h3>
          {title}
          {note && <HelpTip forLabel={title} text={note} />}
        </h3>
      </div>
      {readIssue(query) ?? (data.length ? (
        <dl>
          {data.map(({ name, value }) => (
            <div key={name} className={value === 0 ? 'is-empty' : undefined}>
              <dt>{name}</dt>
              <dd>{value.toLocaleString('zh-CN')} <span>{unit}</span></dd>
            </div>
          ))}
        </dl>
      ) : <NoData />)}
    </section>
  )
}

function ReportRows({ rows }: { rows: { label: string; detail: string; value: number }[] }) {
  if (!rows.length) return <NoData />
  const max = Math.max(0, ...rows.map(row => row.value))
  return (
    <dl className="analytics-report-rows">
      {rows.map(({ label, detail, value }) => (
        <div key={label}>
          <dt>{label}{detail && <span>{detail}</span>}</dt>
          <dd>
            <span className="quote-price-track" aria-hidden="true">
              <span style={{ width: max && value > 0 ? (value / max * 100) + '%' : 0 }} />
            </span>
            {asMoney(value)}
          </dd>
        </div>
      ))}
    </dl>
  )
}


function NoData() {
  return <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>暂无数据</div>
}

const ORDER_VIEWS = [
  { id: 'exceptions', label: '订单核查' },
  { id: 'special', label: '特殊单待核实' },
  { id: 'fees', label: '日发快递费单' },
] as const

const ANALYTICS_VIEWS = [
  { id: 'overview', label: '经营概览' },
  { id: 'sales', label: '报价与转化' },
  { id: 'customers', label: '客户与线索' },
  { id: 'exceptions', label: '订单与核查' },
  { id: 'reports', label: '寄样运费' },
  { id: 'team', label: '团队概览' },
  { id: 'target', label: '目标达成' },
  { id: 'satisfaction', label: '客户满意度' },
] as const
type AnalyticsView = (typeof ANALYTICS_VIEWS)[number]['id'] | (typeof ORDER_VIEWS)[number]['id']

const FREIGHT_REPORT_OPTIONS: { value: FreightReportKind; label: string; dateLabel: string }[] = [
  { value: 'sample_company', label: '寄样 · 公司承担', dateLabel: '寄出日期' },
  { value: 'sample_customer', label: '寄样 · 客户承担', dateLabel: '寄出日期' },
  { value: 'sample_unknown', label: '寄样 · 承担方待确认', dateLabel: '寄出日期' },
]

function FreightReport() {
  const options = FREIGHT_REPORT_OPTIONS
  const today = formatBeijingDate(new Date())
  const firstOfMonth = today.slice(0, 7) + '-01'
  const [selectedKind, setSelectedKind] = useState<FreightReportKind>()
  const selected = options.find(({ value }) => value === selectedKind) ?? options[0]
  const [start, setStart] = useState(firstOfMonth)
  const [end, setEnd] = useState(today)
  const [page, setPage] = useState(1)
  const validDates = Boolean(start && end && start <= end)
  const query = useQuery({
    queryKey: ['analytics-freight-details', selected?.value, start, end, page],
    enabled: Boolean(selected) && validDates,
    queryFn: () => getFreightReport({ kind: selected.value, start, end, page }),
  })

  return (
    <>
      <div className="analytics-report-filters" role="group" aria-label="筛选运费明细">
        <span id="analytics-freight-kind">运费类型</span>
        <Select aria-labelledby="analytics-freight-kind" optionList={options} value={selected.value}
          onChange={(value) => { setSelectedKind(value as FreightReportKind); setPage(1) }}
          style={{ width: 200 }} />
        <DatePicker aria-label="运费开始日期" placeholder="开始日期" type="date" value={start || undefined}
          onChange={(_, value) => { setStart(typeof value === 'string' ? value : ''); setPage(1) }} />
        <DatePicker aria-label="运费结束日期" placeholder="结束日期" type="date" value={end || undefined}
          onChange={(_, value) => { setEnd(typeof value === 'string' ? value : ''); setPage(1) }} />
        <Button size="small" theme="borderless" onClick={() => {
          setStart(firstOfMonth)
          setEnd(today)
          setPage(1)
        }}>本月</Button>
        <Button size="small" theme="borderless" onClick={() => {
          const lastDay = formatBeijingDate(new Date(Date.parse(firstOfMonth) - 86_400_000))
          setStart(lastDay.slice(0, 7) + '-01')
          setEnd(lastDay)
          setPage(1)
        }}>上月</Button>
      </div>
      <ReportSection title={selected.label} query={validDates ? query : undefined}
        note="按实际寄出日期统计"
        extra={validDates && query.isSuccess && (
          <span className="an-card-note">共 {query.data.total} 条
            {query.data.totals.map(({ currency, amount }) => <strong key={currency}>
              {' · 记录金额合计 '}{formatMoney(amount, currency)}
            </strong>)}
          </span>
        )}
      >
        {validDates ? (
          <Table<DashboardFreightRow>
            size="small"
            dataSource={query.data?.items.map((row, index) => ({ ...row, key: index }))}
            empty="这个日期范围没有此类运费记录"
            pagination={query.data && {
              currentPage: page,
              pageSize: query.data.page_size,
              total: query.data.total,
              hideOnSinglePage: true,
              onChange: setPage,
            }}
            columns={[
              { title: selected.dateLabel, dataIndex: 'date', render: (date: string) => formatBeijingDate(date) },
              {
                title: '寄样来源',
                render: (_, row) => row.href
                  ? <Link to={row.href}>{row.document || '查看寄样记录'}</Link>
                  : '来源单据不在查看范围',
              },
              {
                title: '快递单号',
                render: (_: unknown, row: DashboardFreightRow) => row.part == null
                  ? '—' : row.part,
              },
              {
                title: '金额',
                align: 'right',
                render: (_, row) => row.amount === null ? '未登记' : formatMoney(row.amount, row.currency),
              },
            ]}
          />
        ) : <p role="status">请选择开始和结束日期，结束日期须晚于或等于开始日期</p>}
      </ReportSection>
    </>
  )
}

export default function AnalyticsPage() {
  const { can, dataScopeLabel } = usePermissions()
  // 钩子里的「全部」是给权限配置用的词；报表上写「全公司」才是业务看得懂的话。
  const scopeLabel = dataScopeLabel === '全部' ? '全公司' : dataScopeLabel
  const [params, setParams] = useSearchParams()
  const user = useAuthStore((state) => state.user)
  const canViewSatisfaction = user?.roles.some((role) => surveyLinkRoles.includes(role)) ?? false
  const {start, end} = usePeriod()
  // 与后端 TEAM_SCOPES 一致。只有进入团队概览时才读取团队指标。
  const canViewTeam = can('customer:view') && ['department', 'department_and_sub', 'all'].includes(user?.data_scope ?? '')
  const specialAdmin = user?.roles?.includes('admin') && can('order:view')
  const orderView = specialAdmin ? ORDER_VIEWS.find(item => item.id === params.get('view'))?.id : undefined
  const specials = useSpecialOrders(orderView ? user?.id : undefined)
  const views = ANALYTICS_VIEWS.filter(({ id }) => (id !== 'exceptions' || specialAdmin) && (id !== 'team' || canViewTeam) && (id !== 'satisfaction' || canViewSatisfaction) && (id !== 'reports' || can('sample:view')))
  const retiredReport = params.get('view') === 'reports' && params.has('report') && params.get('report') !== 'freight'
  const view = retiredReport ? 'overview' : orderView ?? views.find(({ id }) => id === params.get('view'))?.id ?? 'overview'
  const selectView = (nextView: AnalyticsView) => {
    setParams((previous) => {
      const next = new URLSearchParams(previous)
      if (nextView === 'overview') next.delete('view')
      else next.set('view', nextView)
      next.delete('report')
      return next
    })
    document.getElementById('analytics-view-nav')?.scrollIntoView({ block: 'nearest' })
  }
  const overviewEnabled = view === 'overview' && can('order:view')
  const netTrend = useQuery({ queryKey: ['dashboard-trend'], queryFn: () => getDashboardTrend(6), enabled: overviewEnabled && can('customer:view') })
  const quoteQuery = useQuery({ queryKey: ['an-quotes'], queryFn: getQuoteStats, enabled: view === 'sales' })
  const customerQuery = useQuery({ queryKey: ['an-customers'], queryFn: getCustomerStats, enabled: view === 'sales' || view === 'customers' })
  const leadQuery = useQuery({ queryKey: ['an-leads'], queryFn: getLeadStats, enabled: view === 'sales' || view === 'customers' })
  const pricingQuery = useQuery({ queryKey: ['an-pricing'], queryFn: getPricingStats, enabled: view === 'sales' })
  const quote = quoteQuery.data
  const customer = customerQuery.data
  const lead = leadQuery.data
  const pricing = pricingQuery.data

  return (
    <div className="page-container analytics-page">
      <PageHeader title="数据分析" subtitle="聚水潭销售业绩、报价、客户与销售目标" />
      <nav id="analytics-view-nav" className="analytics-view-nav" aria-label="数据分析主题">
        {views.map(({ id, label }) => (
          <button key={id} type="button" aria-current={(orderView ? 'exceptions' : view) === id ? 'page' : undefined}
            onClick={() => selectView(id)}>
            {label}
          </button>
        ))}
      </nav>
      {orderView && <nav className="margin-views" aria-label="订单与核查" style={{ flexWrap: 'wrap', alignSelf: 'flex-start' }}>
        {ORDER_VIEWS.map(({ id, label }) => (
          <button key={id} type="button" aria-pressed={orderView === id} onClick={() => selectView(id)}>
            {label}{id === 'special' && specials.data && ' (' + specials.data.filter(r => r.pending).length + ')'}
          </button>
        ))}
      </nav>}
      <div className="analytics-body">
      {view === 'satisfaction' && canViewSatisfaction && user?.id != null && (
        <SurveyResultsPanel userId={user?.id ?? 0} personal={!(user?.roles ?? []).includes('admin')} />
      )}
      {view === 'special' && specialAdmin && <SpecialOrders query={specials} />}
      {(view === 'fees' || view === 'exceptions') && specialAdmin && user && <OrderReviews key={view} kind={view} userId={user.id} />}
      {!orderView && view !== 'satisfaction' && view !== 'target' && <p className="analytics-scope-note">
        <span className="crm-help-label">
          统计范围：{scopeLabel}
          <HelpTip
            forLabel="统计范围"
            text="按角色授权范围统计，具体范围可在「设置 → 我的 → 我的信息」查看"
          />
        </span>
      </p>}

      {view === 'overview' && <div className="analytics-view" aria-label="经营概览">
        {!overviewEnabled ? <p>查看销售业绩需要订单查看权限</p> : <>
          <PeriodFilter />
          {start > end ? <p>今天是本月第一天，明天起显示本月业绩。可切换到上月查看。</p>
            : <ShipmentBoardCard key={start + end} date={start} endDay={end} />}
          {start <= end && can('customer:view') && <CustomerMargin key={'margin'+start+end} start={start} end={end} />}
          {can('customer:view') && <ReportSection title="近六个月聚水潭销售业绩" query={netTrend}
            note="按出库单建单月统计，分批不重复，含已核实调账和售后扣减">
            {netTrend.data?.length ? <EChart height={264} ariaLabel="聚水潭销售业绩趋势"
              option={lineChartOption({
                categories: netTrend.data.map(r => r.month),
                series: [{ name: '销售业绩', values: netTrend.data.map(r => r.order_amount) }],
                format: asMoney, axisFormat: compactMoney,
              })} /> : <NoData />}
            <Link to="/orders">查看聚水潭订单</Link>
            {can('payment:view') && <Link style={{ marginLeft: 16 }} to="/receivables">查看回款记录</Link>}
          </ReportSection>}
        </>}
      </div>}

      {view === 'sales' && <div className="analytics-view" aria-label="报价与转化">
        <ReportSection title="报价与转化">
          <AnalyticsKpis
            tintValues={false}
            className="kpi-grid analytics-metrics"
            items={[
              { query: quoteQuery, label: '报价接受率',
                tone: 'success',
                value: quote && quote.sent_count !== 0 ? `${(quote.accept_rate * 100).toFixed(0)}%` : '—',
                hint: quote?.sent_count == null
                  ? undefined
                  : `已接受 ${quote.accepted_count} / 已发出 ${quote.sent_count} 张`
                    + (quote.voided_count ? `（其中我方作废 ${quote.voided_count} 张）` : ''),
                help: '客户已接受的报价 ÷ 已发出的报价。已发出包括等待答复、已接受和已拒绝',
              },
              {
                // 让价为负 = 整体报得比建议价还高，写成「-0.20%」像算错了 —— 按符号切「让价 / 加价」。
                query: quoteQuery,
                label: (quote?.average_discount ?? 0) >= 0 ? '平均让价幅度' : '平均加价幅度',
                tone: 'primary',
                value: `${Math.abs((quote?.average_discount ?? 0) * 100).toFixed(2)}%`,
                help: '让价 =（建议价 − 实际报价）÷ 建议价，按报价明细逐行平均。它反映实际让了多少，不是折扣权限',
                hint: `平均版本数 ${quote?.average_versions ?? 0}`,
              },
              { query: pricingQuery, label: '低价审批比例',
                tone: 'primary',
                value: `${((pricing?.low_price_approval_rate ?? 0) * 100).toFixed(0)}%`,
                help: '需要走审批的报价明细占比。拟报价低于授权底价或公司保护价的行，会被标成需要审批',
                hint: `${pricing?.approval_required_count ?? 0} 条触发低价审批 / 共 ${pricing?.item_count ?? 0} 条`,
              },

              { query: leadQuery, label: '线索转化率',
                tone: 'primary',
                value: lead?.total ? `${(lead.conversion_rate * 100).toFixed(0)}%` : '—',
                hint: lead ? `已转客户 ${lead.converted_count} / 线索 ${lead.total} 条` : undefined,
                help: '已转成客户的线索 ÷ 统计范围内的全部线索，含线索池中未分配的线索；企业微信来源的线索不计入（企微好友是通讯录，不是市场线索，看客户中心即可）',
              },
            ]}
          />
        </ReportSection>
        <div className="analytics-sales-breakdown">
          <ReportSection title="各客户等级的平均报价" query={pricingQuery}>
            <ReportRows rows={(pricing?.average_quoted_price_by_level ?? []).map(row => ({
              label: customerLevelLabel(row.level),
              detail: `${row.item_count} 条明细`,
              value: row.average_price,
            }))} />
            {pricing && pricing.item_count > 0 && (
              <dl className="analytics-price-notes">
                <div>
                  <dt>平均{pricing.average_discount_rate >= 0 ? '让价' : '加价'}</dt>
                  <dd>{Math.abs(pricing.average_discount_rate * 100).toFixed(2)}%</dd>
                </div>
                <div>
                  <dt>最大{pricing.max_discount_rate >= 0 ? '让价' : '加价'}</dt>
                  <dd>{Math.abs(pricing.max_discount_rate * 100).toFixed(2)}%</dd>
                </div>
              </dl>
            )}
          </ReportSection>
          <ReportSection title="客户跟进情况" query={customerQuery}
            note="以最近一次跟进或业务进展为准，两者都没有时看建档日">
            {customer ? <dl className="quote-followup">
              <div><dt>近期活跃<small>近 {customer.active_days ?? 30} 天</small></dt>
                <dd>{customer.active_count} <small>家</small></dd></div>
              <div><dt>长期未跟进<small>超过 {customer.dormant_days ?? 30} 天</small></dt>
                <dd>{customer.dormant_count} <small>家</small></dd></div>
            </dl> : <NoData />}
          </ReportSection>
        </div>
      </div>}

      {view === 'customers' && <div className="analytics-view" aria-label="客户与线索">
        <div className="analytics-status-summary">
          <StatusCounts title="线索状态" query={leadQuery} data={lead?.by_status ?? []} unit="条" />
          {(lead?.invalid_reasons.length ?? 0) > 0 && (
            <StatusCounts
              title="线索归档原因"
              note="统计已归档线索的原因，包含已移入回收站的归档线索"
              data={lead?.invalid_reasons ?? []}
              unit="条"
            />
          )}
        </div>
        <Row columns={2}>
          <ReportSection title="客户来源分布" query={customerQuery}>
            <Donut data={customer?.by_source ?? []} format={asCount('家')} centerLabel="家客户" />
          </ReportSection>
          <ReportSection title="线索来源分布" query={leadQuery}>
            <Donut data={lead?.by_source ?? []} format={asCount('条')} centerLabel="条线索" />
          </ReportSection>
          <ReportSection title="客户等级分布" query={customerQuery}>
            <Donut data={(customer?.by_level ?? []).map((row) => ({ ...row, name: customerLevelLabel(row.name) }))}
              format={asCount('家')} centerLabel="家客户" />
          </ReportSection>
          <ReportSection title="客户活跃情况" query={customerQuery}
            note={`活跃＝最近 ${customer?.active_days ?? 30} 天内有跟进或业务进展；沉睡＝超过 ${customer?.dormant_days ?? 30} 天无跟进或业务进展`}>
            <Donut
              data={[
                { name: '活跃', value: customer?.active_count ?? 0 },
                { name: '沉睡', value: customer?.dormant_count ?? 0 },
                {
                  name: '未跟进',
                  value: Math.max(0, (customer?.total ?? 0) - (customer?.active_count ?? 0) - (customer?.dormant_count ?? 0)),
                },
              ]}
              format={asCount('家')}
              centerLabel="家客户"
            />
          </ReportSection>
        </Row>
      </div>}

      {view === 'reports' && <FreightReport />}
      {view === 'team' && <TeamOverview />}
      {view === 'target' && <SalesPlanningPage readOnly={can('task:view')} initialMonth={start.slice(0, 7)} />}
      </div>
    </div>
  )
}
