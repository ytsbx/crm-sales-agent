import { api } from './client'
import { createWithRetry } from './create-with-retry'
import type { PageResult } from '../types'

export interface Quote {
  deletable?: boolean
  order_progress?: string | null
  submitted_jst_order_id?: string | null
  sandbox_order_enabled?: boolean
  distribution_pricing?: boolean
  archive_reason?: string | null
  customer_address?: string | null
  product_summary?: string[]
  order_freight_reason?: string | null
  estimated_freight?: { payer: string | null; amount: string | null }[]
  id: number
  quote_no: string
  opportunity_id?: number | null
  opportunity_title?: string | null
  customer_id: number
  customer_name?: string | null
  owner_id?: number | null
  owner_name?: string | null
  status: string
  status_label: string
  current_version_id?: number | null
  current_version_no?: number | null
  current_version_amount?: number | null
  current_version_amount_exact?: string | null
  /** 当前版本的币种（第九批 §9.9）：金额不能假设是人民币 */
  currency?: string | null
  approval_status?: string | null
  approval_required?: boolean
  valid_until?: string | null
  created_at: string
}

export interface QuoteVersion {
  invoice_type?: 'none'|'normal'|'special'|null
  invoice_type_label?: string|null
  price_includes_tax?: boolean
  invoice_tax_rate?: string|null
  invoice_tax_amount_exact?: string

  id: number
  quote_id: number
  version_no: number
  subtotal_amount: number
  charge_amount: number
  discount_amount: number
  total_amount: number
  total_amount_exact?: string | null
  /**
   * 金额拆分（2026-10-09「产品价格与运费分离」）。
   *
   * ⚠️ 这两个值**已经含在** `total_amount` 里了（`charge_amount` 也等于两者之和）。
   * 页面只能拿它们做**分项展示**，绝对不要再加到总额上——那是重复计费。
   * 恒等式：`charge_amount === logistics_amount + other_charge_amount`
   */
  logistics_amount: number
  other_charge_amount: number
  /** 本版产品核价口径：legacy（成本含运费）/ actual_pass_through（运费代收代付） */
  pricing_basis: string
  pricing_basis_label?: string
  payment_terms?: string | null
  distribution_pricing?: boolean
  delivery_terms?: string | null
  remark?: string | null
  approval_status: string
  approval_required: boolean
  created_at: string
  sent_at?: string | null
  accepted_at?: string | null
  declined_at?: string | null
  total_profit?: number | null
}

/**
 * 金额汇总 —— **后端算好的那一份**（`quote.service.amount_summary`）。
 *
 * 页面优先用它，不要自己按明细再算一遍：页面、对客 Excel/PDF、订单、应收
 * 必须共用同一份公式，两套公式迟早对不上，而这里对不上就是钱对不上。
 */
export interface QuoteAmountSummary {
  invoice_tax_amount_exact?: string
  other_fee_excluding_tax_exact?: string

  goods_amount_exact?: string
  logistics_amount_exact?: string
  other_charge_amount_exact?: string
  discount_amount_exact?: string
  net_charge_amount_exact?: string
  goods_amount: number
  /** 客户承担运费：报价中向客户收取的金额 */
  logistics_amount: number
  other_charge_amount: number
  charge_amount: number
  /** 优惠：**负数**（与库内约定一致） */
  discount_amount: number
  total_amount: number
  currency?: string | null
  pricing_basis: string
  pricing_basis_label?: string
}

export interface QuoteItemRow {
  net_unit_price_exact?: string
  tax_inclusive_unit_price_exact?: string

  id: number
  opportunity_item_id?: number | null
  /** 定制项（场景09）没有 SKU，此时靠 inquiry_no 溯源 */
  sku_id: number | null
  fulfillment_sku_id?: number | null
  fulfillment_sku_code?: string | null
  sku_code?: string | null
  sku_name?: string | null
  inquiry_id?: number | null
  inquiry_no?: string | null
  is_custom?: boolean
  specification?: string | null
  quantity: number
  quantity_exact?: string
  cost_snapshot: number | null
  cost_snapshot_exact?: string | null
  logistics_cost_snapshot: number | null
  standard_price_snapshot?: number | null
  recommended_price_snapshot?: number | null
  recommended_price_snapshot_exact?: string | null
  minimum_price_snapshot?: number | null
  review_floor?: string
  /** 价格来源快照（方案 §4.1）：customer_specific/level/general，空=手工价 */
  price_source?: string | null
  customer_level_snapshot?: string | null
  quoted_price: number
  quoted_price_exact?: string | null
  amount: number
  amount_exact?: string | null
  profit_snapshot: number | null
  profit_rate_snapshot: number | null
  approval_required: boolean
  approval_reason?: string | null
  remark?: string | null
}

export interface FreightInfo {
  payer: string
  has_company: boolean
  company_estimate: string | null
}

export interface QuoteChargeRow {
  freight_feedback?: {message:string;eligible:boolean}
  id: number
  charge_type: string
  type_label?: string | null
  description?: string | null
  /**
   * 费用金额。**后端是 Decimal，序列化后到手上是字符串**（如 `"30.00"`），
   * 不是 number —— 之前这里标成 `number`，于是报价详情「补填运费」那一步
   * 直接 `amount.toFixed(2)`，一打开就抛 `toFixed is not a function`。
   * 展示一律走 `formatMoney(amount_exact ?? amount)`，不要对 amount 做算术或 .toFixed。
   */
  amount: number | string
  amount_exact?: string | null
  is_discount: boolean
  /** 后端判定：这条费用是不是"向客户收取的运费"（只认分类码物流，不看说明文字） */
  is_logistics?: boolean
  /**
   * 运费被业务确认的时刻。
   *
   * `null` = **尚未确认**。注意金额为 0 **不等于**已确认零运费：
   * 空输入与"明确是零运费"必须分得开，正式发送要求后者。
   */
  logistics_confirmed_at?: string | null
  freight_payer?: string
  company_freight?: string
  freight_payer_code?: 'company' | 'customer'
}

export interface ApprovalRecordRow {
  id: number
  action: string
  comment?: string | null
  approver_id?: number | null
  approver_name?: string | null
  created_at: string
}

/**
 * 后端在**写入口与版本详情**的响应体里附带的主数据提醒（§8.14 复审）。
 *
 * 内容是"哪个 SKU 的哪些字段还没确认"（例如「ZX-6040 的「规格、单位」主数据尚未确认」）。
 * 为什么放在 `data` 里而不是 `message`：统一客户端只把 `data` 交给页面，
 * `message` 到不了界面（`_with_master_warnings` 的注释里写着这个坑）。
 *
 * 前端必须**接住并持续显示**：只闪一次 Toast 的话，刷新页面、换个人打开就看不到了，
 * 用户往往到"发送被拒"时才知道是主数据的问题。
 */
export type WithMasterWarnings<T> = T & { master_warnings?: string[] }

export interface QuoteVersionDetail {
  /** 当前操作者的整单价格权限。正式提交时由后端复核。 */
  price_review?: { requires_approval?: boolean; blocked_reason?: string }
  cancelled_jst_orders?: { order_id: string; submitted_at: string | null; cancelled_at: string }[]
  cancelled_jst_order_id?: string | null
  order_progress?: string | null
  submitted_jst_order_id?: string | null
  has_active_order?: boolean
  has_order_history?: boolean
  active_order?: { id: number; order_no: string } | null
  version_order_cancelled?: boolean
  cost_problems?: { item_id: number; sku_id: number | null; label: string; reason: string }[]
  version: QuoteVersion
  /** 后端统一的金额汇总（货款/运费/其他费用/优惠/合计），页面直接用它 */
  summary?: QuoteAmountSummary
  /**
   * 审批时只检查已录入费用异常。正式下单额外检查承担方和金额。
   * 与 `master_warnings` 同一性质：要**持续显示**，不能只闪一次 Toast。
   */
  freight_unconfirmed_reason?: string | null
  order_freight_reason?: string | null
  freight_info?: FreightInfo
  quote: Quote | null
  items: QuoteItemRow[]
  charges: QuoteChargeRow[]
  approval: {
    id: number
    status: string
    current_node?: string | null
    applicant_id?: number | null
    summary?: (ApprovalSummary & Record<string, unknown>) | null
    created_at: string
    finished_at?: string | null
    records: ApprovalRecordRow[]
  } | null
}

export interface VersionComparisonRow {
  version_id: number
  version_no: number
  approval_status: string
  currency: string
  item_count: number
  sku_count: number
  quantity: number
  amount_total: number
  amount_total_exact?: string | null
  charge_amount: number
  discount_amount: number
  total_amount: number
  cost_total: number | null
  profit_total: number | null
  margin: number | null
  avg_price: number | null
  avg_cost: number | null
  /** 单件成本口径（= 商品成本 + 运费；与核价 base_cost 一致）。 */
  unit_cost?: number | null
  unit_price?: number | null
  unit_profit?: number | null
  /** 整版加权的基准线（单 SKU 的价没法直接和整版均价比，所以按数量加权）。 */
  unit_floor?: number | null
  unit_standard?: number | null
  unit_recommended?: number | null
  approval_required: boolean
  created_at: string
  sent_at?: string | null
  accepted_at?: string | null
  trade_terms?: string | null
  payment_terms?: string | null
  charges: QuoteChargeRow[]
}

export interface VersionComparisonChange {
  sku_id: number | null
  sku_name?: string | null
  reason?: string
  field: 'unmatched' | 'added' | 'removed' | 'quantity' | 'quoted_price' | 'charge_amount' | 'discount_amount'
  before: number | null
  after: number | null
  before_exact?: string | null
  after_exact?: string | null
}

export interface VersionComparisonDiff {
  from_version_no: number
  to_version_no: number
  amount_delta: number
  amount_delta_exact?: string | null
  profit_delta: number | null
  profit_delta_exact?: string | null
  margin_delta: number | null
  changes: VersionComparisonChange[]
}

export interface VersionComparison {
  versions: VersionComparisonRow[]
  diffs: VersionComparisonDiff[]
  latest_version_id: number | null
}

interface ApprovalSummary {
  shipping_lines?: import('./sample').ShippingLine[]
  quote_no?: string
  version_no?: number
  reason?: string
  offending?: Array<{ sku_code: string; quoted_price?: string | number | null; minimum_price?: string | number | null; profit_rate?: number | null; reason?: string }>
  authorized_min_margin?: number
  current_assignee_name?: string | null
  co_sign?: { label?: string; permission_code?: string; role_codes?: string[]; status?: string } | null
  auto_passed?: boolean
}

export interface ApprovalRow {
  can_approve: boolean
  id: number
  business_type: string
  /** 分类名：报价审批 / 寄样审批 */
  business_type_label?: string
  business_id: number
  status: string
  status_label: string
  current_node?: string | null
  applicant_id?: number | null
  applicant_name?: string | null
  summary?: ApprovalSummary | null
  created_at: string
  finished_at?: string | null
  quote_id?: number | null
  quote_no?: string | null
  version_id?: number | null
  version_no?: number | null
  total_amount?: number | null
  customer_name?: string | null
  // ---- 寄样审批（business_type='sample_shipment'）----
  sample_id?: number | null
  sample_no?: string | null
  owner_name?: string | null
  recipient?: string | null
  payer?: 'company' | 'customer' | string | null
  payer_label?: string | null
  carrier?: string | null
  shipping_fee?: string | null
  note?: string | null
  decided_at?: string | null
  comment?: string | null
}

export function listQuotes(query: {
  keyword?: string
  status?: string
  quote_type?: 'ordinary' | 'distribution'
  scope?: 'active' | 'history'
  opportunity_id?: number
  customer_id?: number
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<Quote>>('/quotes', query)
}

export function archiveQuotes(ids: number[], restore: boolean, reason?: string) {
  return api.post<null>('/quotes/archive', {ids, restore, reason})
}

export function createQuote(payload: {
  stock_lines?: Array<{ sku_id: number; quantity: string; quoted_price?: string } |
    { inquiry_id: number; quantity: string; quoted_price: string; unit_cost: string; spec_snapshot?: string }>
  stock_line?: { sku_id: number; quantity: string }
  opportunity_id?: number
  customer_id?: number
  /** 负责人：不填 = 当前用户自己 */
  owner_id?: number
  distribution_pricing?: boolean
  valid_until?: string
}) {
  return createWithRetry<WithMasterWarnings<{ quote_id: number; version_id: number; warnings?: string[] }>>(
    '/quotes', payload, payload.opportunity_id ?? payload.customer_id,
  )
}

export function deleteArchivedQuotes(ids: number[]) {
  return api.post<{ deleted_count: number }>('/quotes/archive-delete', { ids })
}

export function batchDeleteQuotes(ids: number[]) {
  return api.post<{ deleted_count: number }>('/quotes/batch-delete', { ids })
}

export function deleteQuote(quoteId: number) {
  return api.delete<null>(`/quotes/${quoteId}`)
}

/** 作废已发送/已接受的报价：保留记录，必须填原因；作废后不能再发送/改版/转单。 */
export function voidQuote(quoteId: number, reason: string) {
  return api.post<null>(`/quotes/${quoteId}/void`, { reason })
}

export function refreshQuoteCosts(versionId: number) {
  return api.post<{ refreshed: number }>(`/quote-versions/${versionId}/cost-refresh`)
}

export function listQuoteVersions(quoteId: number) {
  return api.get<QuoteVersion[]>(`/quotes/${quoteId}/versions`)
}

/** A09：草稿版本"价格已有更新"检测 */
export function getPriceDrift(versionId: number) {
  return api.get<{
    any_drift: boolean
    items: Array<{
      item_id: number
      sku_code: string | null
      quoted_price: number | null
      current_applicable: number | null
      source: string | null
      hand_priced: boolean
      drift: boolean
    }>
  }>(`/quote-versions/${versionId}/price-drift`)
}

/** 一键把系统带价的明细刷新到当前适用价（手工价不动） */
/** 报价草稿刷新主数据前的预览：会变什么、能不能刷。 */
export interface QuoteMasterRefreshPreview {
  item_id: number
  sku_id: number
  sku_code: string
  /** 明细当前引用的主数据版本（空 = 生成时还没有可引用的已确认版本） */
  master_version_no: number | null
  /** 从未引用过任何已确认版本 —— 它最需要刷新（刷新才会把版本号钉上去） */
  never_referenced: boolean
  confirmed_version_no: number | null
  unconfirmed: string[]
  unconfirmed_labels: string[]
  changes: { field: string; label: string; before: string | null; after: string | null }[]
}

export interface QuoteMasterRefreshState {
  items: QuoteMasterRefreshPreview[]
  changed_count: number
  never_referenced_count: number
  item_count: number
  display_field_labels: string[]
  /** 已发送 / 已审批的版本为 false（内容是对客承诺，只能新建版本） */
  refreshable: boolean
  sent: boolean
  blocked_reason?: string
  message: string
}

export function getQuoteMasterRefreshPreview(versionId: number) {
  return api.get<QuoteMasterRefreshState>(`/quote-versions/${versionId}/master-refresh-preview`)
}

/**
 * **一键修复：接入最新已确认主数据**（主人 2026-10-10 拍板的方案二）。
 *
 * 为什么要有这条**独立于价格**的路：黄条说"没有可引用的已确认主数据版本"，
 * 用户去产品中心确认完回来点「刷新主数据」，**黄条还在** —— 因为刷新走的是
 * 重新核价，而它在"手工定价"或"查不到价"时直接跳过整条明细。
 * 于是「接主数据」被「查不到价」挡住了。
 *
 * 主数据版本号回答的是"这一行对着哪一版名称/规格/单位"，与卖多少钱无关，
 * 所以这条接口**只重建对客三字段 + 钉版本号，价格/成本/利润一个字不动**。
 */
export function linkMasterData(versionId: number) {
  return api.post<{
    linked: number
    already_linked: number
    missing: { item_id: number; sku_code: string; missing_labels: string[] }[]
    missing_count: number
    message: string
  }>(`/quote-versions/${versionId}/link-master`)
}

export function refreshPrices(versionId: number) {
  return api.post<{ refreshed: number; skipped: number }>(
    `/quote-versions/${versionId}/price-refresh`,
  )
}

/**
 * 新建报价版本。
 *
 * ⚠️ 这个动作**不是「多一份草稿」**：它会切换当前版本、把报价状态改回草稿、
 * 并自动结束旧版还在走的审批流程，而系统里没有撤销入口。
 * 后端因此要求 `confirm=true`；不带会返回 42206 并给出「点了会怎样」的说明
 * （由 `ConfirmRequiredModal` 展示给用户确认）。
 */
export function createQuoteVersion(quoteId: number, confirm = false, requestKey?: string) {
  return api.post<QuoteVersion>(
    `/quotes/${quoteId}/versions${confirm ? '?confirm=true' : ''}`,
    undefined,
    requestKey ? { headers: { 'X-Request-Key': requestKey } } : undefined,
  )
}

/** 报价多方案对比（What-if）：逐版本汇总 + 与上一版的差异明细。 */
export function compareQuoteVersions(quoteId: number) {
  return api.get<VersionComparison>(`/quotes/${quoteId}/version-comparison`)
}

export function getQuoteVersion(versionId: number) {
  // 详情一直带 `master_warnings`：明细页据此**持续显示**未确认状态（§8.14 复审）
  return api.get<WithMasterWarnings<QuoteVersionDetail>>(`/quote-versions/${versionId}`)
}

export function updateQuoteVersion(versionId: number, payload: Record<string, unknown>) {
  return api.patch<QuoteVersion>(`/quote-versions/${versionId}`, payload)
}

export function updateQuoteItem(itemId: number, payload: Record<string, unknown>) {
  return api.patch<WithMasterWarnings<QuoteItemRow>>(`/quote-items/${itemId}`, payload)
}

/** 追加一条明细（逐条录需求时用）。 */
export function addQuoteVersionItem(versionId: number, payload: Record<string, unknown>) {
  return api.post<WithMasterWarnings<QuoteItemRow>>(`/quote-versions/${versionId}/items`, payload)
}

/**
 * 整版替换明细（界面"保存整版"用）。
 *
 * body 是**裸数组**（后端签名是 `items: list[QuoteItemInput]`），不是 `{items: [...]}`。
 */
export function setQuoteVersionItems(versionId: number, items: Record<string, unknown>[]) {
  // 返回的是**重算后的版本**（后端 ok(serialize_version(...))），不是明细数组，
  // 并附带 `master_warnings`（哪些明细的主数据还没确认）
  return api.post<WithMasterWarnings<QuoteVersion>>(`/quote-versions/${versionId}/items/batch`, items)
}

export function addQuoteCharge(versionId: number, payload: Record<string, unknown>) {
  return api.post<QuoteChargeRow>(`/quote-versions/${versionId}/charges`, payload)
}

/**
 * 改一条附加费用（03-API §22）。只传要改的字段。
 *
 * 锁版（已提交审批 / 已发送）之后**只有运费**能改 —— 判据在后端
 * `quote/service.py::ensure_charge_change_allowed`，前端只管把入口露出来。
 *
 * 后端一直有这个端点，是前端从来没接过（从前只能"删了再加"）——
 * 而"再加"会把两条运费**累加**进总额，2026-10-14 修的正是这个坑。
 */
export function updateQuoteCharge(chargeId: number, payload: Record<string, unknown>) {
  return api.patch<QuoteChargeRow>(`/quote-charges/${chargeId}`, payload)
}

export function deleteQuoteCharge(chargeId: number) {
  return api.delete<null>(`/quote-charges/${chargeId}`)
}

export function submitApproval(versionId: number, reason?: string) {
  return api.post<{ approval_required: boolean; approval_id: number | null; auto_passed?: boolean; version: QuoteVersion }>(
    `/quote-versions/${versionId}/submit-approval`,
    { reason },
  )
}

export function withdrawApproval(versionId: number) {
  return api.post<null>(`/quote-versions/${versionId}/withdraw-approval`)
}

export function markSent(versionId: number, payload: { channel: string; receiver?: string; request_key?: string }) {
  return api.post<QuoteVersion>(`/quote-versions/${versionId}/mark-sent`, payload)
}

/** 一条发送记录（谁、什么渠道、发给了谁、什么时候）。 */
export interface QuoteSendLogRow {
  id: number
  channel: string
  receiver: string | null
  status: string
  sent_at: string
}

/**
 * 这份报价版本**发过给谁**。
 *
 * ⚠️ 接口一直都在（后端 `GET /quote-versions/{id}/send-logs`，还专门做了数据范围校验
 * ——发送记录里有收件人，不校验就能看到别人把报价发给了谁），但**前端一直没有入口**：
 * 用户登记完"标记已发送"之后，界面上再也看不到自己登记过什么，"发给谁"这件事
 * 变成了不可核对的黑盒（主人 2026-10-12 反馈：连"是发给客户还是发给主管"都看不出来）。
 */
export function getSendLogs(versionId: number) {
  return api.get<QuoteSendLogRow[]>(`/quote-versions/${versionId}/send-logs`)
}

export function acceptQuote(versionId: number) {
  return api.post<QuoteVersion>(`/quote-versions/${versionId}/accept`)
}

export function declineQuote(versionId: number, reason?: string) {
  return api.post<QuoteVersion>(`/quote-versions/${versionId}/reject`, { reason })
}

/** 转交待审批单给同事（03-API §23）：转的是处理权，不是权限。 */
export function transferApproval(id: number, to_user_id: number, comment?: string) {
  return api.post<ApprovalRow>(`/approvals/${id}/transfer`, { to_user_id, comment })
}

export function listApprovals(query: { status?: string; mine?: boolean; pending_for_me?: boolean; business_type?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<ApprovalRow>>('/approvals', query)
}

export function approveApproval(id: number) {
  return api.post<{ current_node: 'co_sign' } | null>(`/approvals/${id}/approve`)
}

export function rejectApproval(id: number, comment?: string) {
  return api.post<null>(`/approvals/${id}/reject?comment=${encodeURIComponent(comment ?? '')}`)
}

/** 下载报价单 PDF：接口要带 token，所以先用 axios 取 blob 再触发浏览器下载。 */
export function downloadQuotePdf(versionId: number, filename: string) {
  return api.download(`/quote-versions/${versionId}/pdf`, filename)
}

export function setQuoteInvoice(versionId:number,payload:{invoice_type:'none'|'normal'|'special';tax_rate:string;price_includes_tax:boolean;replace_manual_tax:boolean}) {
  return api.put<QuoteVersion>(`/quote-versions/${versionId}/invoice`,payload)
}
