/** 我方签约主体档案（2026-12-06）：合同抬头从这儿取，不用每次手打。 */

import { api } from './client'

export interface CompanySubject {
  id: number
  name: string
  short_name: string | null
  credit_code: string | null
  address: string | null
  phone: string | null
  legal_person: string | null
  bank_name: string | null
  bank_account: string | null
  is_default: boolean
  status: 'active' | 'disabled' | string
  status_label?: string | null
  remark: string | null
  created_at?: string | null
  updated_at?: string | null
}

/** 下拉用的精简对象：选主体只需要"认得出是哪一家"。 */
export interface CompanySubjectBrief {
  id: number
  name: string
  short_name: string | null
  credit_code: string | null
  is_default: boolean
}

export interface CompanySubjectInput {
  name: string
  short_name?: string | null
  credit_code?: string | null
  address?: string | null
  phone?: string | null
  legal_person?: string | null
  bank_name?: string | null
  bank_account?: string | null
  is_default?: boolean
  status?: string
  remark?: string | null
}

export function listCompanySubjects(includeDisabled = false) {
  return api.get<CompanySubject[]>('/company-subjects', { include_disabled: includeDisabled })
}

export function listCompanySubjectBrief() {
  return api.get<CompanySubjectBrief[]>('/company-subjects/brief')
}

export function getDefaultCompanySubject() {
  return api.get<CompanySubject | null>('/company-subjects/default')
}

export function createCompanySubject(payload: CompanySubjectInput) {
  return api.post<CompanySubject>('/company-subjects', payload)
}

export function updateCompanySubject(id: number, payload: Partial<CompanySubjectInput>) {
  return api.put<CompanySubject>(`/company-subjects/${id}`, payload)
}

export function setDefaultCompanySubject(id: number) {
  return api.post<CompanySubject>(`/company-subjects/${id}/default`, {})
}
