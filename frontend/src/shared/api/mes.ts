import { api } from './client'

/** 独立 MES 待确认队列的前端接口封装。 */

export type MesQueueStatus = 'pending' | 'submitted' | 'approved' | 'pushed' | 'not_required'

export interface MesReadiness {
  configured: boolean
  missing_config: string[]
  webhook_configured: boolean
  receiving_factory: string
}

export interface MesShareSummary {
  effective_qty: string
  external_qty: string
  factory_qty: string
  unassigned_qty: string
  factory_stock_qty: string
  factory_production_qty: string
}

export interface MesPushSummary {
  status: string
  message: string | null
  created_at: string | null
  state: string | null
  mes_order_id: string | null
  document_no: string | null
  recovered_by_query: boolean
}

export interface MesQueueItem {
  jst_order_id: number
  plan_id: number | null
  order_no: string
  quote_id: number | null
  quote_no: string
  version_id: number | null
  version_no: number | null
  customer_id: number | null
  customer_name: string
  jst_status: string
  ordered_at: string | null
  eligible: boolean
  blocked_reason: string | null
  queue_status: MesQueueStatus
  status_label: string
  line_count: number
  receiving_factory: string
  promised_date: string | null
  shares_summary: MesShareSummary
  decision_remark: string | null
  submitted_at: string | null
  approved_at: string | null
  pushed_at: string | null
  last_push: MesPushSummary | null
}

export interface MesQueueResult {
  items: MesQueueItem[]
  page: number
  page_size: number
  total: number
  counts: Record<string, number>
}

export interface MesPlanLine {
  quote_item_id: number
  line_no: number
  sku_code: string
  sku_name: string
  unit: string
  effective_qty: string
  quoted_price: string
  remark: string
  external_qty: string
  factory_qty: string
  unassigned_qty: string
  factory_stock_qty: string
  factory_production_qty: string
}

export interface MesPlanInfo {
  id: number
  status: MesQueueStatus
  status_label: string
  receiving_factory: string
  promised_date: string | null
  submitted_by: number | null
  submitted_by_name: string
  submitted_at: string | null
  approved_by: number | null
  approved_by_name: string
  approved_at: string | null
  pushed_at: string | null
  decision_remark: string | null
  request_digest: string | null
  last_push: MesPushSummary | null
}

export interface MesPlanPermissions {
  can_edit: boolean
  can_submit: boolean
  can_approve: boolean
  can_reject: boolean
  can_push: boolean
  approver_denied_reason: string
}

export interface MesPlanEvent {
  id: number
  action: string
  operator_name: string
  created_at: string | null
  status_label: string
  decision_remark: string
}

export interface MesPlanDetail {
  order: {
    jst_order_id: number
    order_no: string
    jst_status: string
    ordered_at: string | null
    quote_id: number | null
    quote_no: string
    version_id: number | null
    version_no: number | null
    customer_id: number | null
    customer_name: string
    delivery_terms: string | null
    payment_terms: string | null
    price_includes_tax: boolean
    invoice_type: string | null
    invoice_tax_rate: string
  }
  eligible: boolean
  blocked_reason: string | null
  receiving_factory: string
  lines: MesPlanLine[]
  summary: MesShareSummary
  plan: MesPlanInfo | null
  permissions: MesPlanPermissions
  events: MesPlanEvent[]
}

export interface MesShareLineInput {
  quote_item_id: number
  external_qty: string
  factory_qty: string
  unassigned_qty: string
  factory_stock_qty: string
  factory_production_qty: string
}

export interface MesPlanSaveInput {
  promised_date: string | null
  lines: MesShareLineInput[]
}

export interface MesApproveResult {
  detail: MesPlanDetail
  push: {
    pushed: boolean
    already_pushed: boolean
    recovered?: boolean
    order_no: string
    mes_order_id?: string
    document_no?: string
    state?: string
    replayed?: boolean
    message: string
  } | null
  push_error: string | null
}

export function getMesReadiness() {
  return api.get<MesReadiness>('/integrations/mes/readiness')
}

export function listMesQueue(params: {
  status?: MesQueueStatus | 'all'
  keyword?: string
  page: number
  page_size: number
}) {
  return api.get<MesQueueResult>('/integrations/mes/queue', {
    status: params.status && params.status !== 'all' ? params.status : undefined,
    keyword: params.keyword || undefined,
    page: params.page,
    page_size: params.page_size,
  })
}

export function getMesPlanDetail(jstOrderId: number) {
  return api.get<MesPlanDetail>(`/integrations/mes/queue/${jstOrderId}`)
}

export function saveMesPlan(jstOrderId: number, payload: MesPlanSaveInput) {
  return api.put<MesPlanDetail>(`/integrations/mes/queue/${jstOrderId}`, payload)
}

export function submitMesPlan(jstOrderId: number) {
  return api.post<MesPlanDetail>(`/integrations/mes/queue/${jstOrderId}/submit`)
}

export function approveMesPlan(jstOrderId: number) {
  return api.post<MesApproveResult>(`/integrations/mes/queue/${jstOrderId}/approve`)
}

export function rejectMesPlan(jstOrderId: number, remark: string) {
  return api.post<MesPlanDetail>(`/integrations/mes/queue/${jstOrderId}/reject`, { remark })
}

export function pushMesOrder(jstOrderId: number) {
  return api.post<{
    pushed: boolean
    already_pushed: boolean
    recovered?: boolean
    order_no: string
    mes_order_id?: string
    document_no?: string
    state?: string
    replayed?: boolean
    message: string
  }>(`/integrations/mes/orders/${jstOrderId}/push`, {})
}