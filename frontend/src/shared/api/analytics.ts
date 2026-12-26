import { api } from './client'
import type { PageResult } from '../types'

/**
 * 含金额汇总的接口都会带这一句（只有系统里真有外币、且还没折算时才出现）。
 *
 * 业务口径是"只做国内、币种固定人民币"，服务层也加了闸，所以正常情况下这个
 * 字段根本不会出现。它是**兜底**：万一有外币漏进来（历史数据、外部同步），
 * 汇总处绝不能静默 —— 外币与人民币直接相加的数字是错的，页面上又看不出来。
 * 后端见 `analytics/router.py` 的 `_with_fx_note`。
 */
export interface WithCurrencyWarnings {
  currency_warnings?: string[]
}

export interface DashboardSummary extends WithCurrencyWarnings {
  my_todo_count?: number
  my_overdue_task_count?: number
  stale_customer_count: number
  stale_customer_days: number
  pending_approval_count: number
  performance_updated_at?: string | null
  jst_month?: { amount: number; count: number; missing: number } | null
  month_won_amount: number | null
  month_sample_freight?: {
    company: string
    customer: string
    unknown_count: number
  } | null
  month_received_amount: number | null
  pending_receivable_amount: number | null
  pending_unverified: number | null
  open_lead_count: number
}

export interface TrendRow {
  month: string
  label: string
  order_amount: number
  received_amount: number | null
  unverified: number
}

export interface ActivityRow {
  id: number
  operator: string
  title: string
  business_type?: string | null
  business_id?: number | null
  source: string
  at: string
}

export interface DashboardTask {
  id: number
  title: string
  priority: string
  due_at?: string | null
  opportunity_id?: number | null
  customer_id?: number | null
  lead_id?: number | null
  overdue: boolean
}

export interface NameValue {
  name: string
  value: number
}

export interface QuoteStats {
  quote_count: number
  average_versions: number
  average_discount: number
  accept_rate: number
  approval_rate: number
  accepted_count: number
  sent_count?: number
  /** 已发送里由我方终止（报价作废）的数量，单独展示、不混进客户拒绝 */
  voided_count?: number
  approval_required_count: number
}

export interface CustomerStats {
  total: number
  new_this_month: number
  /** PRD §23「活跃 / 沉睡 / 复购」 */
  active_count: number
  dormant_count: number
  active_days: number
  dormant_days: number
  by_source: NameValue[]
  by_level: NameValue[]
}

export interface NotificationRow {
  id: number
  type: string
  title: string
  content?: string | null
  business_type?: string | null
  business_id?: number | null
  read: boolean
  created_at: string
  /** 企微投递状态；null 表示这条没走企微渠道（不等于"发失败了"）。 */
  wecom_status?: string | null
  wecom_status_label?: string | null
  wecom_error?: string | null
  /** 试过几次（文档 §六 投递可靠性）。 */
  wecom_attempts?: number
  /** 下次自动重试时间；null 表示已停止自动重试，等人工补投。 */
  wecom_next_retry_at?: string | null
  /** 失败 / 未投递的可人工补投。 */
  can_redispatch?: boolean
  /**
   * 补投"有没有用"的提示：非空表示**卡住的是环境配置**（推送开关关着、
   * 没绑企微、没配企微应用），再点多少次都是同一结果 —— 界面把它显示在
   * 补投入口旁边，用户就不用"点一下才知道没用"。
   */
  redispatch_hint?: string | null
}

export interface AuditLogRow {
  id: number
  operator_id?: number | null
  operator_name?: string | null
  source: string
  business_type?: string | null
  business_id?: number | null
  action: string
  before_data?: Record<string, unknown> | null
  after_data?: Record<string, unknown> | null
  ip?: string | null
  created_at: string
}

export type FreightReportKind =
  | 'sample_customer' | 'sample_company' | 'sample_unknown'

export type FreightDetailKind = FreightReportKind

export interface DashboardFreightRow {
  date: string
  amount: string | null
  currency: string
  document: string | null
  part: string | number | null
  /** 货款明细专用：订单货款 / 整单优惠 / 货款退款。运费明细不返回。 */
  category?: string | null
  href: string | null
}

export function getDashboardFreightDetails(kind: FreightDetailKind, page: number) {
  return api.get<PageResult<DashboardFreightRow>>('/dashboard/freight-details', { kind, page })
}

export function getFreightReport(query: { kind: FreightReportKind; start: string; end: string; page: number }) {
  return api.get<PageResult<DashboardFreightRow> & { totals: { currency: string; amount: string }[] }>(
    '/analytics/freight-details', query,
  )
}

export function getDashboardSummary() {
  return api.get<DashboardSummary>('/dashboard/summary', { include_receivables: false, personal_tasks_only: true })
}

/** 待跟进客户清单里的一行（与工作台那个卡片的数字**同口径**）。 */
export interface StaleCustomer {
  id: number
  name: string
  level: string | null
  followers?: { user_id: number; name: string; source: string; created_at: string }[]
  follower_count?: number
  last_followup_at: string | null
  /** 距最近有效跟进/业务进展的天数；无记录时从建档起算。 */
  days_since: number | null
  next_followup_at: string | null
  contact_name: string | null
  contact_phone: string | null
}

/**
 * 待跟进客户清单。
 *
 * 为什么单独一个接口（审查 + 主人确认）：工作台那个「30 天未联系」的卡片此前
 * 只报数、点进去跳到**不带任何筛选**的客户列表，而列表也没有「待跟进」筛选项
 * 与「最近跟进」列 —— 报了警却看不到是哪几个。口径与 `/dashboard/summary` 的
 * `stale_customer_count` 完全一致，避免"卡片说 2 个、清单列出 3 个"。
 */
export function getStaleCustomers(query: { page?: number; page_size?: number } = {}) {
  return api.get<PageResult<StaleCustomer> & { days: number }>(
    '/dashboard/stale-customers',
    query,
  )
}

export function getDashboardTasks() {
  return api.get<DashboardTask[]>('/dashboard/tasks')
}

export function getDashboardTrend(months = 6) {
  return api.get<TrendRow[]>('/dashboard/trend', { months }, { timeout: 60000 })
}

export function getDashboardActivities(limit = 8) {
  return api.get<ActivityRow[]>('/dashboard/activities', { limit })
}

// ---------------------------------------------------------------- 主管工作台
// PRD §4.2。数据范围是 self 的用户会拿到 is_team_view=false 且没有 members，
// 前端据此隐藏整块（不是拿到数据再靠前端隐藏）。

export interface TeamMemberRow {
  user_id: number
  name: string
  todo_count?: number
  overdue_count?: number
  month_order_amount?: string | null
  stale_customer_count: number
}

export interface TeamSummary {
  is_team_view: boolean
  data_scope: string
  member_count?: number
  team_task_count?: number
  team_overdue_count?: number
  pending_approval_count?: number
  unassigned_customer_count?: number
  month_order_amount?: string | null
  month_order_unverified?: number
  unattributed_month_order_amount?: string | null
  members?: TeamMemberRow[]
  disabled_members?: Pick<TeamMemberRow, 'todo_count' | 'overdue_count' | 'month_order_amount'> | null
}

export function getTeamSummary() {
  return api.get<TeamSummary>('/dashboard/team')
}

export function getQuoteStats() {
  return api.get<QuoteStats>('/analytics/quotes')
}

export function getCustomerStats() {
  return api.get<CustomerStats>('/analytics/customers')
}

// ---------------------------------------------------------------- 新增分析接口
// 03-API §35 里列出、此前缺失的三个整接口

export interface LeadStats {
  total: number
  converted_count: number
  conversion_rate: number
  by_source: NameValue[]
  by_status: NameValue[]
  invalid_reasons: NameValue[]
}

export interface PricingStats {
  item_count: number
  approval_required_count: number
  low_price_approval_rate: number
  average_discount_rate: number
  max_discount_rate: number
  average_quoted_price_by_level: {
    level: string
    item_count: number
    average_price: number
  }[]
}

export function getLeadStats() {
  return api.get<LeadStats>('/analytics/leads')
}

export function getPricingStats() {
  return api.get<PricingStats>('/analytics/pricing')
}

export function listNotifications(
  unreadOnly = false,
  dateFrom?: string,
  dateTo?: string,
  page = 1,
  signal?: AbortSignal,
) {
  return api.get<PageResult<NotificationRow>>('/notifications', {
    unread_only: unreadOnly,
    date_from: dateFrom,
    date_to: dateTo,
    page,
    page_size: 10,
  }, { signal })
}

export function getUnreadCount() {
  return api.get<{ count: number }>('/notifications/unread-count')
}

export function markNotificationRead(id: number) {
  return api.post<null>(`/notifications/${id}/read`)
}

export function markAllNotificationsRead() {
  return api.post<null>('/notifications/read-all')
}

export function dismissNotification(id: number) {
  return api.post<null>(`/notifications/${id}/dismiss`)
}

export function dismissReadNotifications() {
  return api.post<null>('/notifications/dismiss-read')
}

/**
 * 补投单条通知（文档 §六「发送失败保留业务记录并重试通知」）。
 *
 * 后端走的是同一行通知、不重跑业务动作，所以不会被业务事件去重挡住。
 */
export function redispatchNotification(id: number) {
  return api.post<{
    id: number
    wecom_status: string | null
    wecom_error: string | null
    attempted: number
    sent: number
    skipped: number
    failed: number
  }>(`/notifications/${id}/redispatch`)
}

/** 投递失败概览：多少条没出去、其中多少条还会自动重试。 */
export interface DeliveryFailureSummary {
  business_pending?: number
  pending: number
  sent: number
  failed: number
  skipped: number
  retrying: number
  max_attempts: number
  auto_retry_enabled: boolean
}

export function getDeliveryFailures() {
  return api.get<DeliveryFailureSummary>('/notifications/delivery-failures')
}

/** 批量补投失败与未投递的通知。 */
export function retryFailedNotifications(limit = 200) {
  return api.post<{
    business_events?: { processed: number; failed: number; notifications: number }
    requeued: number
    attempted: number
    sent: number
    skipped: number
    failed: number
  }>('/notifications/retry-failed', { limit })
}

export function listAuditLogs(query: {
  /**
   * 关键字：**中文也认**（后端把界面上显示的中文反查回库里的英文码，
   * 2026-10-15）。所以输「定制需求」和输 `custom_inquiry` 都能搜到；
   * 另外还认**操作人姓名**和**对象编号**（`#12` 或 `12`）。
   */
  keyword?: string
  business_type?: string
  action?: string
  /** 操作人（后端原来就支持，前端一直没用） */
  operator_id?: number
  exclude_system?: boolean
  /** 时间范围（ISO 字符串，后端按 created_at 过滤） */
  start?: string
  end?: string
  /**
   * 要**排除**的动作，英文逗号分隔（后端 2026-11-16 新增）。
   * 传 `login,logout,refresh` 就是"登录相关的全不要，只看业务变更"。
   * 跟 `action` 不冲突：`action` 是"只要某一种"，`exclude_actions` 是"某几种不要"。
   */
  exclude_actions?: string
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<AuditLogRow>>('/audit-logs', query)
}

/** 客户 / 业务员 / 单据三种粒度的毛利与新客户（只读汇总）。 */
export interface MarginRow {
  waiting_bill_count?: number
  product_gross?: number | null
  name: string
  sales: number | null
  refund: number
  cost: number | null
  freight: number | null
  gross: number | null
  margin_rate: number | null
  count: number
}
export interface ContributionRow {
  customer_id: number
  name: string
  net_sales: string | null
  share: string | null
  gross: string | null
  refund: string
  refund_rate: string | null
  period_repeats: number | null
}
export interface ReturnDifference {
  replaced_io_id: string | null
  order_id: string
  io_id: string
  sent: string
  received: string
  sent_cost: string | null
  reference_cost: string | null
  reference_difference: string | null
  reversed_cost: string | null
}

export interface MarginReport {
  review_reasons?: { order_id: string; title: string; detail: string; case_id: string }[]
  external_orders?: { root: string; orders: string[]; net: string | null; cost: string | null; review: boolean }[]
  return_differences?: ReturnDifference[]
  contribution?: {
    total: string | null
    unassigned: string | null
    restricted: string | null
    rows: ContributionRow[]
  }
  period: { date_from: string; date_to: string }
  missing_margin_count: number
  owner_missing_margin_count?: number
  waiting_bill_count?: number
  owner_waiting_bill_count?: number
  missing_created_count: number
  shipment_count: number
  new_customer_count: number
  new_customers: { id: number; name: string }[]
  refund_total: number
  by_customer: MarginRow[]
  by_owner: MarginRow[]
  by_shipment: MarginRow[]
  note: string
}
export function getCustomerMargin(dateFrom: string, dateTo: string) {
  return api.get<MarginReport>('/customer-margin', { date_from: dateFrom, date_to: dateTo })
}

export interface ContributionDetailItem {
  io_id: string
  order_id: string | null
  created: string
  sales: string | null
  refund: string
  net_sales: string | null
  cost: string | null
  freight: string | null
  gross: string | null
}

export interface ContributionDetail {
  period: { date_from: string; date_to: string }
  customer: { id: number; name: string }
  items: ContributionDetailItem[]
}

export async function getContributionDetail(customerId: number, start: string, end: string) {
  const data = await api.get<ContributionDetail>('/customer-margin', {
    date_from: start, date_to: end, customer_id: customerId,
  })
  if (data.customer?.id !== customerId || data.period?.date_from !== start ||
      data.period?.date_to !== end || !Array.isArray(data.items)) {
    throw new Error('客户或统计期间不一致')
  }
  return data
}
