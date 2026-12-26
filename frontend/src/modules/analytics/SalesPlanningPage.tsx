import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, Modal, Toast } from '@douyinfe/semi-ui'
import { formatBeijingDate } from '../../shared/beijing-time'
import { formatMoney } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import { actOnPlan, generatePlan, loadGoals, loadMyGoal, loadGoalDetails, loadPlans, saveGoal, savePlan, type GoalRow, type PlanItem, type WeekPlan } from './planning-api'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import HelpTip from '../../shared/components/HelpTip'
import './sales-planning.css'

const statusLabels = { draft: '草稿', pending: '待主管确认', issued: '已派发' }
const taskLabels: Record<string, string> = { pending: '待处理', doing: '处理中', done: '已完成', cancelled: '已取消', unavailable: '任务已转交或不可用' }
const eventLabels: Record<string, string> = { edit: '修改', regenerate: '重新生成', submit: '提交审核', return: '退回', issue: '确认派发', revise: '创建调整版' }
const currentDay = () => formatBeijingDate(new Date()).slice(0, 10)
function weekOf(day: string) {
  const value = new Date(`${day}T12:00:00Z`)
  value.setUTCDate(value.getUTCDate() - ((value.getUTCDay() + 6) % 7))
  return value.toISOString().slice(0, 10)
}
function endOfWeek(week: string) {
  const value = new Date(`${week}T12:00:00Z`)
  value.setUTCDate(value.getUTCDate() + 6)
  return value.toISOString().slice(0, 10)
}
const cny = (value: string | null) => value === null ? '未设置' : formatMoney(value, 'CNY')
const failure = (error: unknown) => Toast.error(error instanceof Error ? error.message : '操作失败，请重试')

function GoalDetails({ row, viewer }: { row: GoalRow; viewer?: number }) {
  const [page, setPage] = useState(1)
  const [size, setSize] = useRememberedPageSize()
  const query = useQuery({
    queryKey: ['sales-planning', row.period, viewer, 'details', row.user_id],
    queryFn: ({ signal }) => loadGoalDetails(row.period, row.user_id, signal),
  })
  if (query.isError) return <p role="alert">明细加载失败 <Button onClick={() => void query.refetch()}>重试</Button></p>
  if (!query.data) return <p role="status">正在加载业绩明细</p>
  if (!query.data.length) return <p role="status">本月暂无计入业绩的出库单</p>
  const current = Math.min(page, Math.ceil(query.data.length / size))
  return <>
    <div className="sales-plan-detail-table" key={current + '-' + size}><table>
      <thead><tr><th>出库单号</th><th>建单日期</th><th>状态</th><th>计入金额</th></tr></thead>
      <tbody>{query.data.slice((current - 1) * size, current * size).map(item => <tr key={item.io_id}>
        <td>{item.io_id}</td><td>{formatBeijingDate(item.created_date)}</td>
        <td>{item.status === 'Confirmed' ? '已确认' : item.status === 'WaitConfirm' ? '待出库' : item.status}</td>
        <td>{item.amount === null ? item.amount_note ?? '金额待补齐' :
          <>{cny(item.amount)}{item.amount_note && <div>{item.amount_note}</div>}</>}</td>
      </tr>)}</tbody>
    </table></div>
    <AppPagination total={query.data.length} page={current} pageSize={size} onPageChange={setPage}
      onPageSizeChange={value => { setPage(1); setSize(value) }} />
  </>
}

export function PersonalGoal() {
  const id = useAuthStore(state => state.user?.id)
  const month = currentDay().slice(0, 7)
  const { data: row } = useQuery({ queryKey: ['sales-planning', month, id, 'mine'],
    queryFn: ({ signal }) => loadMyGoal(month, signal), enabled: !!id })
  if (!id || !row || row.user_id !== id) return null
  const rate = row.complete && !row.attribution_pending ? row.achievement : null
  return <Link className="sales-personal-goal" to={'/tasks?view=goals&month=' + month}>
    <span>我的月度目标<small>{Number(month.slice(5))} 月</small><strong>{cny(row.target_amount)}</strong></span>
    <span>已计业绩<strong>{cny(row.known_amount)}</strong></span>
    <span>目标差额<strong>{row.target_amount == null ? '—' : rate == null || row.remaining_amount == null ? '待核实' : cny(row.remaining_amount)}</strong></span>
    <span className="sales-goal-rate">达成率<b>{row.target_amount == null ? '—' : rate == null ? '待核实' : (rate * 100).toFixed(1) + '%'}</b>
      <span aria-hidden="true"><i style={{width: Math.min(100, Math.max(0, (rate ?? 0) * 100)) + '%'}} /></span>
    </span>
    <span>查看目标 →</span>
  </Link>
}

export default function SalesPlanningPage({initialMonth, tab = 'goals', onTabChange, readOnly = false}: {
  initialMonth?: string
  tab?: 'goals' | 'weeks'
  onTabChange?: (tab: 'weeks') => void
  readOnly?: boolean
}) {
  const { can } = usePermissions()
  const me = useAuthStore(state => state.user)
  const queryClient = useQueryClient()
  const [period, setPeriod] = useState(initialMonth ?? currentDay().slice(0, 7))
  const [params, setParams] = useSearchParams()
  const selectedDay = params.get('week') ?? ''
  const week = weekOf(/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(selectedDay) &&
    Number.isFinite(Date.parse(selectedDay)) ? selectedDay : currentDay())
  const setWeek = (day: string) => {
    const next = new URLSearchParams(params)
    next.set('week', day)
    setParams(next, { replace: true })
  }
  const [owner, setOwner] = useState(String(me?.id ?? ''))
  const [goal, setGoal] = useState<{ scope: string; amount: string; row?: GoalRow } | null>(null)
  const [editor, setEditor] = useState<{ plan: WeekPlan; items: PlanItem[] } | null>(null)
  const [details, setDetails] = useState<GoalRow | null>(null)
  const [review, setReview] = useState<{ plan: WeekPlan; action: 'issue' | 'return'; note: string } | null>(null)
  const goals = useQuery({ queryKey: ['sales-planning', period, me?.id], queryFn: ({ signal }) => loadGoals(period, signal), enabled: tab === 'goals' && /^\d{4}-\d{2}$/.test(period) })
  const plans = useQuery({ queryKey: ['sales-plans', week, me?.id, 'with-people'], queryFn: ({ signal }) => loadPlans(week, signal), enabled: tab === 'weeks' && can('task:view') && /^\d{4}-\d{2}-\d{2}$/.test(week) })
  const selectedPlan = plans.data?.plans.find(plan => plan.owner_id === Number(owner))
  const active = tab === 'weeks' ? plans : goals
  const manager = !readOnly && !!active.data?.can_manage
  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['sales-planning'] }),
      queryClient.invalidateQueries({ queryKey: ['sales-plans'] }),
      queryClient.invalidateQueries({ queryKey: ['tasks'] }),
      queryClient.invalidateQueries({ queryKey: ['dashboard-tasks'] }),
    ])
  }
  const saveGoalMutation = useMutation({
    mutationFn: async () => {
      if (!goal || !/^\d+(\.\d{1,2})?$/.test(goal.amount)) throw new Error('请输入非负金额，最多两位小数')
      const [kind, id] = goal.scope.split(':')
      return saveGoal({ period, amount: goal.amount, user_id: kind === 'person' ? Number(id) : null,
        department_id: kind === 'department' ? Number(id) : null,
        expected_updated_at: goal.row?.updated_at ?? undefined })
    },
    onSuccess: async result => { setGoal(null); await refresh(); Toast.success(result.plan_note ?? '月目标已保存') }, onError: failure,
  })
  const generate = useMutation({
    mutationFn: (plan?: WeekPlan) => generatePlan({ owner_id: plan?.owner_id ?? Number(owner), week_start: week, expected_version: plan?.version }),
    onSuccess: async result => { await refresh(); if (result.status === 'draft') setEditor({ plan: result, items: result.items }); onTabChange?.('weeks') }, onError: failure,
  })
  const save = useMutation({ mutationFn: async () => {
    if (!editor) throw new Error('请先打开计划')
    const amount = editor.plan.weekly_amount?.trim()
    if (amount && !/^\d{1,14}(?:\.\d{1,2})?$/.test(amount)) throw new Error('周目标请填写非负金额，最多两位小数')
    if (editor.items.some(item => !item.title.trim())) throw new Error('请填写任务名称或删除空白任务')
    return savePlan(editor.plan, editor.items)
  }, onSuccess: async () => { setEditor(null); await refresh(); Toast.success('草稿已保存，尚未派发') }, onError: failure })
  const action = useMutation({
    mutationFn: ({ plan, verb, note }: { plan: WeekPlan; verb: 'submit' | 'return' | 'issue' | 'revise'; note?: string }) => actOnPlan(plan, verb, note),
    onSuccess: async () => { setReview(null); await refresh(); Toast.success('计划操作成功') }, onError: failure,
  })
  const openGoal = (row?: GoalRow) => setGoal({ row, amount: row?.target_amount ?? '',
    scope: row?.department_id ? `department:${row.department_id}` : row?.user_id ? `person:${row.user_id}`
      : row ? 'company' : `person:${goals.data?.people[0]?.id ?? me?.id}` })
  return <div className="sales-planning">
    {tab === 'goals' && <div className="sales-plan-toolbar">
      <input aria-label="目标月份" type="month" value={period} onChange={event => setPeriod(event.target.value)} />
      {goals.data && <span className="sales-plan-help">统计说明<HelpTip forLabel="目标统计说明"
        text={[goals.data.note, goals.data.customer_metrics_note].filter(Boolean).join(' ').replace(/。$/, '')} /></span>}
      {readOnly && <Link className="sales-goals-entry" to={'/tasks?view=goals&month=' + period}>前往月度目标 →</Link>}
      {manager && <Button theme="solid" type="primary" onClick={() => openGoal()}>设置月度目标</Button>}
    </div>}
    {tab === 'weeks' && <div className="sales-plan-toolbar">
      <label>计划所在周<input aria-label="计划所在周" type="date" value={week} onChange={event => event.target.value && setWeek(weekOf(event.target.value))} /></label>
      <span>{week} 至 {endOfWeek(week)}</span>
      {plans.data && <label>计划员工<select aria-label="计划员工" value={owner} onChange={event => setOwner(event.target.value)}>{plans.data.people.map(person => <option key={person.id} value={person.id}>{person.name}</option>)}</select></label>}
      {plans.data && can('task:manage') && !selectedPlan && <Button theme="solid" disabled={!owner || !plans.isSuccess} loading={generate.isPending} onClick={() => generate.mutate(undefined)}>制定周计划</Button>}
    </div>}
    {active.isError && <Banner type="danger" description={tab === 'weeks' ? '周计划读取失败' : '目标读取失败'} closeIcon={null}><Button onClick={() => void active.refetch()}>重试</Button></Banner>}
    {active.isPending && <p role="status">{tab === 'weeks' ? '正在读取周计划…' : '正在读取聚水潭业绩…'}</p>}
    {tab === 'goals' && goals.data && <>
        {goals.data.rows.some(row => row.attribution_pending) &&
          <div className="sales-plan-notice">部分线下订单尚未归属，个人及部门业绩仅显示已归属金额，达成率待核实</div>}
        <div className="sales-goal-table">
          <table aria-label="月度销售目标">
            <thead><tr><th>目标对象</th><th>月度目标</th><th>已计业绩</th><th>目标差额</th><th>达成率</th><th>出库单数</th><th>操作</th></tr></thead>
            <tbody>{goals.data.rows.map(row => {
              const issues = [
                row.legacy_target && '原回款目标待确认',
                row.missing_date_count > 0 && `缺建单日期 ${row.missing_date_count} 张`,
                row.missing_amount_count > 0 && `缺金额 ${row.missing_amount_count} 张`,
                row.unsupported_currency_count > 0 && `已拒绝非人民币单据 ${row.unsupported_currency_count} 张`,
              ].filter(Boolean).join(' · ')
              return <tr key={`${row.user_id}:${row.department_id}`}>
                <th scope="row">{row.user_name}{issues && <small>{issues}</small>}</th>
                <td>{row.target_amount === null ? <span>未设置</span> : cny(row.target_amount)}</td>
                <td><strong>{cny(row.known_amount)}</strong></td>
                <td>{row.remaining_amount === null ? '—' : <>{!row.complete && <span>参考 </span>}{cny(row.remaining_amount)}</>}</td>
                <td>{row.achievement == null ? (row.target_amount == null ? '—' : '待核实') : `${(row.achievement * 100).toFixed(1)}%`}</td>
                <td>{row.shipment_count}</td>
                <td><div className="sales-goal-actions">
                  {manager && <button type="button" onClick={() => openGoal(row)}>{row.target_amount === null ? '设置目标' : '修改目标'}</button>}
                  {!row.department_id && <button type="button" onClick={() => setDetails(row)}>查看明细</button>}
                  {onTabChange && row.user_id && can('task:manage') &&
                    <button type="button" onClick={() => { setOwner(String(row.user_id)); onTabChange?.('weeks') }}>安排周计划</button>}
                </div></td>
              </tr>
            })}</tbody>
          </table>
          {!goals.data.rows.length && <p className="sales-plan-empty">本月暂无目标记录</p>}
        </div>
        {goals.data.unassigned && <div className="sales-plan-summary"><strong>未归属线下单据</strong>
          <span>{goals.data.unassigned.shipment_count} 张 · 已计 {cny(goals.data.unassigned.known_amount)}
            {goals.data.unassigned.missing_date_count > 0 && ` · 缺日期 ${goals.data.unassigned.missing_date_count} 张`}</span>
          <Link to="/shipments">核对归属 →</Link></div>}
        {goals.data.supply && <div className="sales-plan-summary"><strong>供销渠道</strong>
          <span>{cny(goals.data.supply.known_amount)} · 不计入个人目标
            {goals.data.supply.missing_amount_count > 0 && ` · 缺金额 ${goals.data.supply.missing_amount_count} 笔`}
            {goals.data.supply.missing_date_count > 0 && ` · 缺日期 ${goals.data.supply.missing_date_count} 张`}</span></div>}
      </>}
    {tab === 'weeks' && plans.data && <>
        <p><span className="sales-plan-basis">周目标可单独填写。已设置个人月目标时，每周一自动生成草稿。</span></p>
        {plans.isSuccess && !selectedPlan && <p className="sales-plan-empty">{can('task:manage') ? '所选员工本周还没有计划。点击「制定周计划」，添加任务后提交主管确认，派发后可在「任务列表」查看。' : '所选员工本周暂无计划'}</p>}
        {plans.data.plans.slice().sort((a, b) => Number(b === selectedPlan) - Number(a === selectedPlan)).map(plan => <article className="sales-week-card" key={plan.id}>
          <div className="sales-plan-heading"><h3>{plans.data.people.find(person => person.id === plan.owner_id)?.name ?? `员工 ${plan.owner_id}`} · {statusLabels[plan.status]}</h3><span>第 {plan.version} 版 · 已完成 {plan.completed_count} 项</span></div>
          {plan.target_changed && <Banner type="warning" closeIcon={null} description="月目标已修改，需要更新计划依据并重新确认。原派发任务保留" />}
          <p>{plan.generation_note}</p>{plan.review_note && <p>主管意见：{plan.review_note}</p>}
          <div className="sales-plan-snapshots"><span>本周销售目标 · {plan.weekly_amount ? cny(plan.weekly_amount) : '未设置'}</span>{Object.entries(plan.target_snapshot).map(([month, snapshot]) => <span key={month}>{month} 月目标 {cny(snapshot.target_amount)} · 制定时还差 {cny(snapshot.remaining_amount)}{!snapshot.complete ? '（待补齐）' : ''}</span>)}</div>
          <ol className="sales-plan-items">{plan.items.map(item => <li key={item.id}>
            <span className="sales-plan-day">{item.due_date.slice(5)}</span><div><strong>{item.title}</strong><p>{item.reason}</p></div>
            {item.restricted || item.task_status === 'unavailable' ? <span>任务不可用</span> : item.task_id
              ? <Link to={`/tasks?planTask=${item.task_id}`}>{taskLabels[item.task_status ?? ''] ?? '查看任务'} →</Link>
              : <span>待审核派发</span>}
          </li>)}</ol>
          <div className="sales-plan-card-actions">
            {can('task:manage') && (plan.status === 'draft' || (plan.status === 'pending' && manager)) && <Button onClick={() => setEditor({ plan, items: plan.items.map(item => ({ ...item })) })}>编辑计划</Button>}
            {can('task:manage') && plan.status === 'draft' && <><Button loading={generate.isPending} onClick={() => generate.mutate(plan)}>重新生成草稿</Button><Button disabled={!plan.items.length || plan.target_changed} loading={action.isPending} onClick={() => action.mutate({ plan, verb: 'submit' })}>提交主管确认</Button></>}
            {manager && plan.status === 'pending' && <><Button onClick={() => setReview({ plan, action: 'return', note: '' })}>退回修改</Button><Button type="primary" theme="solid" disabled={plan.target_changed} onClick={() => setReview({ plan, action: 'issue', note: '' })}>确认并派发</Button></>}
            {manager && plan.status === 'issued' && <Button loading={action.isPending} onClick={() => action.mutate({ plan, verb: 'revise' })}>新建调整版</Button>}
          </div>
          {!!plan.history.length && <details><summary>查看审核与修改记录</summary>{plan.history.map((event, index) => <p key={index}>第 {event.version} 版 · {eventLabels[event.action] ?? event.action} · {formatBeijingDate(event.at)}</p>)}</details>}
        </article>)}
    </>}
    <Modal title="设置聚水潭月度业绩目标" visible={goal !== null} onCancel={() => setGoal(null)}
      confirmLoading={saveGoalMutation.isPending} onOk={() => saveGoalMutation.mutate()} okText="保存目标" width={560}>
      {goal && <div className="sales-plan-form"><p>{period} · 按有效出库单建单日统计线下业务金额，供销渠道单列</p>
        <label>目标对象<select aria-label="目标对象" disabled={!!goal.row} value={goal.scope} onChange={event => setGoal({ ...goal, scope: event.target.value })}>
          {goals.data?.can_set_company && <option value="company">全公司（线下业务）</option>}
          {goals.data?.departments.map(department => <option key={`d${department.id}`} value={`department:${department.id}`}>部门：{department.name}</option>)}
          {goals.data?.people.map(person => <option key={person.id} value={`person:${person.id}`}>{person.name}</option>)}
        </select></label>
        <label>月目标金额（元）<input aria-label="月目标金额" inputMode="decimal" value={goal.amount} onChange={event => setGoal({ ...goal, amount: event.target.value })} /></label>
        <p>原新客、老客目标保留，待历史数据核全后再启用相关达成率</p>
      </div>}
    </Modal>
    <Modal title={`编辑周计划 · ${active.data?.people.find(p => p.id === editor?.plan.owner_id)?.name ?? ''} ${editor?.plan.week_start ?? ''}`} visible={editor !== null} onCancel={() => setEditor(null)} width={1000}
      confirmLoading={save.isPending} okButtonProps={{ disabled: editor?.items.some(item => item.restricted) }} onOk={() => save.mutate()} okText="保存计划" className="sales-plan-edit-modal">
      {editor && <div className="sales-plan-form"><label>本周销售目标（元，选填）<input inputMode="decimal" placeholder="不填也能安排任务" value={editor.plan.weekly_amount ?? ''} onChange={event => setEditor({ ...editor, plan: { ...editor.plan, weekly_amount: event.target.value } })} /></label>
        {Object.entries(editor.plan.target_snapshot).map(([month, snap]) => <div key={month}>{month} 月目标 {cny(snap.target_amount)} · 制定时还差 {cny(snap.remaining_amount)}{!snap.complete && '（仅供参考）'}</div>)}
        <p>{editor.items.length ? '核对任务、日期和优先级。已派发的任务请到任务列表调整。' : '点击「添加任务」安排本周工作，至少一项任务才能提交主管确认。'}</p>
        {editor.items.map((item, index) => <div className="sales-plan-edit-row" key={item.id}>
          <label>任务<input aria-label={`任务${index + 1}`} disabled={!!item.task_id || item.restricted} value={item.title} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, title: event.target.value } : i) })} /></label>
          <label>日期<input aria-label={`日期${index + 1}`} disabled={!!item.task_id} type="date" min={editor.plan.week_start} max={endOfWeek(editor.plan.week_start)} value={item.due_date} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, due_date: event.target.value } : i) })} /></label>
          <label>优先级<select aria-label={`优先级${index + 1}`} disabled={!!item.task_id} value={item.priority} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, priority: event.target.value as PlanItem['priority'] } : i) })}><option value="high">高</option><option value="normal">中</option><option value="low">低</option></select></label>
          <Button disabled={!!item.task_id} onClick={() => setEditor({ ...editor, items: editor.items.filter(i => i.id !== item.id) })}>删除</Button>
          <p>{item.reason || '主管补充行动'} {item.customer_id && <Link to={`/customers/${item.customer_id}`}>关联客户</Link>}</p>
        </div>)}
        <Button disabled={editor.items.length >= 50} onClick={() => setEditor({ ...editor, items: [...editor.items, { id: crypto.randomUUID(), title: '', customer_id: null, quote_id: null, due_date: currentDay() > editor.plan.week_start && currentDay() <= endOfWeek(editor.plan.week_start) ? currentDay() : editor.plan.week_start, priority: 'normal', action: 'manual', reason: '' }] })}>添加任务</Button>
      </div>}
    </Modal>
    <Modal title={review?.action === 'issue' ? '主管确认并派发' : '退回修改'} visible={review !== null} onCancel={() => setReview(null)}
      confirmLoading={action.isPending} okText={review?.action === 'issue' ? '确认派发' : '退回'} onOk={() => { if (review) action.mutate({ plan: review.plan, verb: review.action, note: review.note }) }}>
      {review && <div className="sales-plan-form"><p>{review.action === 'issue' ? '确认后将任务派入销售任务和每日待办。已有任务会复用，不会重复创建' : '退回后销售可修改并重新提交'}</p>
        <label>主管意见{review.action === 'return' ? '（必填）' : '（选填）'}<textarea aria-label="主管意见" maxLength={500} value={review.note} onChange={event => setReview({ ...review, note: event.target.value })} /></label></div>}
    </Modal>
    <Modal title="计入业绩明细" visible={details !== null} footer={null} onCancel={() => setDetails(null)} width={880}>
      <p>仅统计有建单日期的单据，日期缺失时单独提示，不以出库日期替代</p>
      {details && <GoalDetails row={details} viewer={me?.id} />}
    </Modal>
  </div>
}
