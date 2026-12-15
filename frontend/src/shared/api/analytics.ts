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
  todo_count: number
  overdue_task_count: number
  stale_customer_count: number
  stale_customer_days: number
  open_opportunity_count: number
  open_opportunity_amount: number
  pending_approval_count: number
  jst_month?: { amount: number; count: number; missing: number; unsupported: number } | null
  month_won_amount: number
  month_order_goods_amount: number
  month_order_logistics_amount: number
  month_order_other_charge_amount: number
  month_order_discount_amount: number
  month_order_unverified_count: number
  month_sales_and_freight?: {
    net_goods: string | null
    goods_refunded: string
    collected_freight: string | null
    customer_freight: string | null
    company_freight: string | null
    unrecorded_shipments: number
  } | null
  month_sample_freight?: {
    company: string
    customer: string
    unknown_count: number
  } | null
  month_received_amount: number
  /** 同一口径下按「实际到账日」统计的本月回款，与按确认时间的主数字并列展示 */
  month_received_by_arrival_amount: number
  pending_receivable_amount: number
  overdue_receivable_count: number
  open_lead_count: number
}

export interface TrendRow {
  month: string
  label: string
  order_amount: number
  received_amount: number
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

export interface RiskOpportunity {
  id: number
  title: string
  customer_name?: string | null
  stage_name?: string | null
  expected_amount: number
  expected_close_date?: string | null
  days_left?: number | null
  stale: boolean
  risk_reason: string
}

export interface FunnelRow {
  stage_id: number
  stage_name: string
  sequence: number
  count: number
  amount: number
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
  repeat_customer_count: number
  active_days: number
  dormant_days: number
  by_source: NameValue[]
  by_level: NameValue[]
}

export interface ProductStat {
  sku_id?: number
  sku_code: string
  /** SKU 名称（如"田字塑料托盘 1200×1000 黑色"）。与 `product_name`（产品名）不同层 */
  sku_name?: string | null
  specification?: string | null
  product_name?: string | null
  /** PRD §23「询盘 / 报价 / 成交 / 失单 / 利润」。
   *
   * ⚠️ 这几项**必须分开显示**，不能合成一个"报价次数"（issue #12）：
   * 从前只有一个 `quote_times` = 所有报价明细的行数，不分草稿/正式、不排已删报价、
   * 也不把同一报价的版本修订归一 —— 只复制一个版本，统计就凭空翻倍。
   */
  inquiry_times: number
  /** 草稿：明细落在**未发送**的报价版本里 */
  quote_draft_times: number
  /** 正式报价：已提交审批或已发送，**按报价单去重**（V2/V3 修订不重复计数） */
  quote_formal_times: number
  /** 版本修订次数：这个 SKU 涉及多少个报价版本 */
  version_revision_times: number
  quote_quantity: number
  /** 成交（商机事实）：已成交商机的需求明细条数 */
  won_times: number
  lost_times: number
  /** **实际成交数量**：来自订单明细（订单事实，不是商机需求行） */
  order_won_quantity: number
  /** **报价预估毛利**：正式报价明细的利润快照累计。
   *  不是实际利润（未成交、未回款），所以名字里必须带"报价/预估"。
   *  无 `price:manage` 权限时为 `null`（issue #5：知道报价和利润就能反推成本）。 */
  quote_estimated_profit: number | null
}

export interface SalesUserStat {
  user_id: number
  name: string
  customer_count: number
  opportunity_count: number
  quote_count: number
  order_amount: number
  order_amount_exact?: string
  followup_count: number
  received_amount: number
  received_amount_exact?: string
}

export interface ReceivableStats extends WithCurrencyWarnings {
  allocated_amount: number
  unallocated_amount: number
  unsettled_plan_amount: number
  plan_amount: number
  received_amount: number
  unreceived_amount: number
  overdue_count: number
  by_status: NameValue[]
}

export interface StageConversionRow {
  stage_id: number
  stage_name: string
  sequence: number
  reached_count: number
}

export interface OpportunityCycle {
  won_with_history: number
  average_days: number | null
  median_days?: number | null
  min_days: number | null
  max_days: number | null
}

export interface OpportunityStats extends WithCurrencyWarnings {
  won_count: number
  loss_count: number
  win_rate: number
  loss_rate: number
  funnel: FunnelRow[]
  /** PRD §23「阶段转化 / 周期」 */
  stage_conversion?: StageConversionRow[]
  cycle?: OpportunityCycle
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
  | 'order_collected' | 'order_customer' | 'order_company' | 'order_unrecorded'
  | 'sample_customer' | 'sample_company' | 'sample_unknown'

export type FreightDetailKind = FreightReportKind | 'goods_net' | 'goods_refunded'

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
  return api.get<DashboardSummary>('/dashboard/summary')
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

export function getDashboardRisks() {
  return api.get<RiskOpportunity[]>('/dashboard/risks')
}

export function getDashboardTrend(months = 6) {
  return api.get<TrendRow[]>('/dashboard/trend', { months })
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
  month_net_goods?: string | null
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
  month_net_goods?: string | null
  unattributed_month_net_goods?: string | null
  members?: TeamMemberRow[]
  disabled_members?: Pick<TeamMemberRow, 'todo_count' | 'overdue_count' | 'month_net_goods'> | null
  risky_opportunities?: RiskOpportunity[]
  funnel?: FunnelRow[]
}

export function getTeamSummary() {
  return api.get<TeamSummary>('/dashboard/team')
}

export function getOpportunityStats() {
  return api.get<OpportunityStats>('/analytics/opportunities')
}

export function getQuoteStats() {
  return api.get<QuoteStats>('/analytics/quotes')
}

export function getCustomerStats() {
  return api.get<CustomerStats>('/analytics/customers')
}

export function getProductStats() {
  return api.get<ProductStat[]>('/analytics/products')
}

export function getSalesUserStats() {
  return api.get<SalesUserStat[]>('/analytics/sales-users')
}

export function getReceivableStats() {
  return api.get<ReceivableStats>('/analytics/receivables')
}

export function getLossStats() {
  return api.get<NameValue[]>('/analytics/losses')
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

export interface PaymentStats extends WithCurrencyWarnings {
  plan_count: number
  overdue_node_count: number
  overdue_amount: number
  aging: NameValue[]
  by_payment_method: NameValue[]
}

export function getLeadStats() {
  return api.get<LeadStats>('/analytics/leads')
}

export function getPricingStats() {
  return api.get<PricingStats>('/analytics/pricing')
}

export function getPaymentStats() {
  return api.get<PaymentStats>('/analytics/payments')
}

// ---------------------------------------------------------------- 交期与履约
// 交期这一维此前在分析层是空的：跟单里程碑与发货批次**只写不读**。
//
// 口径（后端 delivery_stats 的注释是同一份说法）：
// - 准时 = 首批发货日期 ≤ 客户交期；一单多批次取最早的实际发货日；
// - **没填交期的已发货单不进准时率分母**——判不了，既不算准时也不算延迟，
//   单独报 undated_delivered_count，不能让它把准时率算虚；
// - 逾期节点与销售每天收到的逾期提醒同口径。

export interface DeliverySummary {
  open_order_count: number
  no_due_date_open_count: number
  due_soon_order_count: number
  risk_order_count: number
  overdue_node_count: number
  overdue_order_count: number
  delivered_order_count: number
  undated_delivered_count: number
  on_time_count: number
  late_count: number
  on_time_rate: number
  average_delay_days: number | null
  max_delay_days: number | null
  window_months: number
  due_soon_days: number
}

export interface DeliveryOwnerRow {
  owner_id: number | null
  owner_name: string
  order_count: number
  on_time_count: number
  late_count: number
  on_time_rate: number
  average_delay_days: number | null
}

export interface DeliveryTrendRow {
  month: string
  label: string
  on_time: number
  late: number
}

export interface DeliveryRiskOrder {
  order_id: number
  order_no: string
  customer_name?: string | null
  owner_id?: number | null
  owner_name?: string | null
  delivery_date: string
  days_overdue: number
  status: string
  status_label: string
}

export interface DeliveryStats {
  summary: DeliverySummary
  by_owner: DeliveryOwnerRow[]
  overdue_nodes: NameValue[]
  trend: DeliveryTrendRow[]
  risk_orders: DeliveryRiskOrder[]
}

export function getDeliveryStats(riskLimit = 20) {
  return api.get<DeliveryStats>('/analytics/delivery', { risk_limit: riskLimit })
}

export function listNotifications(
  unreadOnly = false,
  dateFrom?: string,
  dateTo?: string,
  page = 1,
) {
  return api.get<PageResult<NotificationRow>>('/notifications', {
    unread_only: unreadOnly,
    date_from: dateFrom,
    date_to: dateTo,
    page,
    page_size: 10,
  })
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

// ---------------------------------------------------------------- 目标管理（模块⑧）

export interface SalesTargetRow {
  target_id: number | null
  period: string
  user_id: number | null
  /** 团队目标才有；有值时 user_name 是部门名 */
  department_id?: number | null
  user_name: string
  new_customer_target: number
  sales_target: number
  new_customer_actual: number
  /**
   * 本月**新建客户档案数**（R09）。
   * 与 `new_customer_actual` 是两个口径，别混：
   *  - `new_customer_actual` = 首次有效成交（**考核口径**）
   *  - `new_customer_created_actual` = 按建档时间计数（**过程指标**，不进差额与达成率）
   * 后端一直有返回，只是这一页以前没显示。
   */
  new_customer_created_actual?: number
  /** 签单额（展示口径，**不进差额**） */
  sales_actual: number
  /** 发货额（展示口径，**不进差额**） */
  shipped_actual?: number
  /** 确认回款（**考核口径**，差额与达成率都用它） */
  received_actual?: number
  assess_actual?: number
  assess_basis?: string
  assess_basis_label?: string
  /** 整行实绩来自存档。 */
  actual_frozen?: boolean
  period_frozen?: boolean
  live_actual_metrics?: ('sales' | 'received' | 'shipped' | 'new_customer' | 'repeat_net')[]
  /** 差额与达成率（场景17）：文档要求"显示确认口径下的实际、差额和来源" */
  sales_variance: number
  /** null = 零基期（没设目标），**不给百分比**——文档明确要求零基期不产生错误增长率 */
  sales_achievement: number | null
  achievement_note?: string | null
  new_customer_variance: number
  new_customer_achievement: number | null
  /** 复购（老客净额）目标与实际：口径见后端 analytics/target_bases.py，以前只存不算 */
  repeat_customer_target: number
  repeat_customer_actual: number
  repeat_customer_variance: number
  repeat_customer_achievement: number | null
  remark?: string | null
  sales_actual_exact?: string
  shipped_actual_exact?: string
  received_actual_exact?: string
  repeat_customer_actual_exact?: string
  sales_target_exact?: string
  repeat_customer_target_exact?: string
  sales_variance_exact?: string
  repeat_customer_variance_exact?: string
  updated_at?: string | null
}

export interface SalesTargetList {
  year: number
  rows: SalesTargetRow[]
  assess_basis?: string
  assess_basis_label?: string
  /** 归属口径说明：本页是**业绩口径**（签单归属），与应收/账龄页的责任口径不同 */
  attribution_note?: string
  metric_basis_version?: string
  /** 已确认、却没记确认时间的回款笔数（这些钱没进任何金额，需要去补录） */
  missing_confirmed_at_count?: number
  missing_confirmed_at_note?: string | null
  sources?: Record<string, string>
  computed_at?: string
}

export function listSalesTargets(year: number) {
  return api.get<SalesTargetList>('/sales-targets', { year })
}

// ---------------------------------------------------------------- 结账 / 重算 / 可追溯明细
// 第三批 §4.1.5 后半 + §4.3。此前后端三个接口都有，前端**一个都没接通**——
// 于是"结账"这件事在界面上根本不存在，实绩永远在实时漂移（返工单第 4 条）。

/**
 * 结账：把这一期已经过完的实绩（**含构成它的明细**）抄一份存档。
 *
 * 之后这一期的数字不再随订单状态变——年底发奖金拿的那份报表，过几个月再看还是这个数。
 * 需要全公司范围权限（只冻自己看得到的那部分，等于把半张报表当账结了）。
 */
export function freezeSalesActuals(period: string, note?: string) {
  return api.post<{ period: string; rows: number; scopes: number; items: number }>(
    '/sales-targets/actuals/freeze',
    undefined,
    { params: { period, note } },
  )
}

/**
 * 重算已结账期间的实绩。**必须填原因**——改历史数字是要有人担责的事。
 *
 * 返回里的 `removed` 是"上一版有、这一版没有"被清掉的陈旧汇总行数：
 * 不报出来的话，事后没人知道某人的历史数字是被移除、还是从来没算过。
 */
export function refreezeSalesActuals(period: string, reason: string) {
  return api.post<{
    period: string
    rows: number
    removed: number
    items: number
    reason: string
  }>('/sales-targets/actuals/refreeze', undefined, { params: { period, reason } })
}

export interface DrilldownItem {
  record_type: string
  id: number
  label?: string | null
  owner_id?: number | null
  amount: number
  amount_exact?: string | null
  /** 已格式化的可读时间（后端统一格式化，前端直接显示） */
  date?: string | null
}

export interface DrilldownResult {
  period: string
  metric: string
  metric_label: string
  scope: string
  scope_user_ids?: number[] | null
  count: number
  total: number
  total_exact?: string | null
  items: DrilldownItem[]
  truncated: boolean
  /** snapshot = 读的结账存档（不会变）；live = 实时算的 */
  source: 'snapshot' | 'live'
  actual_frozen: boolean
  archive_missing_metric?: boolean
  metric_basis_version?: string
  sources?: string
  computed_at?: string
}

/** 可追溯明细（§4.3）：把某个指标的某期某作用域拆到具体单据。 */
export function getSalesTargetDrilldown(params: {
  period: string
  metric: string
  user_id?: number | null
  department_id?: number | null
}) {
  return api.get<DrilldownResult>('/sales-targets/drilldown', params)
}

// ---------------------------------------------------------------- 目标口径（场景17）
// 文档要求"销售额分别显示签单、发货、回款"且"系统分别保存计算口径与数据来源"。

export interface TargetBasisRow {
  value_exact?: string
  month: string
  value: number
}

export interface SalesTargetBases {
  year: number
  signed: TargetBasisRow[]
  shipped: TargetBasisRow[]
  received: TargetBasisRow[]
  repeat_net: TargetBasisRow[]
  new_by_created: TargetBasisRow[]
  new_by_first_deal: TargetBasisRow[]
  /** 六个口径各自的算法说明——随结果返回，业务能看到"这个数字怎么来的" */
  basis_note: Record<string, string>
  source_note: string
}

export function getSalesTargetBases(year: number) {
  return api.get<SalesTargetBases>('/sales-targets/bases', { year })
}

export function upsertSalesTarget(payload: {
  period: string
  user_id: number | null
  /** 团队目标（文档 §六 :121）：填了就按部门设，与 user_id 互斥 */
  department_id?: number | null
  new_customer_target: number
  sales_target: number | string
  /** 复购（老客净额）目标，口径见后端 target_bases.py */
  repeat_customer_target?: number | string
  remark?: string | null
  expected_updated_at?: string
}) {
  return api.post<{ target_id: number }>('/sales-targets/upsert', payload)
}

/** 客户 / 业务员 / 单据三种粒度的毛利与新客户（只读汇总）。 */
export interface MarginRow {
  name: string
  sales: number
  refund: number
  cost: number
  freight: number
  gross: number
  margin_rate: number | null
  count: number
}
export interface MarginReport {
  period: { date_from: string; date_to: string }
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
