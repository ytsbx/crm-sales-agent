import { api } from '../../shared/api/client'

export interface GoalRow {
  target_id: number | null; period: string; user_id: number | null; department_id: number | null; user_name: string
  target_amount: string | null; known_amount: string; actual_amount: string | null; remaining_amount: string | null
  achievement: number | null; complete: boolean; legacy_target: boolean; updated_at: string | null
  attribution_pending: boolean
  shipment_count: number; missing_amount_count: number; missing_date_count: number; unsupported_currency_count: number
}
export interface GoalDetail {
  io_id: string; order_id: string | null; created_date: string; status: string
  amount: string | null; amount_note: string | null; sales_owner_id: number | null
}
export interface GoalOverview {
  period: string; note: string; computed_at: string; can_manage: boolean; can_set_company: boolean
  rows: GoalRow[]; people: { id: number; name: string }[]; departments: { id: number; name: string }[]
  details: GoalDetail[]; customer_metrics_note: string; refund_note: string
  supply: { known_amount: string; missing_amount_count: number; missing_date_count: number; shipment_count: number } | null
  unassigned: { known_amount: string; missing_date_count: number; shipment_count: number } | null
}
export interface PlanItem {
  id: string; title: string; customer_id: number | null; quote_id: number | null
  due_date: string; priority: 'high' | 'normal' | 'low'; action: 'followup' | 'quote_followup' | 'manual'
  reason: string; task_id?: number; task_status?: string | null
  restricted?: boolean
}
export interface WeekPlan {
  id: number; owner_id: number; week_start: string; status: 'draft' | 'pending' | 'issued'; version: number
  items: PlanItem[]; generation_note: string | null; review_note: string | null; target_changed: boolean
  weekly_amount?: string | null
  target_snapshot: Record<string, { target_amount: string; known_amount: string; remaining_amount: string; complete: boolean }>
  completed_count: number; history: { version: number; status: string; action: string; at: string }[]
}
const root = '/sales-planning'
export const loadMyGoal = (period: string, signal: AbortSignal) =>
  api.get<GoalRow | null>(`${root}/my-goal`, { period }, { signal })
export const loadGoals = (period: string, signal?: AbortSignal) =>
  api.get<GoalOverview>(`${root}/overview`, { period, include_details: false }, { signal })
export async function loadGoalDetails(period: string, owner: number | null, signal: AbortSignal) {
  const result = await api.get<GoalOverview>(`${root}/overview`,
    { period, include_details: true, detail_user_id: owner ?? undefined }, { signal })
  return owner == null ? result.details : result.details.filter(row => row.sales_owner_id === owner)
}
export const saveGoal = (data: { period: string; amount: string; user_id: number | null; department_id: number | null; expected_updated_at?: string }) =>
  api.post<{ plan_note?: string }>(`${root}/goal`, { ...data, currency: 'CNY' })
export const loadPlans = (week_start: string, signal: AbortSignal) =>
  api.get<Pick<GoalOverview, 'people' | 'can_manage'> & { plans: WeekPlan[] }>(
    `${root}/weeks`, { week_start, with_people: true }, { signal })
export const generatePlan = (data: { owner_id: number; week_start: string; expected_version?: number }) => api.post<WeekPlan>(`${root}/weeks/generate`, data)
export const savePlan = (plan: WeekPlan, items: PlanItem[]) => api.put<WeekPlan>(`${root}/weeks/${plan.id}`, {
  expected_version: plan.version,
  weekly_amount: plan.weekly_amount?.trim() || null,
  items: items.map(({ id, title, customer_id, quote_id, due_date, priority, action, reason }) =>
    ({ id, title, customer_id, quote_id, due_date, priority, action, reason })),
})
export const actOnPlan = (plan: WeekPlan, action: 'submit' | 'return' | 'issue' | 'revise', note = '') =>
  api.post<WeekPlan>(`${root}/weeks/${plan.id}/${action}`, { expected_version: plan.version, note })
