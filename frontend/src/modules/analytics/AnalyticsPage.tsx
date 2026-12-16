import { getCustomerMargin, type MarginRow, getDashboardSummary, getDashboardTrend } from '../../shared/api/analytics'
import { customerLevelLabel } from '../../shared/customer-level'
import SurveyResultsPanel from '../satisfaction/SurveyResultsPanel'
import SalesPlanningPage from './SalesPlanningPage'
import { surveyLinkRoles } from '../satisfaction/api'
import { useAuthStore } from '../../shared/store/auth'
import { useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, DatePicker, Select, Table } from '@douyinfe/semi-ui'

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
  asPercent,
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
    return <span role="status">数据加载失败。 <Button size="small" theme="borderless"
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

const marginViews = { by_customer: '客户', by_owner: '业务员', by_shipment: '单据' } as const
type MarginView = keyof typeof marginViews

function CustomerMargin() {
  const [view, setView] = useState<MarginView>('by_customer')
  const today = formatBeijingDate(new Date())
  const start = today.slice(0, 8) + '01'
  const query = useQuery({
    queryKey: ['customer-margin', start, today],
    queryFn: () => getCustomerMargin(start, today),
  })
  const report = query.data
  const amount = (value: number | null) => value == null
    ? <span className="margin-pending">待核实</span> : formatMoney(value, 'CNY')
  return (
    <ReportSection title="本月毛利与新客户" note={report?.note} query={query}
      extra={<div className="margin-views" role="group" aria-label="查看毛利">
        {(Object.keys(marginViews) as MarginView[]).map(key =>
          <button type="button" key={key} aria-pressed={view === key}
            onClick={() => setView(key)}>按{marginViews[key]}</button>)}
      </div>}>
      {report && <>
        <dl className="margin-summary">
          <div><dt>出库单</dt><dd>{report.shipment_count.toLocaleString('zh-CN')} 张</dd></div>
          <div><dt>新客户</dt><dd>{report.new_customer_count} 家</dd></div>
          <div><dt>退款合计</dt><dd>{amount(report.refund_total)}</dd></div>
          <div><dt>毛利待核实</dt><dd>{report.missing_margin_count.toLocaleString('zh-CN')} 张</dd></div>
        </dl>
        {report.missing_created_count > 0 && <p>另有 {report.missing_created_count} 张出库单缺少建单日期，暂未计入。</p>}
        <div className="margin-grid">
          <Table<MarginRow> key={view} size="small" scroll={{ x: 900 }}
            dataSource={report[view].map((row, key) => ({ ...row, key }))}
            pagination={{ pageSize: 10, hideOnSinglePage: true }}
            empty="本月暂无记录"
            columns={[
              { title: marginViews[view], dataIndex: 'name', width: 220, fixed: 'left' },
              { title: '销售额', dataIndex: 'sales', align: 'right', render: amount },
              { title: '成本', dataIndex: 'cost', align: 'right', render: amount },
              { title: '运费', dataIndex: 'freight', align: 'right', render: amount },
              { title: '退款', dataIndex: 'refund', align: 'right', render: amount },
              { title: '毛利', dataIndex: 'gross', align: 'right', render: amount },
              { title: '毛利率', dataIndex: 'margin_rate', align: 'right',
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
    <div style={{ display: 'flex', alignItems: 'center', gap: 18, minWidth: 0 }}>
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

function ReportRows({ rows }: { rows: { label: string; detail?: string; value: string }[] }) {
  if (!rows.length) return <NoData />
  return (
    <dl className="analytics-report-rows">
      {rows.map(({ label, detail, value }) => (
        <div key={label}>
          <dt>{label}{detail && <span>{detail}</span>}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  )
}


function NoData() {
  return <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>暂无数据</div>
}

const ANALYTICS_VIEWS = [
  { id: 'overview', label: '经营概览' },
  { id: 'sales', label: '报价与转化' },
  { id: 'customers', label: '客户与线索' },
  { id: 'reports', label: '寄样运费' },
  { id: 'target', label: '销售目标' },
  { id: 'satisfaction', label: '客户满意度' },
] as const
type AnalyticsView = (typeof ANALYTICS_VIEWS)[number]['id']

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
        note="按实际寄出日期统计。"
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
        ) : <p role="status">请选择开始和结束日期，结束日期须晚于或等于开始日期。</p>}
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
  const views = ANALYTICS_VIEWS.filter(({ id }) => (id !== 'satisfaction' || canViewSatisfaction) && (id !== 'reports' || can('sample:view')))
  const retiredReport = params.get('view') === 'reports' && params.has('report') && params.get('report') !== 'freight'
  const view = retiredReport ? 'overview' : views.find(({ id }) => id === params.get('view'))?.id ?? 'overview'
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
  const overviewEnabled = view === 'overview' && can('customer:view') && can('order:view')
  const overviewQuery = useQuery({ queryKey: ['dashboard-summary'], queryFn: getDashboardSummary, enabled: overviewEnabled })
  const netTrend = useQuery({ queryKey: ['dashboard-trend'], queryFn: () => getDashboardTrend(6), enabled: overviewEnabled })
  const quoteQuery = useQuery({ queryKey: ['an-quotes'], queryFn: getQuoteStats, enabled: view === 'sales' })
  const customerQuery = useQuery({ queryKey: ['an-customers'], queryFn: getCustomerStats, enabled: view === 'sales' || view === 'customers' })
  const leadQuery = useQuery({ queryKey: ['an-leads'], queryFn: getLeadStats, enabled: view === 'sales' || view === 'customers' })
  const pricingQuery = useQuery({ queryKey: ['an-pricing'], queryFn: getPricingStats, enabled: view === 'sales' })
  const quote = quoteQuery.data
  const customer = customerQuery.data
  const lead = leadQuery.data
  const pricing = pricingQuery.data

  const jst = overviewQuery.data
  const jstMoney = (value?: number | null) => value == null ? '—'
    : '¥' + Number(value).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

  return (
    <div className="page-container analytics-page">
      <PageHeader title="数据分析" subtitle="聚水潭销售业绩、报价、客户与销售目标" />
      <nav id="analytics-view-nav" className="analytics-view-nav" aria-label="数据分析主题">
        {views.map(({ id, label }) => (
          <button key={id} type="button" aria-current={view === id ? 'page' : undefined}
            onClick={() => selectView(id)}>
            {label}
          </button>
        ))}
      </nav>
      {view === 'satisfaction' && canViewSatisfaction && user?.id != null && (
        <SurveyResultsPanel userId={user?.id ?? 0} personal={!(user?.roles ?? []).includes('admin')} />
      )}
      {view !== 'satisfaction' && view !== 'target' && <p className="analytics-scope-note">
        <span className="crm-help-label">
          统计范围：{scopeLabel}
          <HelpTip
            forLabel="统计范围"
            text="数据范围由你的角色决定：全公司＝所有人的记录；本部门＝同部门同事；本部门及下级＝本部门连同所有下级部门；仅本人＝只看自己。可在「设置 → 我的 → 我的信息」查看自己的数据范围。两个同事看到不同数字，正是因为范围不同。"
          />
        </span>
      </p>}

      {view === 'overview' && <div className="analytics-view" aria-label="经营概览">
        {!overviewEnabled ? <p>查看聚水潭经营概览需要客户和订单查看权限。</p> : <>
          <dl className="analytics-summary">
            <div><dt>本月销售业绩</dt><dd>{jstMoney(jst?.jst_month?.amount)}</dd></div>
            <div><dt>已计笔数</dt><dd>{jst?.jst_month?.count ?? '—'}</dd></div>
            <div><dt>金额待核</dt><dd>{jst?.jst_month?.missing ?? '—'}</dd></div>
          </dl>
          {overviewQuery.isError && <p role="alert">经营概览读取失败</p>}
          <ReportSection title="近六个月聚水潭销售业绩" query={netTrend}
            note="按出库单建单月统计，分批不重复，含已核实调账和售后扣减。">
            {netTrend.data?.length ? <EChart height={264} ariaLabel="聚水潭销售业绩趋势"
              option={lineChartOption({
                categories: netTrend.data.map(r => r.month),
                series: [{ name: '销售业绩', values: netTrend.data.map(r => r.order_amount) }],
                format: asMoney, axisFormat: compactMoney,
              })} /> : <NoData />}
            <Link to="/orders">查看聚水潭订单</Link>
            {can('payment:view') && <Link style={{ marginLeft: 16 }} to="/receivables">查看回款记录</Link>}
          </ReportSection>
          <CustomerMargin />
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
                help: '客户已接受的报价 ÷ 已发出的报价。已发出包括等待答复、已接受和已拒绝。',
              },
              {
                // 让价为负 = 整体报得比建议价还高，写成「-0.20%」像算错了 —— 按符号切「让价 / 加价」。
                query: quoteQuery,
                label: (quote?.average_discount ?? 0) >= 0 ? '平均让价幅度' : '平均加价幅度',
                tone: 'warning',
                value: `${Math.abs((quote?.average_discount ?? 0) * 100).toFixed(2)}%`,
                help: '让价 =（建议价 − 实际报价）÷ 建议价，按报价明细逐行平均。它反映实际让了多少，不是折扣权限。',
                hint: `平均版本数 ${quote?.average_versions ?? 0}`,
              },
              { query: pricingQuery, label: '低价审批比例',
                tone: 'warning',
                // 同页下方「低价审批率」是按报价明细行算的（3/44），这张卡原来用报价版本口径
                // （12/36），两个数打架。统一按明细行 —— help 文案本来就写的"报价明细占比"。
                value: `${((pricing?.low_price_approval_rate ?? 0) * 100).toFixed(0)}%`,
                help: '需要走审批的报价明细占比。拟报价低于授权底价或公司保护价的行，会被标成需要审批。',
                hint: `${pricing?.approval_required_count ?? 0} 条触发低价审批 / 共 ${pricing?.item_count ?? 0} 条`,
              },

              { query: leadQuery, label: '线索转化率',
                tone: 'primary',
                value: lead?.total ? `${(lead.conversion_rate * 100).toFixed(0)}%` : '—',
                hint: lead ? `已转客户 ${lead.converted_count} / 线索 ${lead.total} 条` : undefined,
                help: '已转成客户的线索 ÷ 统计范围内的全部线索，含线索池中未分配的线索；企业微信来源的线索不计入（企微好友是通讯录，不是市场线索，看客户中心即可）。',
              },
              { query: customerQuery, label: '近期活跃 / 长期未跟进',
                tone: 'success',
                value: `${customer?.active_count ?? 0} / ${customer?.dormant_count ?? 0}`,
                help: `以最近一次跟进或业务进展为准，两者都没有时看建档日。最近 ${customer?.active_days ?? 30} 天算活跃；其余客户超过 ${customer?.dormant_days ?? 30} 天算长期未跟进。`,
              },
            ]}
          />
        </ReportSection>
        <div className="analytics-sales-breakdown">
          <ReportSection title="各客户等级的平均报价" query={pricingQuery}>
            <ReportRows rows={(pricing?.average_quoted_price_by_level ?? []).map((row) => ({
              label: customerLevelLabel(row.level),
              detail: `${row.item_count} 条明细`,
              value: asMoney(row.average_price),
            }))} />
            {pricing && (
              <dl className="analytics-price-notes">
                <div><dt>低价审批率</dt><dd>{asPercent(pricing.low_price_approval_rate)}</dd></div>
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
        </div>
      </div>}

      {view === 'customers' && <div className="analytics-view" aria-label="客户与线索">
        <div className="analytics-status-summary">
          <StatusCounts title="线索状态" query={leadQuery} data={lead?.by_status ?? []} unit="条" />
          {(lead?.invalid_reasons.length ?? 0) > 0 && (
            <StatusCounts
              title="线索废弃原因"
              note="统计仍为无效的线索。已移入回收站的线索只在这里统计原因。"
              data={lead?.invalid_reasons ?? []}
              unit="条"
            />
          )}
        </div>
        {/* 两张环图一行；第三张（客户等级）横跨两列整宽。
            三张挤一行图例会截断，两张一行又会剩半格空着（2026-12-05 主人：没排版好）。 */}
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
          {/* 第四张：把右下角那半格补上 —— 活跃 / 沉睡 / 未跟进本来就在数据里，
              顺带把「客户是不是在凉」这件事摊开看。 */}
          <ReportSection title="客户活跃情况" query={customerQuery}
            note={`活跃＝最近 ${customer?.active_days ?? 30} 天内有跟进或业务进展；沉睡＝超过 ${customer?.dormant_days ?? 30} 天没有任何动静。`}>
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
      {view === 'target' && <SalesPlanningPage />}
    </div>
  )
}
