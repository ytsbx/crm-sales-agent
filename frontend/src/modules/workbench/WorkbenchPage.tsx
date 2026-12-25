import { OrderReview } from '../order/PurchaseSignals'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { customerLevelLabel } from '../../shared/customer-level'
import { formatBeijingDate, formatBeijingDateTime, formatBeijingClock, formatBeijingWeekdayCN } from '../../shared/beijing-time'
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  IconTickCircle,
  IconRefresh,
} from '@douyinfe/semi-icons'
import { Banner, Button, Checkbox, Popconfirm, SideSheet, Tag, Toast } from '@douyinfe/semi-ui'
import { Link, useNavigate } from 'react-router-dom'

import {
  getStaleCustomers,
  getDashboardActivities,
  getDashboardSummary,
  getDashboardTasks,
  getTeamSummary,
  type DashboardTask,
} from '../../shared/api/analytics'
import MaskedContact from '../../shared/components/MaskedContact'
import PageHeader from '../../shared/components/PageHeader'
import './workbench-summary.css'
import GroupHead from '../../shared/components/SectionGroupHead'
import KpiStrip, { type KpiItem } from '../../shared/components/KpiStrip'
import SectionCard from '../../shared/components/SectionCard'
import { AUDIT_ACTION_LABEL } from '../../shared/audit-labels'
import { ShipmentBoardCard, boardKey } from '../analytics/SalesBoard'
import { useAuthStore } from '../../shared/store/auth'
import { usePermissions } from '../../shared/hooks/permissions'

const PRIORITY_LABEL: Record<string, string> = { high: '高优先级', normal: '普通', low: '低' }

const money = (value?: number | null) => value == null ? '—' : `¥${value.toLocaleString('zh-CN', { maximumFractionDigits: 2 })}`
function greeting() {
  const hour = Number(formatBeijingClock(new Date(), { hour: '2-digit' }))
  if (hour < 6) return '凌晨好'
  if (hour < 12) return '早上好'
  if (hour < 14) return '中午好'
  if (hour < 18) return '下午好'
  return '晚上好'
}

export default function WorkbenchPage() {
  /** 正在提交"完成"的任务 id：用于禁用勾选框，防连点重复请求 */
  const [completingId, setCompletingId] = useState<number | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [lastRefreshAt, setLastRefreshAt] = useState<Date>()

  const navigate = useNavigate()
  const user = useAuthStore((state) => state.user)
  const { can } = usePermissions()
  const canViewCustomers = can('customer:view')
  const canViewTasks = can('task:view')
  const summaryQuery = useQuery({ queryKey: ['dashboard-summary'], queryFn: getDashboardSummary, enabled: canViewCustomers })
  const tasksQuery = useQuery({ queryKey: ['dashboard-tasks'], queryFn: getDashboardTasks, enabled: canViewCustomers })
  const activitiesQuery = useQuery({
    queryKey: ['dashboard-activities'],
    queryFn: () => getDashboardActivities(6),
    enabled: canViewCustomers,
  })
  // PRD §4.2 主管视图：数据范围是 self 的人会拿到 is_team_view=false
  const teamQuery = useQuery({ queryKey: ['dashboard-team'], queryFn: getTeamSummary, enabled: canViewCustomers })

  const summary = summaryQuery.data
  const team = teamQuery.data
  const tasks = tasksQuery.data ?? []
  const activities = activitiesQuery.data ?? []

  const today = new Date()
  // 出库单次日才同步齐，工作台的出货业绩固定看"昨天"
  const yesterday = new Date(today.getTime() - 24 * 60 * 60 * 1000)

  // 待跟进客户清单抽屉（审查指出：卡片只报数、看不到是哪几个）
  const [staleOpen, setStaleOpen] = useState(false)
  const day = formatBeijingDate(yesterday)
  const month = formatBeijingDate(today).slice(0, 7)
  const monthStart = `${Number(month.slice(5))}月1日`
  const salesPeriod = !day.startsWith(month)
    ? '本月首日，明日开始统计'
    : day.endsWith('-01') ? monthStart : `${monthStart}–${Number(day.slice(5, 7))}月${Number(day.slice(8))}日`
  const client = useQueryClient()
  const [stalePage, setStalePage] = useState(1)
  const [stalePageSize, setStalePageSize] = useRememberedPageSize(100)
  const staleQuery = useQuery({
    queryKey: ['stale-customers', stalePage, stalePageSize],
    queryFn: () => getStaleCustomers({ page: stalePage, page_size: stalePageSize }),
    enabled: staleOpen && canViewCustomers,
  })

  const refreshWorkbench = async () => {
    setRefreshing(true)
    const requests = [
      ...(canViewCustomers ? [
        summaryQuery.refetch(), tasksQuery.refetch(),
        ...(can('order:view') ? [client.refetchQueries(
          { queryKey: boardKey(day, day), type: 'active' }, { throwOnError: true },
        )] : []),
        activitiesQuery.refetch(), teamQuery.refetch(),
      ] : []),
      ...(staleQuery.isEnabled ? [staleQuery.refetch()] : []),
    ]
    const results = await Promise.allSettled(requests)
    setRefreshing(false)
    const failed = results.filter((result) => result.status === 'rejected' || result.value?.isError).length
    if (failed === 0) {
      setLastRefreshAt(new Date())
      Toast.success('已刷新')
    } else if (failed === results.length) {
      Toast.error('工作台刷新失败，请重试')
    } else {
      Toast.warning('部分工作台数据未刷新，请重试')
    }
  }

  /* 「今日待办」原来取的是 summary.todo_count —— 那是**全团队** 11 个人的未完成待办
     之和（实测 83），卡片却叫"今日待办"，看着像我一个人今天要干 83 件。
     我自己其实只有 15 件（成员明细里那一行）。这里改成从成员明细里取"我"的那一行，
     并改名叫「我的待办」；团队口径保留在数据分析，不再重复。
     （2026-11-19 巡检，主人确认按这个改） */
  const myRow = (team?.members ?? []).find((m) => m.user_id === user?.id)

  const cards: KpiItem[] = [
    {
      label: '我的待办',
      value: String(myRow?.todo_count ?? '-'),
      hint: `逾期 ${myRow?.overdue_count ?? 0} 项`,
      tone: (myRow?.overdue_count ?? 0) > 0 ? 'error' : 'default',
      onClick: () => navigate('/tasks?mine=true&status=active'),
      href: '/tasks?mine=true&status=active&overdue=true',
    },
    {
      label: '待跟进客户',
      value: String(summary?.stale_customer_count ?? '-'),
      help: '查看超过设定天数无跟进或业务进展的客户',
      hint: summary?.stale_customer_days ? `在途业务连续 ${summary.stale_customer_days} 天无进展` : '查看跟进清单',
      tone: (summary?.stale_customer_count ?? 0) > 0 ? 'warning' : 'default',
      // ⚠️ 从前这里跳 `/customers`（不带任何筛选），而客户列表既没有「待跟进」
      // 筛选项也没有「最近跟进」列 —— 报了警却看不到是哪几个（审查指出）。
      // 现在直接打开清单抽屉，一步到位。
      onClick: () => { setStalePage(1); setStaleOpen(true) },
    },
    {
      // 名字从「待审批报价」改成「待我审批」：下面团队概览原来也有一张同名的 1，
      // 两张卡摆在同一屏、数字一样，看着像重复计数。这里明确是"轮到我处理的"。
      label: '待我审批',
      value: String(summary?.pending_approval_count ?? '-'),
      hint: '查看待审批事项',
      tone: (summary?.pending_approval_count ?? 0) > 0 ? 'warning' : 'default',
      onClick: () => navigate('/approvals'),
    },
  ]
  if (can('order:view')) cards.push({
    label: '本月销售业绩（截至昨日）',
    value: money(summary?.jst_month?.amount),
    help: '统计本月1日至昨天，今日新单次日计入。按出库单建单月统计，分批不重复，采用核实后的调账金额，确认退款扣回原销售月。'
      + (summary?.performance_updated_at ? `系统更新时间为 ${formatBeijingDateTime(summary.performance_updated_at)}（北京时间）。` : ''),
    hint: summary?.jst_month
      ? [`已计 ${summary.jst_month.count.toLocaleString('zh-CN')} 笔`,
         summary.jst_month.missing ? `${summary.jst_month.missing} 笔待核` : '', salesPeriod].filter(Boolean).join(' · ')
      : '—',
    tone: summary?.jst_month?.missing ? 'warning' : 'primary',
    onClick: () => navigate('/analytics?month=' + month),
  })

  return (
    <div className="page-container">
      {/* 含外币、未折算的提醒（兜底）。
          业务口径本是"只做国内、币种固定人民币"，服务层也加了闸，所以正常情况下
          这块**根本不出现**。它是给"万一"准备的：外币金额与人民币直接相加得到的
          数字是错的，但页面上看不出来 —— 宁可明说"可能不准"，也不静默出错数。
          数据来自报表接口的 `currency_warnings`（见 shared/api/analytics.ts）。 */}
      {canViewCustomers && (summary?.currency_warnings ?? []).map((note) => (
        <div key={note} style={{ marginBottom: 14 }}>
          <Banner
            type="warning"
            closeIcon={null}
            description={note}
            title="汇总里含外币金额"
          />
        </div>
      ))}
      {/* 问候：复用全站页面头，标题字号与右侧操作区的间距跟其他页面同一套刻度。
          wb-greeting 只用来接住窄屏纵向堆叠那条老规则，不自带视觉。 */}
      <PageHeader
        className="wb-greeting"
        title={
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 'var(--crm-space-2)' }}>
            {greeting()}，{user?.name ?? ''}
            <span className="chip chip-primary">
              {user?.department ?? '未分配部门'} ·{' '}
              {(
                {
                  admin: '管理员',
                  sales_manager: '销售主管',
                  salesperson: '业务员',
                  finance: '财务',
                } as Record<string, string>
              )[user?.roles?.[0] ?? ''] ?? '无角色'}
            </span>
          </span>
        }
        subtitle={`${formatBeijingDate(today)} ${formatBeijingWeekdayCN(today)}`}
        extra={
          <>
            {lastRefreshAt && <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              上次完整刷新：{formatBeijingClock(lastRefreshAt, { hour: '2-digit', minute: '2-digit' })}
            </span>}
            {(canViewCustomers) && <Button
              aria-label="刷新工作台"
              loading={refreshing}
              icon={<IconRefresh />}
              onClick={() => void refreshWorkbench()}
            />}
            {can('lead:view') && can('lead:create') && <Button type="primary" theme="outline" onClick={() => navigate('/leads?new=1')}>
              新建线索
            </Button>}
          </>
        }
      />

      <div className="workbench-body">
      {!canViewCustomers && <Banner closeIcon={null} type="info"
        description="当前账号无客户查看权限"
      />}
      {canViewCustomers && <><GroupHead
        index="01"
        title="今日概览"
        primary
      />
      {summaryQuery.isError && (
        <Banner type="warning" fullMode={false} closeIcon={null} title="工作台概览加载失败"
          description={<Button size="small" theme="borderless" loading={summaryQuery.isFetching}
            onClick={() => void summaryQuery.refetch()}>重试</Button>} />
      )}
      {/* 工作台 KPI 卡：与列表页/分析页共用一套；数值保持黑色，颜色只给状态标签（主人选甲） */}
      <KpiStrip
        items={cards}
        className={`kpi-grid wb-overview kpi-cols-${cards.length}`}
        tintValues={false}
        style={{ marginTop: 'var(--crm-space-2)' }}
      />

      {can('order:view') && <div className="wb-board-wrap">
        <ShipmentBoardCard key={day} date={day} endDay={day} yesterday />
      </div>}</>}
      {(canViewCustomers || canViewTasks) && <><GroupHead index="02" title="任务与动态"  />
      {/* 待办 / 重点商机 / 日程与 AI */}
      <div className="wb-active-grid" style={{ marginTop: 'var(--crm-space-2)' }}>
        {(canViewCustomers || canViewTasks) && <SectionCard>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 12 }}>
            <span className="card-title">我的待办任务</span>
            {canViewTasks && <Link to="/tasks" style={{ fontSize: 12, color: 'var(--crm-primary)' }}>
              查看任务
            </Link>}
          </div>
          {can('order:view') && <OrderReview canClaim={can('customer:update') || can('customer:assign')}
            canReview={can('quote:view') && can('order:manage')} />}
          <div style={{ display: 'grid', gap: 10 }}>
            {canViewCustomers && tasks.slice(0, 5).map((task: DashboardTask) => (
              <div
                key={task.id}
                style={{
                  display: 'flex',
                  gap: 10,
                  alignItems: 'flex-start',
                  padding: 12,
                  border: '1px solid var(--crm-surface-high)',
                  borderRadius: 'var(--crm-radius-sm)',
                }}
              >
                {can('task:manage') && <Popconfirm
                  title={`确认完成「${task.title}」？`}
                  content="完成后任务会从未完成列表中移除"
                  disabled={completingId === task.id}
                  onConfirm={async () => {
                    setCompletingId(task.id)
                    try {
                      const { completeTask } = await import('../../shared/api/task')
                      await completeTask(task.id)
                      Toast.success('任务已完成')
                    } catch (error) {
                      Toast.error((error as Error).message || '完成失败，请重试')
                    } finally {
                      setCompletingId(null)
                      // 无论成败都重取：成功要更新列表，失败要让勾回到真实状态
                      void tasksQuery.refetch()
                      void summaryQuery.refetch()
                    }
                  }}
                >
                  {/* 勾选只打开确认框；状态以服务端为准，请求失败不显示完成。 */}
                  <span style={{ display: 'inline-flex' }}>
                    <Checkbox checked={false} disabled={completingId === task.id} aria-label={`完成任务：${task.title}`} />
                  </span>
                </Popconfirm>}
                <div style={{ minWidth: 0, flex: 1 }}>
                  <div style={{ fontSize: 13, lineHeight: 1.5 }}>{task.title}</div>
                  <div style={{ display: 'flex', gap: 8, marginTop: 8, alignItems: 'center' }}>
                    <span className={task.priority === 'high' ? 'chip chip-warning' : 'chip'}>
                      {PRIORITY_LABEL[task.priority] ?? task.priority}
                    </span>
                    {task.due_at && (
                      <span style={{ fontSize: 12, color: task.overdue ? 'var(--crm-error)' : 'var(--crm-text-3)' }}>
                        {/* 到期时间同上：一律 2026-11-16 16:38，不再 `11/16 16:38` */}
                        {formatBeijingDateTime(task.due_at)}
                        {task.overdue ? '（已逾期）' : ''}
                      </span>
                    )}
                  </div>
                </div>
              </div>
            ))}
            {canViewCustomers && tasksQuery.isSuccess && tasks.length === 0 && (
              <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>暂无其他销售任务</div>
            )}
            {!canViewCustomers && (
              <div className="workflow-guide">
                无客户查看权限，<Link to="/tasks">去「销售任务」</Link>查看自己的待办
              </div>
            )}
          </div>
        </SectionCard>}
        {canViewCustomers && (
        <SectionCard>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 12 }}>
            <span className="card-title">团队与业务动态</span>
          </div>
          {/* 动态卡在两个断点下会横跨整行，一行一条会剩半张白纸。
              网格按 280px 最小列宽自动分列：宽时三列、三栏布局时一列。 */}
          <div className="activity-list">
            {activities.map((row) => (
              <div key={row.id} style={{ display: 'flex', gap: 10 }}>
                {/* 头像方块去掉了（2026-11-17）：26px 灰色小方块里放操作人姓名的第一个字，
                    一个方框包一个字，既不像头像也不提供任何信息。
                    操作人本身就在下一行加粗显示，直接去掉更干净。 */}
                <div style={{ minWidth: 0 }}>
                  <div style={{ fontSize: 13 }}>
                    <span style={{ fontWeight: 600 }}>{row.operator}</span> {humanizeActivityTitle(row.title)}
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--crm-text-3)', marginTop: 2 }}>
                    {/* 原来是 month/day 数字，zh-CN 输出 `11/16 16:38`；
                        站内其它页都是 `2026-11-16`，统一成 YYYY-MM-DD HH:mm */}
                    {formatBeijingDateTime(row.at)}
                  </div>
                </div>
              </div>
            ))}
            {activitiesQuery.isError && (
              <div role="alert">
                业务动态加载失败
                <Button size="small" theme="borderless" loading={activitiesQuery.isFetching}
                  onClick={() => void activitiesQuery.refetch()}>重试</Button>
              </div>
            )}
            {activitiesQuery.isSuccess && activities.length === 0 && <div style={{ color: 'var(--crm-text-3)' }}>暂无动态</div>}
          </div>
        </SectionCard>)}
      </div></>}
      </div>
      {/* 待跟进客户清单（审查指出：卡片只报数、点进去看不到是哪几个）。
          口径与卡片数字**同源**（同一个 `/dashboard/stale-customers` 背后的条件），
          所以不会出现"卡片说 2 个、这里列出 3 个"。 */}
      <SideSheet
        title={`待跟进客户${staleQuery.data ? `（${staleQuery.data.total} 个）` : ''}`}
        visible={staleOpen && canViewCustomers}
        onCancel={() => setStaleOpen(false)}
        width="min(580px, 100vw)"
      >
        <div className="wb-follow">
          {staleQuery.isPending ? <div role="status">正在加载…</div> : staleQuery.isError ? (
            <Banner type="warning" closeIcon={null} title="客户列表加载失败"
              description={<Button size="small" loading={staleQuery.isFetching}
                onClick={() => void staleQuery.refetch()}>重试</Button>} />
          ) : staleQuery.data.total === 0 ? (
            <div className="wb-follow-empty" role="status">
              <IconTickCircle size="extra-large" />
              <strong>暂无待跟进客户</strong>
            </div>
          ) : (
            <div className="wb-follow-caption">有在途业务，且超过 {staleQuery.data.days} 天无进展</div>
          )}
          {staleQuery.isSuccess && (staleQuery.data?.items ?? []).map((row) => (
            <div
              key={row.id}
              className="workbench-stale-item"
            >
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                  <Link to={`/customers/${row.id}`} style={{ fontWeight: 500 }}>
                    {row.name}
                  </Link>
                  {row.level && <Tag size="small">{customerLevelLabel(row.level)}</Tag>}
                  <Tag size="small" color={row.days_since === null ? 'red' : 'orange'}>
                    {row.days_since === null ? '暂无活动时间记录' : `${row.days_since} 天无有效活动`}
                  </Tag>
                </div>
                <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-text-2)' }}>
                  跟进人：{(row.followers ?? []).map((item) => item.name).join('、') || '（无）'}
                  {row.contact_name ? ' · 联系人：' : ''}
                  {row.contact_name}
                  {row.contact_name && row.contact_phone ? (
                    <>
                      （<MaskedContact value={row.contact_phone} />）
                    </>
                  ) : null}
                  {row.next_followup_at
                    ? ` · 约定下次跟进：${formatBeijingDate(row.next_followup_at)}`
                    : ''}
                </div>
              </div>
              {/* 直接跳到该客户的跟进页签，落地就能记录 */}
              <Link to={`/customers/${row.id}?tab=followups`}>
                <Button size="small" theme="outline" type="primary">
                  记录跟进
                </Button>
              </Link>
            </div>
          ))}
          {staleQuery.isSuccess && staleQuery.data.total > 0 && (
            <AppPagination
              page={stalePage}
              pageSize={stalePageSize}
              total={staleQuery.data.total}
              showTotal
              onPageChange={setStalePage}
              onPageSizeChange={(size: number) => { setStalePageSize(size); setStalePage(1) }}
            />
          )}
        </div>
      </SideSheet>
    </div>
  )
}


/**
 * 业务动态的标题说人话（2026-11-17 视觉审视 V-01）。
 * 后端把「动作码 + 对象」直接拼在一起下发，例如
 * `open_customer_duplicate_cases客户`、`create_quote记录`：
 * 非技术同事看到的是一串英文加中文硬拼。
 * 这里拿审计日志那张已经维护好的动作中文表（156 条）做前缀匹配，
 * 认得的就翻成中文、认不得的原样保留 —— 不改后端、不改数据。
 */
const ACTIVITY_ACTION_CODES = Object.keys(AUDIT_ACTION_LABEL).sort((a, b) => b.length - a.length)

function humanizeActivityTitle(title: string): string {
  const code = ACTIVITY_ACTION_CODES.find((item) =>
    title.startsWith(item) && !/[A-Za-z0-9_]/.test(title.charAt(item.length)))
  if (!code) return title
  const rest = title.slice(code.length).trim().replace(/^记录/, '').trim()
  const label = AUDIT_ACTION_LABEL[code]
  return rest ? `${label} · ${rest}` : label
}
