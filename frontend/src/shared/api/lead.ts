import { api } from './client'
import type { PageResult } from '../types'

export interface Lead {
  id: number
  name: string
  company_name?: string | null
  contact_name?: string | null
  mobile?: string | null
  email?: string | null
  source?: string | null
  source_detail?: string | null
  country?: string | null
  region?: string | null
  status: string
  status_label: string
  owner_id?: number | null
  owner_name?: string | null
  converted_customer_id?: number | null
  converted_contact_id?: number | null
  converted_opportunity_id?: number | null
  invalid_reason?: string | null
  remark?: string | null
  last_followup_at?: string | null
  created_at: string
  /** 企微好友来源：外部联系人的 userid，用来判断"这条线索是从企微来的"。 */
  external_userid?: string | null
  /** 企微资料里带的公司名（草稿），转客户时作为建议名。 */
  suggested_company?: string | null
  /** 共同跟进人（企微里加过这个好友的同事）；负责人也在其中。 */
  followers?: { user_id: number; name: string; source?: string | null }[]
}

export interface DuplicateCandidate {
  distribution?: boolean
  id: number
  name: string
  level?: string | null
  region?: string | null
  owner_id?: number | null
  pool_status: string
}

export function listLeads(query: {
  keyword?: string
  status?: string
  source?: string
  owner_id?: number
  mine?: boolean
  unassigned?: boolean
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<Lead>>('/leads', query)
}

export function createLead(payload: Record<string, unknown>) {
  return api.post<Lead>('/leads', payload)
}

export function getLead(id: number) {
  return api.get<Lead>(`/leads/${id}`)
}

export function updateLead(id: number, payload: Record<string, unknown>) {
  return api.patch<Lead>(`/leads/${id}`, payload)
}

export function assignLead(id: number, ownerId: number | null, reason?: string) {
  return api.post<Lead>(`/leads/${id}/assign`, { owner_id: ownerId, reason })
}

export function claimLead(id: number) {
  return api.post<Lead>(`/leads/${id}/claim`)
}

export function releaseLead(id: number) {
  return api.post<Lead>(`/leads/${id}/release`)
}

export function discardLead(id: number, reason: string) {
  return api.post<null>(`/leads/${id}/discard`, { reason })
}

export function deduplicateLead(id: number) {
  return api.post<{ candidates: DuplicateCandidate[] }>(`/leads/${id}/deduplicate`)
}

export function convertLead(id: number, payload: Record<string, unknown>) {
  return api.post<{
    customer_id: number
    contact_id: number | null
    opportunity_id: number | null
  }>(`/leads/${id}/convert`, payload)
}

// ---------------------------------------------------------------- 导入导出与回收站

/** 软删线索（进回收站）。已转化的线索会被后端拒绝。 */
export function deleteLead(id: number) {
  return api.delete<null>(`/leads/${id}`)
}

/** 从回收站恢复。 */
export function restoreLead(id: number) {
  return api.post<Lead>(`/leads/${id}/restore`)
}

/** 按筛选条件导出线索 CSV（API §6 POST /leads/export）。 */
export function exportLeadsFiltered(
  payload: {
    keyword?: string
    status?: string
    source?: string
    region?: string
    owner_id?: number
    include_deleted?: boolean
  },
  filename = '线索列表.csv',
) {
  return api.downloadPost('/leads/export', payload, filename)
}

export interface ContactPreview {
  action: 'personal' | 'skip' | 'create' | 'reuse'
  revision: string
  name: string
  mobile?: string | null
  email?: string | null
  contacts: Array<{
    id: number
    name: string
    title?: string | null
    mobile?: string | null
    email?: string | null
    reasons: string[]
  }>
}

export function previewLeadContacts(id: number, customerId: number) {
  return api.get<ContactPreview>(`/leads/${id}/contact-preview`, { customer_id: customerId })
}
