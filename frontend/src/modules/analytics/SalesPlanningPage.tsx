import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, Modal, Toast } from '@douyinfe/semi-ui'
import { formatBeijingDate } from '../../shared/beijing-time'
import { formatMoney } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import { actOnPlan, generatePlan, loadGoals, loadPlans, saveGoal, savePlan, type GoalRow, type PlanItem, type WeekPlan } from './planning-api'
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

export default function SalesPlanningPage() {
  const { can } = usePermissions()
  const me = useAuthStore(state => state.user)
  const queryClient = useQueryClient()
  const [period, setPeriod] = useState(currentDay().slice(0, 7))
  const [week, setWeek] = useState(weekOf(currentDay()))
  const [tab, setTab] = useState<'goals' | 'weeks'>('goals')
  const [owner, setOwner] = useState(String(me?.id ?? ''))
  const [goal, setGoal] = useState<{ scope: string; amount: string; row?: GoalRow } | null>(null)
  const [editor, setEditor] = useState<{ plan: WeekPlan; items: PlanItem[] } | null>(null)
  const [details, setDetails] = useState<GoalRow | null>(null)
  const [review, setReview] = useState<{ plan: WeekPlan; action: 'issue' | 'return'; note: string } | null>(null)
  const goals = useQuery({ queryKey: ['sales-planning', period], queryFn: () => loadGoals(period), enabled: /^\d{4}-\d{2}$/.test(period) })
  const plans = useQuery({ queryKey: ['sales-plans', week], queryFn: () => loadPlans(week), enabled: can('task:view') && /^\d{4}-\d{2}-\d{2}$/.test(week) })
  const manager = goals.data?.can_manage ?? false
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
    onSuccess: async result => { await refresh(); setEditor({ plan: result, items: result.items }); setTab('weeks') }, onError: failure,
  })
  const save = useMutation({ mutationFn: async () => {
    if (!editor) throw new Error('请先打开计划')
    return savePlan(editor.plan, editor.items)
  }, onSuccess: async () => { setEditor(null); await refresh(); Toast.success('草稿已保存，尚未派发') }, onError: failure })
  const action = useMutation({
    mutationFn: ({ plan, verb, note }: { plan: WeekPlan; verb: 'submit' | 'return' | 'issue' | 'revise'; note?: string }) => actOnPlan(plan, verb, note),
    onSuccess: async () => { setReview(null); await refresh(); Toast.success('计划操作成功') }, onError: failure,
  })
  const openGoal = (row?: GoalRow) => setGoal({ row, amount: row?.target_amount ?? '',
    scope: row?.department_id ? `department:${row.department_id}` : row?.user_id ? `person:${row.user_id}`
      : row ? 'company' : `person:${goals.data?.people[0]?.id ?? me?.id}` })
  const detailRows = goals.data?.details.filter(item => details?.user_id == null || item.sales_owner_id === details.user_id) ?? []
  return <div className="sales-planning">
    <div className="sales-plan-heading"><div><h2>销售目标与行动计划</h2><p>月目标看业绩，周计划定行动，每日待办跟执行。</p></div>
      {can('task:view') && <Link to="/tasks">进入销售任务 / 每日待办 →</Link>}</div>
    <div className="sales-plan-toolbar">
      <label>目标月份<input aria-label="目标月份" type="month" value={period} onChange={event => setPeriod(event.target.value)} /></label>
      <div role="group" aria-label="目标与计划"><Button aria-pressed={tab === 'goals'} onClick={() => setTab('goals')}>月度目标</Button>
        {can('task:view') && <Button aria-pressed={tab === 'weeks'} onClick={() => setTab('weeks')}>周计划与每日待办</Button>}</div>
      {manager && <Button theme="solid" type="primary" onClick={() => openGoal()}>设置月度目标</Button>}
    </div>
    {goals.isError && <Banner type="danger" description="目标读取失败" closeIcon={null}><Button onClick={() => void goals.refetch()}>重试</Button></Banner>}
    {goals.isPending && <p role="status">正在读取聚水潭业绩…</p>}
    {goals.data && <>
      <p className="sales-plan-basis">{goals.data.note}</p>
      <Banner type="warning" closeIcon={null} description={goals.data.customer_metrics_note} />
      {tab === 'goals' && <>
        <div className="sales-goal-grid">{goals.data.rows.map(row => <article className="sales-goal-card" key={`${row.user_id}:${row.department_id}`}>
          <div className="sales-plan-heading"><h3>{row.user_name}</h3>{manager && <Button size="small" onClick={() => openGoal(row)}>{row.target_amount === null ? '设置目标' : '修改目标'}</Button>}</div>
          {row.legacy_target && <p role="status" className="sales-plan-warning">原财务回款目标保留，请重新确认聚水潭业绩目标。</p>}
          <dl><div><dt>月目标</dt><dd>{cny(row.target_amount)}</dd></div><div><dt>{row.complete ? '业务金额' : '已知业务金额'}</dt><dd>{cny(row.known_amount)}</dd></div>
            <div><dt>{row.complete ? '剩余目标' : '参考差额（数据待补齐）'}</dt><dd>{cny(row.remaining_amount)}</dd></div>
            <div><dt>达成率</dt><dd>{row.achievement === null ? (row.target_amount === null ? '未设目标' : '数据待补齐') : `${(row.achievement * 100).toFixed(1)}%`}</dd></div></dl>
          {!row.complete && <p className="sales-plan-warning">缺建单日期 {row.missing_date_count} 张 · 缺金额 {row.missing_amount_count} 张{row.unsupported_currency_count ? ` · 拒绝非人民币 ${row.unsupported_currency_count} 张` : ''}</p>}
          {row.attribution_pending && <p className="sales-plan-warning">仍有线下单据未明确业务员，当前仅展示已归属金额，个人/部门达成率待核全。</p>}
          <div className="sales-plan-card-actions"><span>有效出库单 {row.shipment_count} 张 · 已扣退货及仅退款</span>
            {!row.department_id && <Button size="small" onClick={() => setDetails(row)}>查看计入明细</Button>}
            {row.user_id && row.target_amount !== null && can('task:manage') && <Button size="small" onClick={() => { setOwner(String(row.user_id)); setTab('weeks') }}>安排周计划</Button>}</div>
        </article>)}</div>
        {goals.data.unassigned && <div className="sales-plan-summary"><strong>未归属线下单据</strong><span>{goals.data.unassigned.shipment_count} 张 · 已知 {cny(goals.data.unassigned.known_amount)} · 缺日期 {goals.data.unassigned.missing_date_count} 张</span><Link to="/shipments">去出货台账核对归属</Link></div>}
        {goals.data.supply && <div className="sales-plan-summary"><strong>供销渠道（单列，不计个人目标）</strong><span>已知 {cny(goals.data.supply.known_amount)} · 缺金额 {goals.data.supply.missing_amount_count} 笔 · 缺日期 {goals.data.supply.missing_date_count} 张</span></div>}
      </>}
      {tab === 'weeks' && <>
        <div className="sales-plan-toolbar"><label>计划所在周<input aria-label="计划所在周" type="date" value={week} onChange={event => event.target.value && setWeek(weekOf(event.target.value))} /></label>
          <span>{week} 至 {endOfWeek(week)}</span>
          <label>计划员工<select aria-label="计划员工" value={owner} onChange={event => setOwner(event.target.value)}>{goals.data.people.map(person => <option key={person.id} value={person.id}>{person.name}</option>)}</select></label>
          {can('task:manage') && <Button loading={generate.isPending} onClick={() => generate.mutate(undefined)}>生成本周草稿</Button>}</div>
        <p>设置本月个人目标后自动备好本周草稿；每周一生成新草稿。主管确认后才进入销售任务，重复生成保留已有计划。</p>
        {plans.isError && <Banner type="danger" description="周计划读取失败" closeIcon={null}><Button onClick={() => void plans.refetch()}>重试</Button></Banner>}
        {plans.isPending && <p role="status">正在读取周计划…</p>}
        {plans.data?.length === 0 && <p className="sales-plan-empty">这周还没有计划。先设置个人月目标，再生成草稿。</p>}
        {plans.data?.map(plan => <article className="sales-week-card" key={plan.id}>
          <div className="sales-plan-heading"><h3>{goals.data.people.find(person => person.id === plan.owner_id)?.name ?? `员工 ${plan.owner_id}`} · {statusLabels[plan.status]}</h3><span>第 {plan.version} 版 · 已完成 {plan.completed_count} 项</span></div>
          {plan.target_changed && <Banner type="warning" closeIcon={null} description="月目标已修改，需要更新计划依据并重新确认。原派发任务保留。" />}
          <p>{plan.generation_note}</p>{plan.review_note && <p>主管意见：{plan.review_note}</p>}
          <div className="sales-plan-snapshots">{Object.entries(plan.target_snapshot).map(([month, snapshot]) => <span key={month}>{month}：目标 {cny(snapshot.target_amount)} · 生成时已知 {cny(snapshot.known_amount)}{!snapshot.complete ? '（待补齐）' : ''}</span>)}</div>
          <ol className="sales-plan-items">{plan.items.map(item => <li key={item.id}>
            <span className="sales-plan-day">{item.due_date.slice(5)}</span><div><strong>{item.title}</strong><p>{item.reason}</p></div>
            {item.task_id ? <Link to="/tasks">{taskLabels[item.task_status ?? ''] ?? '查看任务'}</Link> : <span>待审核派发</span>}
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
    </>}
    <Modal title="设置聚水潭月度业绩目标" visible={goal !== null} onCancel={() => setGoal(null)}
      confirmLoading={saveGoalMutation.isPending} onOk={() => saveGoalMutation.mutate()} okText="保存目标" width={560}>
      {goal && <div className="sales-plan-form"><p>{period} · 按有效出库单建单日统计线下业务金额，供销渠道单列。</p>
        <label>目标对象<select aria-label="目标对象" disabled={!!goal.row} value={goal.scope} onChange={event => setGoal({ ...goal, scope: event.target.value })}>
          {goals.data?.can_set_company && <option value="company">全公司（线下业务）</option>}
          {goals.data?.departments.map(department => <option key={`d${department.id}`} value={`department:${department.id}`}>部门：{department.name}</option>)}
          {goals.data?.people.map(person => <option key={person.id} value={`person:${person.id}`}>{person.name}</option>)}
        </select></label>
        <label>月目标金额（元）<input aria-label="月目标金额" inputMode="decimal" value={goal.amount} onChange={event => setGoal({ ...goal, amount: event.target.value })} /></label>
        <p>原新客、老客目标保留，待历史数据核全后再启用相关达成率。</p>
      </div>}
    </Modal>
    <Modal title="编辑周计划" visible={editor !== null} onCancel={() => setEditor(null)} width={1000}
      confirmLoading={save.isPending} okButtonProps={{ disabled: editor?.items.some(item => item.restricted) }} onOk={() => save.mutate()} okText="保存计划" className="sales-plan-edit-modal">
      {editor && <div className="sales-plan-form"><p>可修改任务、日期、优先级，删除建议或添加补充行动。已关联任务保留，请到销售任务调整。</p>
        {editor.items.map((item, index) => <div className="sales-plan-edit-row" key={item.id}>
          <label>任务<input aria-label={`任务${index + 1}`} disabled={!!item.task_id || item.restricted} value={item.title} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, title: event.target.value } : i) })} /></label>
          <label>日期<input aria-label={`日期${index + 1}`} disabled={!!item.task_id} type="date" min={editor.plan.week_start} max={endOfWeek(editor.plan.week_start)} value={item.due_date} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, due_date: event.target.value } : i) })} /></label>
          <label>优先级<select aria-label={`优先级${index + 1}`} disabled={!!item.task_id} value={item.priority} onChange={event => setEditor({ ...editor, items: editor.items.map(i => i.id === item.id ? { ...i, priority: event.target.value as PlanItem['priority'] } : i) })}><option value="high">高</option><option value="normal">中</option><option value="low">低</option></select></label>
          <Button disabled={!!item.task_id} onClick={() => setEditor({ ...editor, items: editor.items.filter(i => i.id !== item.id) })}>删除</Button>
          <p>{item.reason || '主管补充行动'} {item.customer_id && <Link to={`/customers/${item.customer_id}`}>关联客户</Link>}</p>
        </div>)}
        <Button disabled={editor.items.length >= 50} onClick={() => setEditor({ ...editor, items: [...editor.items, { id: crypto.randomUUID(), title: '', customer_id: null, quote_id: null, due_date: currentDay() > editor.plan.week_start ? currentDay() : editor.plan.week_start, priority: 'normal', action: 'manual', reason: '' }] })}>添加补充行动</Button>
      </div>}
    </Modal>
    <Modal title={review?.action === 'issue' ? '主管确认并派发' : '退回修改'} visible={review !== null} onCancel={() => setReview(null)}
      confirmLoading={action.isPending} okText={review?.action === 'issue' ? '确认派发' : '退回'} onOk={() => { if (review) action.mutate({ plan: review.plan, verb: review.action, note: review.note }) }}>
      {review && <div className="sales-plan-form"><p>{review.action === 'issue' ? '确认后将任务派入销售任务和每日待办。已有任务会复用，不会重复创建。' : '退回后销售可修改并重新提交。'}</p>
        <label>主管意见{review.action === 'return' ? '（必填）' : '（选填）'}<textarea aria-label="主管意见" maxLength={500} value={review.note} onChange={event => setReview({ ...review, note: event.target.value })} /></label></div>}
    </Modal>
    <Modal title="计入业绩明细" visible={details !== null} footer={null} onCancel={() => setDetails(null)} width={880}>
      <p>仅展示已取得建单日期的单据；缺日期的单独提示，不用出库日期代替。</p>
      <div className="sales-plan-detail-table"><table><thead><tr><th>出库单号</th><th>建单日期</th><th>状态</th><th>计入金额</th></tr></thead><tbody>{detailRows.map(row => <tr key={row.io_id}><td>{row.io_id}</td><td>{formatBeijingDate(row.created_date)}</td><td>{row.status === 'Confirmed' ? '已确认' : row.status === 'WaitConfirm' ? '待出库' : row.status}</td><td>{row.amount === null ? row.amount_note ?? '金额待补齐' : <>{cny(row.amount)}{row.amount_note && <div>{row.amount_note}</div>}</>}</td></tr>)}</tbody></table></div>
    </Modal>
  </div>
}
