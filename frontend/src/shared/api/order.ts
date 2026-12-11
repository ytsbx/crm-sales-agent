import { api } from './client'
import { createWithRetry } from './create-with-retry'
import type { PageResult } from '../types'

export interface Order {
  id: number
  order_no: string
  customer_id: number
  customer_name?: string | null
  opportunity_id?: number | null
  quote_id?: number | null
  quote_version_id?: number | null
  owner_id?: number | null
  owner_name?: string | null
  /** 签单归属（文档 :61）：与 owner 不同时说明这张单的业绩算谁 */
  sales_owner_id?: number | null
  sales_owner_name?: string | null
  currency: string
  total_amount: number
  total_amount_exact?: string | null
  /**
   * 订单金额组成（2026-10-09「产品价格与运费分离」）。
   *
   * ⚠️ 这几个值**已经含在** `total_amount` 里，只用于分项展示，
   * 不要再相加到总额上。`null` = 历史订单没留存该口径，页面写"待核实"，
   * **不要**回查报价拿今天的数来填。
   */
  goods_amount?: number | null
  goods_amount_exact?: string | null
  logistics_amount?: number | null
  logistics_amount_exact?: string | null
  freight_payer?: 'company' | 'customer' | null
  other_charge_amount?: number | null
  other_charge_amount_exact?: string | null
  discount_amount?: number | null
  discount_amount_exact?: string | null
  /** 转单时冻结的产品核价口径；null=历史订单（含运费的老口径） */
  pricing_basis?: string | null
  received_amount: number
  received_amount_exact?: string | null
  unreceived_amount: number
  unreceived_amount_exact?: string | null
  overpayment_amount?: number
  overpayment_amount_exact?: string | null
  status: string
  status_label: string
  erp_order_id?: string | null
  jst_o_id?: string | null
  delivery_date?: string | null
  delivery_kind?: 'shipping' | 'arrival' | null
  transit_days?: number | null
  plan_offsets?: Record<string, number> | null
  shipment_date?: string | null
  payment_terms?: string | null
  remark?: string | null
  item_count: number
  created_at: string
}

export interface OrderItem {
  id: number
  order_id: number
  sku_id: number | null
  inquiry_id?: number | null
  inquiry_no_snapshot?: string | null
  sku_code?: string | null
  sku_snapshot?: string | null
  specification?: string | null
  quantity: number
  unit_price: number
  unit_price_exact?: string | null
  amount: number
  amount_exact?: string | null
  remark?: string | null
}

export interface OrderStatusRow {
  id: number
  old_status?: string | null
  old_status_label?: string | null
  new_status: string
  new_status_label: string
  source: string
  operator_name?: string | null
  remark?: string | null
  created_at: string
}

export interface Receivable {
  id: number
  order_id: number
  order_no?: string | null
  plan_name: string
  due_date: string
  amount: number
  amount_exact?: string
  received_amount_exact?: string
  received_amount: number
  remaining_amount: number
  remaining_amount_exact?: string | null
  /** 是否存在阻止删除应收期的待确认回款、已确认回款或收款分配。 */
  has_payment_record?: boolean
  status: string
  status_label: string
  remark?: string | null
  /** 币种（第九批 §9.9）：跟着订单走，前端不能假设是人民币 */
  currency?: string | null
}

export interface Payment {
  id: number
  order_id: number
  order_no?: string | null
  receivable_plan_id?: number | null
  plan_name?: string | null
  received_date: string
  received_amount_exact?: string
  allocated_amount_exact?: string
  unallocated_amount_exact?: string
  received_amount: number
  payment_method?: string | null
  voucher_note?: string | null
  voucher_file_id?: number | null
  voucher_file_name?: string | null
  status: string
  status_label: string
  confirmed_by_name?: string | null
  confirmed_at?: string | null
  /** 已确认回款被财务作废时的人、时间与原因（2026-11-25）。 */
  voided_by?: number | null
  voided_by_name?: string | null
  voided_at?: string | null
  void_reason?: string | null
  created_at: string
  /** 币种（第九批 §9.9）：回款跟着订单币种，不能写死人民币 */
  currency?: string | null
  /**
   * 这笔钱**实际分到哪几期、各多少**（第十批，主人 2026-10-13 拍板）。
   *
   * ⚠️ 它与 `receivable_plan_id`（**登记时选的那一期**）不是一回事：
   * 超收时多出来的部分会按到期日自动抵到后续期，两者就不一致了。
   * 列表上"登记的期"与这里的分配合起来看，才知道这笔钱到底冲了哪几期。
   */
  allocated_amount?: number
  unallocated_amount?: number
  allocation_mode?: string
  /** 整笔到账金额仍是 received_amount；此字段是当前查询期的分配金额。 */
  plan_allocated_amount?: number
  allocations?: PaymentAllocationRow[]
}

export interface PaymentAllocationRow {
  plan_id: number
  plan_name: string
  due_date?: string | null
  amount_exact?: string
  amount: number
  /** `auto` = 确认时按到期日自动分；`manual` = 人工调整过 */
  source: string
}

export interface FinanceSummary {
  order_amount: number
  order_amount_exact?: string | null
  net_order_amount?: number
  net_order_amount_exact?: string | null
  returned_amount?: number
  returned_amount_exact?: string | null
  return_offset_amount?: number
  return_offset_amount_exact?: string | null
  return_refund_amount?: number
  return_refund_amount_exact?: string | null
  return_refunded_amount?: number
  return_refunded_amount_exact?: string | null
  refund_pending_amount?: number
  refund_pending_amount_exact?: string | null
  planned_amount: number
  planned_amount_exact?: string | null
  received_amount: number
  received_amount_exact?: string | null
  net_received_amount?: number
  net_received_amount_exact?: string | null
  allocated_amount: number
  allocated_amount_exact?: string | null
  unallocated_amount: number
  unallocated_amount_exact?: string | null
  unsettled_plan_amount: number
  unsettled_plan_amount_exact?: string | null
  pending_confirm_amount: number
  pending_confirm_amount_exact?: string | null
  unreceived_amount: number
  unreceived_amount_exact?: string | null
  overpayment_amount?: number
  overpayment_amount_exact?: string | null
  plan_count: number
  overdue_count: number
}

export function listOrders(query: {
  keyword?: string
  status?: string
  customer_id?: number
  opportunity_id?: number
  page?: number
  page_size?: number
  mine?: boolean
  sort?: 'newest' | 'oldest' | 'delivery'
  /** 2026-12-08：订单中心四个独立搜索框，输入即查 */
  order_no?: string
  customer_name?: string
  product_name?: string
  model?: string
}) {
  return api.get<PageResult<Order>>('/orders', query)
}

export function getOrder(id: number) {
  return api.get<Order>(`/orders/${id}`)
}

/**
 * 转销售订单。
 *
 * ⚠️ 点一下会**生成正式订单 + 复制全部明细 + 建应收计划**，
 * 订单是正式履约依据。后端要求 `confirm=true`（不带返回 42206 + 说明）。
 *
 * 应收计划由 `payload.receivable_plan` 决定（2026-10-13 改动三）：
 * **不传 = 一条「全款」**（老行为）；传 `{ratios, due_dates, names}` 就按期数建。
 */
export function convertToOrder(
  versionId: number,
  payload: Record<string, unknown> = {},
  confirm = false,
) {
  return api.post<{ order_id: number; order_no: string }>(
    `/quote-versions/${versionId}/convert-to-order${confirm ? '?confirm=true' : ''}`,
    payload,
  )
}

/** 手工建订单（API §27 POST /orders）。线下签约/补录历史单用；
 * 正常订单走 convertToOrder（报价版本转订单）。总额由后端计算。 */
export function createOrder(payload: {
  request_key?: string
  customer_id: number
  items: Array<{
    sku_id: number
    quantity: number | string
    unit_price: number | string
    specification?: string
    remark?: string
  }>
  opportunity_id?: number
  quote_id?: number
  owner_id?: number
  currency?: string
  customer_freight_amount?: string
  delivery_date?: string
  payment_terms?: string
  remark?: string
  jst_o_id?: string
}) {
  return api.post<{ order_id: number; order_no: string; total_amount: number; currency?: string }>('/orders', payload)
}

/** 订单接号（二期第 1 步）：填/改聚水潭内部订单号 o_id；传 null 清除。 */
export function updateOrderJstLink(orderId: number, jst_o_id: string | null) {
  return api.patch<Order>(`/orders/${orderId}`, { jst_o_id })
}

export function listOrderItems(orderId: number) {
  return api.get<OrderItem[]>(`/orders/${orderId}/items`)
}

export function listOrderStatusHistory(orderId: number) {
  return api.get<OrderStatusRow[]>(`/orders/${orderId}/status-history`)
}

export function changeOrderStatus(orderId: number, status: string, remark?: string) {
  return api.post<Order>(`/orders/${orderId}/status`, { status, remark })
}

export function cancelOrder(orderId: number, reason?: string) {
  return api.post<Order>(`/orders/${orderId}/cancel`, reason ? { reason } : undefined)
}

/** 恢复已取消的订单：保留编号与明细；原应收与批次仍为已取消，需重新生成/重排。 */
export function restoreOrder(orderId: number) {
  return api.post<Order>(`/orders/${orderId}/restore`)
}

export function getErpReadiness() {
  return api.get<{ configured: boolean }>('/integrations/erp/readiness')
}

/**
 * 推送 ERP/MES。
 *
 * ⚠️ 这是**写进外部系统**的动作：配置齐全时会真的在对方系统建单，本系统撤回不了。
 * 后端要求 `confirm=true`（不带返回 42206 + 订单号/客户/金额说明）。
 */
export function syncErp(orderId: number, confirm = false) {
  return api.post<{
    pushed: boolean
    already_synced?: boolean
    erp_order_id?: string | null
    message?: string
  }>(`/orders/${orderId}/sync-erp${confirm ? '?confirm=true' : ''}`)
}

/** 拉取并回写履约状态（API §27 POST /orders/{id}/refresh-status）。
 *
 * 与 `GET /integrations/erp/orders/{id}/status` 同一实现；订单详情页用这个
 * "就地刷新"更自然。
 */
export function refreshStatus(orderId: number) {
  return api.post<{
    status: string
    status_label: string
    changed: boolean
    raw_status?: string | null
    shipped_at?: string | null
  }>(`/orders/${orderId}/refresh-status`)
}

/** @deprecated 用 refreshStatus() —— 文档定义的是 POST /orders/{id}/refresh-status。 */
export function refreshErpStatus(orderId: number) {
  return api.get<{
    status: string
    status_label: string
    changed: boolean
    raw_status?: string | null
    shipped_at?: string | null
  }>(`/integrations/erp/orders/${orderId}/status`)
}

export function repurchase(orderId: number) {
  return api.post<{ opportunity_id: number }>(`/orders/${orderId}/repurchase`)
}

export function listOrderReceivables(orderId: number) {
  return api.get<Receivable[]>(`/orders/${orderId}/receivables`)
}

export function generateReceivables(orderId: number, payload: Record<string, unknown>) {
  return createWithRetry<Receivable[]>(`/orders/${orderId}/receivables/generate`, payload)
}

export function createReceivable(orderId: number, payload: { plan_name: string; due_date: string; amount: string }) {
  return createWithRetry<Receivable>(`/orders/${orderId}/receivables`, payload)
}

/** 建应收节点（API §29 POST /receivables，order_id 放在 body 里）。 */
export function createReceivableStandalone(payload: Record<string, unknown>) {
  return api.post<Receivable>('/receivables', payload)
}

/** 单个应收节点（API §29 GET /receivables/{id}）。 */
export function getReceivable(id: number) {
  return api.get<Receivable>(`/receivables/${id}`)
}

/**
 * 删应收节点（API §29 DELETE /receivables/{id}）。
 *
 * 后端带锁、并拦"已有回款记录"的节点（会返回 400 并说清原因）；
 * 删完会在同一个事务里同步「收款」跟单节点。
 */
export function deleteReceivable(id: number) {
  return api.delete(`/receivables/${id}`)
}

/** 改应收节点 —— 部分更新，只传要改的字段（API §29 PATCH /receivables/{id}）。 */
export function updateReceivable(id: number, payload: Record<string, unknown>) {
  return api.patch<Receivable>(`/receivables/${id}`, payload)
}

/** 单个回款（API §30 GET /payments/{id}）。 */
export function getPayment(id: number) {
  return api.get<Payment>(`/payments/${id}`)
}

/** 改回款登记 —— 只有待确认的能改（API §30 PATCH /payments/{id}）。 */
export function updatePayment(id: number, payload: Record<string, unknown>) {
  return api.patch<Payment>(`/payments/${id}`, payload)
}

export function listOrderPayments(orderId: number) {
  return api.get<Payment[]>(`/orders/${orderId}/payments`)
}

export function orderFinanceSummary(orderId: number) {
  return api.get<FinanceSummary>(`/orders/${orderId}/finance-summary`)
}

export function listReceivables(query: { status?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<Receivable>>('/receivables', query)
}

export function listPayments(query: { status?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<Payment>>('/payments', query)
}

/**
 * 人工调整一笔回款的分配（第十批主人定的口径）。
 *
 * **整份替换**：传进去的就是这笔回款的全部分配，没传的期即不分配 ——
 * 这样后端审计里"原归属 → 新归属"是一条清晰对照，而不是一串增删改。
 * 金额合计不得超过回款金额（后端会 422）。
 */
export function updatePaymentAllocations(
  paymentId: number,
  payload: { allocations: Array<{ plan_id: number; amount: string }>; reason: string },
) {
  return api.put<{ allocations: PaymentAllocationRow[]; reason: string }>(
    `/payments/${paymentId}/allocations`,
    payload,
  )
}

export function createPayment(payload: Record<string, unknown>) {
  return api.post<Payment>('/payments', payload)
}

export function uploadPaymentVoucher(id: number, file: File) {
  const form = new FormData()
  form.append('file', file)
  return api.upload<{ voucher_file_id: number; voucher_file_name: string }>(
    `/payments/${id}/voucher`,
    form,
  )
}

export function deletePaymentVoucher(id: number) {
  return api.delete<null>(`/payments/${id}/voucher`)
}

export function downloadPaymentVoucher(id: number, filename: string) {
  return api.download(`/payments/${id}/voucher`, filename)
}

export function previewPaymentConfirmation(id: number) {
  return api.get<{
    received_amount_exact: string
    outstanding_amount_exact: string
    overpayment_amount_exact: string
    voucher_file_id: number | null
  }>(`/payments/${id}/confirm-preview`)
}

export function confirmPayment(id: number, overpayment?: { overpayment_amount: string; overpayment_reason: string }) {
  return api.post<Payment>(`/payments/${id}/confirm`, { comment: '核对通过', ...overpayment })
}

export function rejectPayment(id: number, comment?: string) {
  return api.post<Payment>(`/payments/${id}/reject`, { comment })
}

/**
 * 财务作废**已确认**回款（2026-11-25 主人拍板 A 方案）。
 *
 * 与 reject 的区别：驳回只发生在待确认；作废发生在钱已经入账之后。
 * 作废后记录、分配、凭证都保留，只是不再计入已收金额，应收期状态随之回退。
 */
export function voidPayment(id: number, reason: string) {
  return api.post<Payment>(`/payments/${id}/void`, { reason })
}

// ---------------------------------------------------------------- 跟单里程碑（模块⑤）

export interface OrderMilestoneRow {
  id: number
  node: string
  label: string
  planned_date: string | null
  actual_date: string | null
  status: 'done' | 'overdue' | 'pending' | 'skipped'
  status_label: string
  skip_reason?: string | null
  skipped_by?: number | null
  skipped_at?: string | null
  // 方案 :103 要求节点记录责任人、来源证据、逾期原因
  owner_id?: number | null
  /** 责任人姓名（后端随节点返回，避免前端再用"前 100 个用户"反查） */
  owner_name?: string | null
  evidence?: string | null
  overdue_reason?: string | null
  remark?: string | null
}

export function listOrderMilestones(orderId: number) {
  return api.get<OrderMilestoneRow[]>(`/orders/${orderId}/milestones`)
}

/** 保存本单适用的固定节点；未勾选节点从倒排、影响面和提醒里退出。 */
export function updateOrderMilestoneScope(orderId: number, nodes: string[]) {
  return api.patch<{ nodes: string[] }>(`/orders/${orderId}/milestone-scope`, { nodes })
}

export function updateOrderMilestone(
  orderId: number,
  milestoneId: number,
  payload: {
    skipped?: boolean
    skip_reason?: string | null
    planned_date?: string | null
    actual_date?: string | null
    owner_id?: number | null
    evidence?: string | null
    overdue_reason?: string | null
    remark?: string | null
  },
) {
  return api.patch<OrderMilestoneRow>(`/orders/${orderId}/milestones/${milestoneId}`, payload)
}

export function replanOrderMilestones(orderId: number) {
  return api.post<{ changed: number }>(`/orders/${orderId}/milestones/replan`)
}

// ---- 发货批次（§3.5/场景13：分批发货，首批不结束整单）----

export interface ShipmentBatchRow {
  id: number
  batch_no: number
  status: string
  status_label: string
  planned_date?: string | null
  actual_ship_date?: string | null
  logistics_company?: string | null
  tracking_no?: string | null
  company_freight_amount?: string | null
  customer_freight_amount?: string | null
  /** 这一批自己的偏差天数（§9.8）：已发的＝实际−计划，未发的＝今天−计划（已拖几天） */
  deviation_days?: number | null
  /** 这一批是不是真的晚了（已发晚于计划 / 未发且已过期） */
  late?: boolean
  overdue_reason?: string | null
  remark?: string | null
  items: Array<{ order_item_id: number; sku: string | null; planned_qty: number; planned_qty_exact?: string; shipped_qty: number; shipped_qty_exact?: string }>
}

export interface ShipmentOverview {
  items: Array<{
    order_item_id: number
    sku: string
    specification?: string | null
    ordered: number
    ordered_exact?: string
    planned: number
    planned_exact?: string
    shipped: number
    shipped_exact?: string
    remaining: number
    remaining_exact?: string
    unplanned: number
    unplanned_exact?: string
  }>
  batches: ShipmentBatchRow[]
  summary: {
    ordered: number
    ordered_exact?: string
    planned: number
    planned_exact?: string
    shipped: number
    shipped_exact?: string
    remaining: number
    remaining_exact?: string
    /** 整单是否发完（逐明细按数量判，不是数批次） */
    all_shipped: boolean
    batch_count: number
    late_batch_count: number
    /** 各批偏差里的最大值（**批次口径**，未发批次的逾期天数也会算进来） */
    max_deviation_days: number | null
    /**
     * 整单结论：最后一批（按实际最晚发货日）比建议发货日晚了几天。
     * **只有整单发完才有值**（§9.8 复审）—— 未发完时是 null，
     * 由 `all_shipped` / `remaining` 说明进度，不要拿它当"这单的结果"。
     */
    last_batch_vs_delivery_days: number | null
    /** 上面那个偏差比的是"发货"还是"到货"；系统里目前只算发货口径 */
    last_batch_vs_delivery_basis: string
    suggested_ship_date: string | null
    /** 还没发完的批次数。**不能拿它代表整单发完**：剩货没排批次时它是 0 */
    pending_batch_count: number
  }
}

export function listOrderShipments(orderId: number) {
  return api.get<ShipmentOverview>(`/orders/${orderId}/shipments`)
}

export function createOrderShipment(
  orderId: number,
  payload: { planned_date?: string | null; remark?: string | null; items: Array<{ order_item_id: number; planned_qty: number | string }> },
) {
  return createWithRetry<{ batch_id: number; batch_no: number }>(`/orders/${orderId}/shipments`, payload)
}

export function shipOrderShipment(
  orderId: number,
  batchId: number,
  payload: {
    actual_ship_date?: string | null
    company_freight_amount?: string | null
    customer_freight_amount?: string | null
    logistics_company?: string | null
    tracking_no?: string | null
    remark?: string | null
    items?: Array<{ order_item_id: number; shipped_qty: number | string }> | null
  },
) {
  return api.post<{ order_status: string; summary: ShipmentOverview['summary'] }>(
    `/orders/${orderId}/shipments/${batchId}/ship`,
    payload,
  )
}

export function cancelOrderShipment(orderId: number, batchId: number) {
  return api.delete<null>(`/orders/${orderId}/shipments/${batchId}`)
}

export function recordShipmentFreight(orderId: number, batchId: number, payer: 'company' | 'customer', amount: string) {
  return api.patch(
    `/orders/${orderId}/shipments/${batchId}/freight`,
    payer === 'company' ? { company_freight_amount: amount } : { customer_freight_amount: amount },
  )
}

/** 改「计划中」批次的计划发货日：必须填原因（写审计）；已发货/已取消的批次会被拒绝。 */
export function rescheduleOrderShipment(
  orderId: number,
  batchId: number,
  payload: { planned_date: string; reason: string },
) {
  return api.patch<{ batch_id: number; batch_no: number; planned_date: string }>(
    `/orders/${orderId}/shipments/${batchId}`,
    payload,
  )
}

// ---------------------------------------------------------------- 交期变更（方案 :105）

export interface DeliveryPlanningInput {
  new_delivery_date: string
  delivery_kind: 'shipping' | 'arrival'
  transit_days: number
  plan_offsets: Record<string, number>
  reason?: string | null
}
export interface PlanningSnapshot {
  delivery_date: string | null
  delivery_kind: 'shipping' | 'arrival' | null
  transit_days: number | null
  plan_offsets: Record<string, number> | null
}
export interface ScheduleChangeAffected {
  planning?: { before: PlanningSnapshot; after: PlanningSnapshot }
  new_shipment_date?: string
  old_shipment_date?: string | null
  nodes: { node: string; label: string; before: string | null; after: string | null }[]
  batches: { batch_id: number; batch_no: number; before: string | null; after: string | null }[]
  /**
   * 旧交期没有可换算的发货日时，系统不猜这批该挪几天，只点名，
   * 由计划员到「发货批次」里逐批改计划日（PATCH /shipments/{batch_id}）。
   */
  batches_to_confirm?: { batch_id: number; batch_no: number; planned_date: string }[]
  applied?: ScheduleChangeAffected | null
}

export interface ScheduleChangeRow {
  id: number
  order_id: number
  old_delivery_date: string | null
  new_delivery_date: string | null
  reason: string | null
  status: 'pending' | 'confirmed' | string
  status_label: string
  owner_id: number | null
  owner_name: string | null
  confirmed_by: number | null
  confirmed_by_name: string | null
  confirmed_at: string | null
  confirm_remark: string | null
  affected: ScheduleChangeAffected | null
  created_at: string | null
}

export function previewScheduleChange(orderId: number, payload: DeliveryPlanningInput) {
  return api.post<{
    new_shipment_date: string
    order_id: number
    old_delivery_date: string | null
    new_delivery_date: string
    shift_days: number | null
    nodes: ScheduleChangeAffected['nodes']
    batches: ScheduleChangeAffected['batches']
    batches_to_confirm: NonNullable<ScheduleChangeAffected['batches_to_confirm']>
  }>(`/orders/${orderId}/schedule-changes/preview`, payload)
}

export function createScheduleChange(
  orderId: number,
  payload: DeliveryPlanningInput,
) {
  return api.post<ScheduleChangeRow>(`/orders/${orderId}/schedule-changes`, payload)
}

export function listScheduleChanges(orderId: number) {
  return api.get<ScheduleChangeRow[]>(`/orders/${orderId}/schedule-changes`)
}

export function confirmScheduleChange(orderId: number, changeId: number, remark?: string) {
  return api.post<ScheduleChangeRow>(
    `/orders/${orderId}/schedule-changes/${changeId}/confirm`,
    { remark: remark ?? null },
  )
}

/** 作废待确认的交期变更单。没有它，一张没人确认的单会永久堵死后续变更。 */
export function cancelScheduleChange(orderId: number, changeId: number, reason?: string) {
  return api.post<ScheduleChangeRow>(
    `/orders/${orderId}/schedule-changes/${changeId}/cancel`,
    { reason: reason ?? null },
  )
}

export interface OrderDraftLine {
  id: number; source_item_id: number; name: string; quantity: number | string; quantity_exact?: string; unit_price: number | string | null; unit_price_exact?: string | null
  specification?: string | null; remark?: string | null
  source_snapshot: { source_item_id: number; original_quantity: string | null; specification?: string | null; remark?: string | null; unit_price?: string | null }
}
export interface OrderDraft {
  id: number; customer_id: number; opportunity_id?: number | null; status: string; revision: number
  source_context: { type: string; id: number; no: string; version: number; quote_id?: number }
  currency: string; delivery_date?: string | null; payment_terms?: string | null; remark?: string | null
  order_id?: number | null; items: OrderDraftLine[]
  created_at?: string | null
  /** 作废信息（原因/操作人/时间）；未作废时为 null */
  cancel?: { reason: string; by: number; at: string } | null
}
export function listOrderDrafts(query: { opportunity_id?: number; status?: string; page?: number; page_size?: number } = {}) { return api.get<PageResult<OrderDraft>>('/order-drafts', query) }
export function getOrderDraft(id: number) { return api.get<OrderDraft>(`/order-drafts/${id}`) }
export function getOrderDraftSource(source: { quote_version_id?: number; inquiry_id?: number }) { return api.get<import('./sample').SampleSourcePreview>('/order-drafts/source', source) }
export function createOrderDraft(payload: Record<string, unknown> | null, sourceId: string) {
  return createWithRetry<OrderDraft>('/order-drafts', payload, sourceId)
}
export function updateOrderDraft(id: number, payload: Record<string, unknown>) { return api.patch<OrderDraft>(`/order-drafts/${id}`, payload) }
/** 作废草稿：软作废，明细/审计/已生成文件都保留。 */
export function cancelOrderDraft(id: number, reason: string) {
  return api.post<OrderDraft>(`/order-drafts/${id}/cancel`, { reason })
}

export function confirmOrderDraft(id: number, revision: number, versionId: number, jstShopId?: string | null) {
  // 确认即推聚水潭：聚水潭建成单才算有单，返回的 order_no 就是对面 o_id
  return api.post<{ order_id: number; order_no: string }>(`/order-drafts/${id}/confirm`, {
    revision, quote_version_id: versionId, jst_shop_id: jstShopId ?? undefined,
  })
}
export function generateOrderDraftDocument(id: number) {
  return createWithRetry<import('./bizdoc').BizDocRow>(`/order-drafts/${id}/documents`, {})
}

/** 二期第 2 步：订单写回聚水潭（人工入箱／写时选店记住上次／未发货才同步作废）。 */
export interface JstShop {
  shop_id: string
  shop_name: string
  site?: string
}

export interface OrderWritebackJob {
  id: number
  kind: 'create' | 'cancel'
  order_id: number
  shop_id: string
  shop_name?: string | null
  status: 'pending' | 'success' | 'failed'
  attempts: number
  last_error?: string | null
  jst_o_id?: string | null
  created_at?: string | null
  finished_at?: string | null
}

export function listJstShops() {
  return api.get<{ items: JstShop[]; last_shop: { shop_id: string; shop_name?: string | null } | null }>('/orders/jst-shops')
}

export function enqueueOrderWriteback(orderId: number, payload: { shop_id: string; shop_name?: string }) {
  return api.post<OrderWritebackJob>(`/orders/${orderId}/jst-writeback`, payload)
}

export function listOrderWritebackJobs(orderId: number) {
  return api.get<{ items: OrderWritebackJob[]; enabled: boolean }>(`/orders/${orderId}/jst-writeback`)
}

export function retryOrderWritebackJob(jobId: number) {
  return api.post<OrderWritebackJob>(`/orders/jst-writeback-jobs/${jobId}/retry`)
}
