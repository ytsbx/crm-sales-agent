import { ApiError } from '../../shared/api/client'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from 'react-router-dom'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'
import KpiStrip, { type KpiItem } from '../../shared/components/KpiStrip'
import SectionCard from '../../shared/components/SectionCard'
import { shipmentDailyBoard, type SkuStatus } from '../../shared/api/shipment'
import type { BoardBreakdown } from '../shipment/ShipmentClaimQueue'
import ShipmentClaimQueue from '../shipment/DeferredShipmentClaimQueue'
import { useAuthStore } from '../../shared/store/auth'
import { usePermissions } from '../../shared/hooks/permissions'
import { IconArrowRight } from '@douyinfe/semi-icons'
import { Button, Select, Tabs } from '@douyinfe/semi-ui'
import { getTeamSummary } from '../../shared/api/analytics'
import '../workbench/workbench-summary.css'

const rankQuantity = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 4 })
const rankMoney = (amount: string) => formatMoney(toTwoDecimals(amount), 'CNY')

type RankRow = {
  key: string | number
  label: ReactNode
  onOpen: () => void
  value: number | null
  text: string
  note?: string
  unassigned?: boolean
}

function RankGroup({ title, summary, tone, rows, empty, extra }: {
  title: string
  summary?: string
  tone: 'local' | 'supply'
  rows: RankRow[]
  empty: string
  extra?: ReactNode
}) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize(10)
  const max = rows.reduce((peak, row) => row.unassigned ? peak : Math.max(peak, row.value ?? 0), 0)
  const currentPage = Math.min(page, Math.max(1, Math.ceil(rows.length / pageSize)))
  return (
    <section className={`wb-rank wb-rank--${tone}`}>
      <header className="wb-rank__head">
        <h3>{title}</h3>
        <div className="wb-rank__head-side">
          {summary && <span>{summary}</span>}
          {extra}
        </div>
      </header>
      {rows.length === 0 ? <div className="wb-board__empty">{empty}</div> : (
        <ul className="wb-rank__rows">
          {rows.slice((currentPage - 1) * pageSize, currentPage * pageSize).map((row) => (
            <li className={`wb-rank__row${row.unassigned ? ' wb-rank__row--unassigned' : ''}`} key={row.key}>
              <button className="wb-rank__label wb-rank__drill" type="button" onClick={row.onOpen}>{row.label}</button>
              <span className="wb-rank__track" aria-hidden="true">
                {max > 0 && (row.value ?? 0) > 0 && !row.unassigned && (
                  <span style={{ width: `${(row.value ?? 0) / max * 100}%` }} />
                )}
              </span>
              <span className="wb-rank__value">
                <strong>{row.text}</strong>
                {row.note && <small>{row.note}</small>}
              </span>
            </li>
          ))}
        </ul>
      )}
      {/* 2026-12-11 主人更正：榜单要分页，每个分组都摆出分页条（哪怕只有 1 页）。 */}
      {rows.length > 0 && <AppPagination className="wb-rank__pages"
        page={currentPage} pageSize={pageSize} total={rows.length}
        onPageChange={setPage}
        onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />}
    </section>
  )
}

export const boardKey = (date: string, endDay: string) => ['analysis-board', date, endDay, 'rankings'] as const

export function ShipmentBoardCard({ date, endDay, yesterday = false }: {
  date: string; endDay: string; yesterday?: boolean
}) {
  const { can } = usePermissions()
  const allowed = can('order:view')
  const showCustomers = can('customer:view')
  const [view, setView] = useState('amount')
  const [breakdown, setBreakdown] = useState<BoardBreakdown | null>(null)
  const [skuStatus, setSkuStatus] = useState<SkuStatus>('all')
  const viewer = useAuthStore(state => state.user)
  const query = useQuery({
    queryKey: [...boardKey(date, endDay), skuStatus, yesterday, viewer?.id, viewer?.roles,
      viewer?.department, viewer?.data_scope, viewer?.permissions],
    // 08:00 Beijing is UTC midnight. Manual refresh still bypasses staleTime.
    ...(yesterday ? {
      gcTime: 86_400_000,
      staleTime: (q: { state: { dataUpdatedAt: number } }) => 86_400_000 - q.state.dataUpdatedAt % 86_400_000,
      refetchOnWindowFocus: true,
    } : {}),
    queryFn: () => shipmentDailyBoard(date, true, skuStatus, endDay),
    enabled: allowed,
  })
  if (!allowed) return null
  const data = query.data
  const tabs = [
    { itemKey: 'count', tab: '建单张数' },
    { itemKey: 'amount', tab: '业务员金额' },
    { itemKey: 'products', tab: '产品销量' },
  ]
  if (showCustomers) tabs.push({ itemKey: 'customers', tab: '客户建单金额' })
  const activeView = view === 'customers' && !showCustomers ? 'count' : view
  const channels = [
    { key: 'offline', tone: 'local', title: '线下批发', rows: data?.items ?? [],
      amount: data?.total_goods_amount, count: data?.shipment_count ?? 0 },
    { key: 'supply', tone: 'supply', title: '供销渠道', rows: data?.supply?.items ?? [],
      amount: data?.supply?.total_goods_amount, count: data?.supply?.shipment_count ?? 0 },
  ] as const

  return (
    <SectionCard title={<>
      <span className="card-title">{yesterday ? '昨日榜单' : '销售排行'}</span>
      <span className="wb-rank__scope">含待出库</span>
    </>} extra={
      <div className="wb-rank__meta">
        <span>{date === endDay ? date : date + ' 至 ' + endDay}</span>
        {yesterday && <Link className="wb-orders-link" to={'/analytics?day=' + date}>
          历史榜单<IconArrowRight aria-hidden="true" />
        </Link>}
        <Link className="wb-orders-link" to="/orders">订单中心<IconArrowRight aria-hidden="true" /></Link>
      </div>
    }>
      {!!data?.missing_created_count && (
        <p role="alert" className="workflow-guide">有 {data.missing_created_count} 张出库单缺少建单日期，暂未计入</p>
      )}
      {data && <dl className="analytics-summary">
        <div><dt>建单金额</dt><dd>{rankMoney((Number(data.total_goods_amount) + Number(data.supply?.total_goods_amount ?? 0)).toFixed(2))}</dd></div>
        <div><dt>有效出库单</dt><dd>{channels.reduce((n,c) => n + c.count, 0).toLocaleString('zh-CN')} 张</dd></div>
        <div><dt>已计订单</dt><dd>{channels.reduce((n,c) => n + c.rows.reduce((a,r) => a + (r.counted_amount_count ?? 0), 0), 0).toLocaleString('zh-CN')} 笔</dd></div>
        <div><dt>金额未计入</dt><dd>{channels.reduce((n,c) => n + c.rows.reduce((a,r) => a + (r.no_price_count ?? 0), 0), 0).toLocaleString('zh-CN')} 笔</dd></div>
      </dl>}
      <Tabs type="line" activeKey={activeView} onChange={setView} tabList={tabs} />
      {query.isError ? (
        <div role="alert" className="wb-board__empty">
          {query.error instanceof ApiError && query.error.status === 409 ? query.error.message : '榜单加载失败'}
          <Button size="small" theme="borderless" loading={query.isFetching} onClick={() => void query.refetch()}>
            重试
          </Button>
        </div>
      ) : query.isPending ? (
        <div role="status" className="wb-board__empty">正在汇总榜单…</div>
      ) : activeView === 'products' ? (
        <RankGroup key={`products-${date}`} title="按 SKU 汇总" tone="local" empty="暂无可统计的产品出库明细"
          summary="线下与供销合计"
          extra={(
            <Select
              size="small"
              value={skuStatus}
              style={{ width: 168 }}
              onChange={(value) => setSkuStatus(value as SkuStatus)}
              optionList={[
                { value: 'all', label: '全部有效出库单' },
                { value: 'confirmed', label: '仅已确认出库' },
                { value: 'wait', label: '仅待确认' },
              ]}
            />
          )}
          rows={(data?.rankings?.products ?? []).map(({ sku, name, qty, shipment_count }) => ({
            key: sku, label: <><span title={name || sku}>{name || sku}</span>{name && <small title={sku}>{sku}</small>}</>,
            onOpen: () => setBreakdown({
              view: 'products', label: name || sku, entry: sku, day: date, endDay, skuStatus,
            }),
            value: Number(qty), text: rankQuantity.format(Number(qty)), note: `${shipment_count} 张出库单`,
          }))} />
      ) : (
        <div className="wb-rank__groups">
          {channels.map(({ key, tone, title, rows, count, amount }) => {
            const isSupply = key === 'supply'
            const moneyView = activeView !== 'count'
            const amountLabel = '建单金额'
            const entries: RankRow[] = activeView === 'customers'
              ? (data?.rankings?.customers?.[key] ?? []).map((row) => {
                // 待归属那一行不是一个人，是一堆没挂客户的单：说出它由几家分销商构成，
                // 悬浮能看清每家多少张，业务员才知道从哪家开始认（2026-12-11 主人要求）。
                const drpCount = row.distributor_count ?? row.distributors?.length ?? 0
                const drpHover = (row.distributors ?? [])
                  .map((drp) => `${drp.name ?? drp.drp_co_id} · ${drp.shipment_count} 张`)
                  .join('\n')
                return {
                  key: row.customer_id ?? 'unassigned',
                  label: row.customer_id === null
                    ? <span title={drpHover || undefined}>
                      待归属{drpCount > 0 && <small>{drpCount} 家分销商</small>}
                    </span>
                    : <span>{row.customer_name ?? '待归属'}</span>,
                  onOpen: () => setBreakdown({
                    view: 'customers', channel: key, day: date, endDay, entry: String(row.customer_id ?? 'unassigned'),
                    label: row.customer_name ?? '待归属客户',
                  }),
                  value: row.amount === null ? null : Number(row.amount),
                  text: row.amount === null ? '—' : rankMoney(row.amount),
                  note: `${row.shipment_count} 张出库单${row.missing_amount_count ? ` · ${row.missing_amount_count} 张金额未计入` : ''}`,
                  unassigned: row.customer_id === null,
                }
              })
              : [...rows].sort((a, b) => moneyView
                ? Number(a.counted_amount_count === 0) - Number(b.counted_amount_count === 0)
                  || Number(b.goods_amount) - Number(a.goods_amount)
                : b.shipment_count - a.shipment_count).map((row) => {
                const unassigned = row.owner_key === 'unassigned'
                const label = unassigned ? '未归属' : (row.sales_name ?? `#${row.sales_owner_id}`)
                // 同一本名的多个聚水潭工号已并成一行，工号用括号里那段当小字区分。
                const titles = row.sales_titles ?? []
                const drpCount = row.distributor_count ?? row.distributors?.length ?? 0
                const drpHover = (row.distributors ?? [])
                  .map((drp) => `${drp.name ?? drp.drp_co_id} · ${drp.shipment_count} 张`)
                  .join('\n')
                const missing = row.no_price_count
                const hasAmount = row.counted_amount_count !== 0
                const note = moneyView ? `${row.shipment_count} 张出库单` : ''
                const paid = !moneyView && isSupply && hasAmount ? `建单金额 ${rankMoney(row.goods_amount)}` : ''
                const missingText = (moneyView || isSupply) && missing > 0
                  ? (isSupply ? `${missing} 单应付金额待核实` : `${missing} 张金额未计入`) : ''
                return {
                  key: row.owner_key,
                  // 未归属的供销大桶也标出由几家分销商构成，悬浮能看清单家张数。
                  label: <span title={unassigned && drpHover ? drpHover : undefined}>
                    {label}
                    {titles.length > 0 && <small>{titles.join(' / ')}</small>}
                    {unassigned && drpCount > 0 && <small>{drpCount} 家分销商</small>}
                  </span>,
                  onOpen: () => setBreakdown({
                    view: moneyView ? 'amount' : 'count', channel: key, day: date, endDay,
                    entry: row.owner_key,
                    label: unassigned ? '未归属业务员' : label,
                  }),
                  value: moneyView ? (hasAmount ? Number(row.goods_amount) : null) : row.shipment_count,
                  text: moneyView ? (hasAmount ? rankMoney(row.goods_amount) : '—') : `${row.shipment_count} 张`,
                  note: [note, paid, missingText, row.counted_review_count ? `${row.counted_review_count} 张已计入，待核对` : ''].filter(Boolean).join(' · '),
                  unassigned,
                }
              })
            // 建单张数页也带上金额合计（2026-12-11 主人要求）：线下和供销均展示扣减售后后的业绩。
            // 合计后面标出没算进金额的单数：只看总额的人不会去读每行小字，容易把
            // 「已算出来的钱」当成全额（2026-12-12 主人反馈）。
            const missingTotal = rows.reduce((sum, r) => sum
              + (r.no_price_count ?? 0), 0)
            const reviews = rows.reduce((sum, r) => sum + (r.counted_review_count ?? 0), 0)
            const summary = activeView === 'customers' ? amountLabel
              : [`${count} 张出库单`, amount ? `${amountLabel} ${rankMoney(amount)}` : '',
                 missingTotal > 0 ? `其中 ${missingTotal} ${isSupply ? '单' : '张'}金额未计入` : '',
                 reviews ? `${reviews} 张已计入，待核对` : '',
                ].filter(Boolean).join(' · ')
            return <RankGroup key={`${activeView}-${date}-${key}`} title={title} tone={tone} summary={summary}
              rows={[...entries.filter(row => !row.unassigned), ...entries.filter(row => row.unassigned)]} empty="暂无建单数据" />
          })}
        </div>
      )}
      {breakdown && <ShipmentClaimQueue key={[date, endDay, breakdown.channel, breakdown.view, breakdown.entry].join(":")} breakdown={breakdown}
        initial={{ kind: breakdown.view === 'customers' ? 'customer' : 'owner', channel: breakdown.channel, day: breakdown.day }}
        onClose={() => setBreakdown(null)} />}
    </SectionCard>
  )
}

const teamOrderDisplay = (value: string | null | undefined) =>
  value === null ? '待核实' : value === undefined ? '—' : formatMoney(value, 'CNY')

export function TeamOverview() {
  const navigate = useNavigate()
  const { can } = usePermissions()
  const canViewCustomers = can('customer:view')
  const canViewTasks = can('task:view')
  const viewer = useAuthStore(state => state.user)
  const teamQuery = useQuery({
    queryKey: ['dashboard-team', viewer?.id, viewer?.data_scope, viewer?.department, viewer?.roles, viewer?.permissions],
    queryFn: getTeamSummary, enabled: canViewCustomers,
  })
  const team = teamQuery.data
  const disabled = team?.disabled_members
  const disabledMembers = disabled && ((disabled.todo_count ?? 0) > 0 || disabled.month_order_amount !== undefined)
    ? disabled : null
  const isTeamView = canViewCustomers && Boolean(team?.is_team_view)
  if (teamQuery.isPending) return <p>加载中…</p>
  if (teamQuery.isError) return <p role="alert">团队概览加载失败</p>
  return <>
      {isTeamView && team && (
        <SectionCard style={{ marginBottom: 16 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 14 }}>
            <div style={{ fontWeight: 600 }}>
              团队概览
              <span style={{ marginLeft: 8, color: 'var(--crm-text-3)', fontSize: 12, fontWeight: 400 }}>
                {team.member_count} 名成员 ·{' '}
                {(
                  {
                    department: '本部门',
                    department_and_sub: '本部门及下级',
                    all: '全部',
                  } as Record<string, string>
                )[team.data_scope] ?? team.data_scope}
              </span>
            </div>
          </div>

          {/* kpi-inline：这四格是"一张卡里的统计"，不是四张卡（2026-11-21 巡检） */}
          <KpiStrip
            className="kpi-grid kpi-cols-4 kpi-inline"
            tintValues={false}
            items={[
              ...(canViewTasks ? [{
                label: '团队待办',
                value: team.team_task_count ?? 0,
                hint: `逾期 ${team.team_overdue_count ?? 0} 项`,
                tone: (team.team_overdue_count ?? 0) > 0 ? 'error' : 'default',
              } satisfies KpiItem] : []),
              {
                label: '公海客户',
                value: team.unassigned_customer_count ?? 0,
                hint: '暂无跟进人',
                onClick: () => navigate('/customers?scope=pool'),
              },
              ...(team.month_order_amount !== undefined ? [{
                label: '本月团队销售业绩',
                value: teamOrderDisplay(team.month_order_amount),
                hint: team.month_order_unverified ? `${team.month_order_unverified} 单金额待核，未计入` : '按出库单建单月统计，含已核实调账和售后扣减',
              } satisfies KpiItem] : []),
            ]}
          />

          {/* 成员明细：谁忙、谁逾期、谁没跟客户 */}
          <div style={{ marginTop: 18 }}>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 10 }}>成员明细</div>
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }} className="team-table">
              <thead>
                <tr style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                  {/* 数字列给固定宽：整表只有 5 列，不给宽度就会五等分，
                      「待跟进客户」占 170px 只放一个数，中间空得厉害 */}
                  {/* 列宽按比例给：原来是「成员」列不设宽、把剩下的 670px 全吃了，
                      右边四个数字列挤在 480px 里，一左一右失衡（2026-11-21 巡检）。 */}
                  <th style={{ textAlign: 'left', padding: '6px 12px', fontWeight: 500, width: '32%' }}>成员</th>
                  {canViewTasks && <th style={{ textAlign: 'right', padding: '6px 12px', fontWeight: 500, width: '17%' }}>待办</th>}
                  {canViewTasks && <th style={{ textAlign: 'right', padding: '6px 12px', fontWeight: 500, width: '17%' }}>逾期</th>}
                  <th style={{ textAlign: 'right', padding: '6px 12px', fontWeight: 500, width: '17%' }}>
                    待跟进客户
                  </th>
                  {/* 金额列挂 .cell-right：2246 行那条「原生表格一律居中」的
                      !important 规则会把这里的内联右对齐压掉（2026-11-19 实测
                      computed 仍是 center），必须靠 index.css 里同名的豁免拿回来。 */}
                  {team.month_order_amount !== undefined && <th className="cell-right" style={{ textAlign: 'right', padding: '6px 12px', fontWeight: 500, width: '17%' }}>
                    本月销售业绩
                  </th>}
                </tr>
              </thead>
              <tbody>
                {(team.members ?? []).map((member) => (
                  <tr key={member.user_id} style={{ borderTop: '1px solid var(--crm-surface-high)' }}>
                    <td style={{ padding: '8px 12px' }}>{member.name}</td>
                    {canViewTasks && <td style={{ textAlign: 'right', padding: '8px 12px' }}>{member.todo_count}</td>}
                    {canViewTasks && <td
                      style={{
                        textAlign: 'right',
                        padding: '8px 12px',
                        color: (member.overdue_count ?? 0) > 0 ? 'var(--crm-error)' : undefined,
                      }}
                    >
                      {member.overdue_count}
                    </td>}
                    <td
                      style={{
                        textAlign: 'right',
                        padding: '8px 12px',
                        color: member.stale_customer_count > 0 ? 'var(--crm-warning)' : undefined,
                      }}
                    >
                      {member.stale_customer_count}
                    </td>
                    {team.month_order_amount !== undefined && <td className="cell-right" style={{ textAlign: 'right', padding: '8px 12px' }}>
                      {teamOrderDisplay(member.month_order_amount)}
                    </td>}
                  </tr>
                ))}
                {disabledMembers && (
                  <tr style={{ borderTop: '1px solid var(--crm-surface-high)', fontWeight: 600 }}>
                    <th scope="row" style={{ padding: '8px 12px' }}>停用员工合计</th>
                    {canViewTasks && <td style={{ padding: '8px 12px' }}>{disabledMembers.todo_count}</td>}
                    {canViewTasks && <td
                      style={{
                        padding: '8px 12px',
                        color: (disabledMembers.overdue_count ?? 0) > 0 ? 'var(--crm-error)' : undefined,
                      }}
                    >
                      {disabledMembers.overdue_count}
                    </td>}
                    <td style={{ padding: '8px 12px' }}>—</td>
                    {team.month_order_amount !== undefined && <td className="cell-right" style={{ textAlign: 'right', padding: '8px 12px' }}>
                      {teamOrderDisplay(disabledMembers.month_order_amount === undefined ? '0.00' : disabledMembers.month_order_amount)}
                    </td>}
                  </tr>
                )}
                {team.unattributed_month_order_amount !== undefined && (
                  <tr style={{ borderTop: '1px solid var(--crm-surface-high)' }}>
                    <th scope="row" style={{ padding: '8px 12px' }}>业务员待归属</th>
                    <td colSpan={canViewTasks ? 3 : 1} />
                    <td className="cell-right" style={{ padding: '8px 12px' }}>{teamOrderDisplay(team.unattributed_month_order_amount)}</td>
                  </tr>
                )}
                {(team.members ?? []).length === 0 && !disabledMembers && team.unattributed_month_order_amount === undefined && (
                  <tr>
                    <td colSpan={2 + (canViewTasks ? 2 : 0) + (team.month_order_amount !== undefined ? 1 : 0)} style={{ padding: '12px 0', color: 'var(--crm-text-3)' }}>
                      数据范围内没有成员
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </SectionCard>
      )}
  </>
}
