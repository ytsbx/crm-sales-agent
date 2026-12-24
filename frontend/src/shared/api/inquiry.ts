import { api } from './client'
import { createWithRetry } from './create-with-retry'
import type { PageResult } from '../types'

export type FactoryPrice = { spec: string; price: string; note: string }

export function factoryPrices(row?: CustomInquiryRow | null): FactoryPrice[] {
  const extra = row?.extra
  if (extra?.factory_prices?.length) return extra.factory_prices.filter(p => Number(p.price) > 0)
  return extra?.factory_price != null && Number(extra.factory_price) > 0 ? [{ spec: '', price: String(extra.factory_price), note: '' }] : []
}

export interface InquiryOaDraft {
  fields: Record<string, string>
  quote_owner_user_id?: string | null
  attachment_file_ids: number[]
}
export interface CustomInquiryRow {
  progress?: string
  can_recycle?: boolean
  sample_progress?: string[]
  oa_price_approved?: boolean
  oa_review_status?: string | null
  crm_review?: {status:string;result:{reviewer?:string;comment?:string}} | null
  has_inquiry_approval?: boolean | null
  source_insight_id?: number | null
  id: number
  extra?: { factory_prices?: FactoryPrice[]; factory_price?: string | null; oa_draft?: InquiryOaDraft | null; [key: string]: unknown } | null
  /** 需求编号（场景09）：报价/打样明细引用它溯源，同一条需求的各版本共用一个号 */
  inquiry_no?: string | null
  title: string
  description?: string | null
  requested_delivery_date?: string | null
  customer_id?: number | null
  customer_name?: string | null
  contact_id?: number | null
  opportunity_id?: number | null
  quantity?: number | null
  quantity_exact?: string | null
  target_price?: number | null
  target_price_exact?: string | null
  status: string
  status_label: string
  remark?: string | null
  // 修订链（§3.3）：第几版、链条首版、本版改了什么、投产后关联 SKU
  version?: number
  root_id?: number | null
  revision_note?: string | null
  /**
   * 这条需求已经转出来的报价（后端 `linked_quotes_for` 按需求 id 聚合）。
   *
   * 为什么要有：同一条需求转成的报价是「原报价」，再点一次不该再生成一张新的，
   * 而要能把人带回原报价上去改价或加版本。字段是后端已经在返回的，
   * 前端类型这里补齐，页面才有判据（缺了它就只剩「生成报价」一个按钮）。
   * 目前只返回 id 和报价号：够做入口，不需要金额口径。
   */
  linked_quotes?: Array<{ id: number; quote_no: string }>
  /** 已被新版取代（取代是版本属性，不覆盖业务 status） */
  superseded_at?: string | null
  is_superseded?: boolean
  is_deleted?: boolean
  version_state_label?: string
  converted_sku_id?: number | null
  created_by?: number | null
  creator_name?: string | null
  created_at: string
  updated_at?: string | null
}

export interface CustomInquiryPayload {
  oa_draft?: InquiryOaDraft
  title: string
  description?: string | null
  requested_delivery_date?: string | null
  customer_id?: number | null
  opportunity_id?: number | null
  quantity?: number | string | null
  target_price?: number | string | null
  remark?: string | null
  status?: string
}

export interface InquiryStatusCount {
  status: string
  label: string
  count: number
}

export function listCustomInquiries(query: {
  archived?: boolean
  stage?: string
  inquiry_id?: number
  status?: string
  keyword?: string
  opportunity_id?: number
  customer_id?: number
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<CustomInquiryRow>>('/custom-inquiries', query)
}

export function customInquiryStatusSummary() {
  return api.get<InquiryStatusCount[]>('/custom-inquiries/status-summary')
}

export function createCustomInquiry(payload: CustomInquiryPayload) {
  return createWithRetry<CustomInquiryRow>('/custom-inquiries', payload)
}

export function updateCustomInquiry(id: number, payload: Partial<CustomInquiryPayload> & { expected_updated_at?: string; factory_price?: string; factory_prices?: FactoryPrice[] }) {
  return api.patch<CustomInquiryRow>(`/custom-inquiries/${id}`, payload)
}

export function deleteCustomInquiry(id: number) {
  return api.delete<null>(`/custom-inquiries/${id}`)
}

export function reviseCustomInquiry(
  id: number,
  payload: {
    revision_note?: string | null
    expected_updated_at?: string
    retained_image_ids?: number[]
    oa_draft?: InquiryOaDraft
    title?: string
    description?: string | null
    quantity?: number | string | null
    target_price?: number | string | null
    remark?: string | null
  },
) {
  return api.post<CustomInquiryRow>(`/custom-inquiries/${id}/revise`, payload)
}

export function customInquiryHistory(id: number) {
  return api.get<CustomInquiryRow[]>(`/custom-inquiries/${id}/history`)
}

/**
 * 从定制需求直接发起报价（§3.1/场景09）。
 *
 * 定制件投产前没有 SKU，报价中心按 SKU 选品选不到它，所以这里给一个
 * "填两个数就成单"的出口：核价成本 + 报价，其余（客户/商机/明细快照）系统接。
 */
export function createQuoteFromInquiry(
  id: number,
  payload: {
    spec_snapshot?: string
    unit_cost: number | string
    quoted_price: number | string
    quantity?: number | string | null
    item_name?: string | null
    valid_until?: string | null
  },
) {
  return api.post<{
    quote_id: number
    quote_no: string
    version_id: number
    opportunity_id: number
    inquiry_no: string | null
    quoted_price: number
    minimum_price: number | null
    approval_required: boolean
  }>(`/custom-inquiries/${id}/create-quote`, payload)
}
