import { api } from './client'
import type { PageResult } from '../types'

/** 企微集成（03-API §10）。 */

export interface WeComReadiness {
  auto_leads: boolean
  configured: {
    corp_id: boolean
    agent_id: boolean
    contact_secret: boolean
    external_contact_secret: boolean
    callback: boolean
  }
  can_sync_contact: boolean
  can_sync_external: boolean
  transfer_enabled: boolean
  counts: {
    wecom_users: number
    external_contacts: number
    follow_relations: number
    /** 与预览导入同一口径：当前能自动导入的联系人数 */
    generated_leads: number
    hold_reasons: Record<string, number>
    importable_contacts: number
    unbound_contacts: number
    unmatched_users: number
  }
}

export interface WeComFollower {
  wecom_userid: string
  name?: string | null
  /** 对应上的 CRM 账号；未开通 CRM 的员工为空，导入时无法作为负责人 */
  crm_user_id?: number | null
  crm_user_name?: string | null
  add_time?: string | null
  add_way?: string | null
  remark?: string | null
  status: string
}

export interface WeComUnboundContact {
  id: number
  external_userid: string
  name?: string | null
  corp_name?: string | null
  corp_full_name?: string | null
  avatar?: string | null
  type?: string | null
  normalize_status: string
  normalize_status_label: string
  last_sync_at?: string | null
  followers: WeComFollower[]
  /** 当前查看人的企微备注（只有本人可见） */
  my_remark?: string | null
  /** 同事已共享给本客户的备注（未共享的不下发） */
  shared_remarks?: { owner_name?: string | null; remark: string }[]
  /** 与「预览导入」同一判定：非空表示这条不能自动导入，值为原因 */
  import_hold_reason?: string | null
  /** 同公司其它待确认联系人的名字（按公司分组判定归属时用） */
  import_hold_peers?: string[]
}

/** 按公司聚合的一组待确认企业联系人。 */
export interface WeComCompanyGroup {
  key: string
  label: string
  short_name?: string | null
  full_name?: string | null
  contact_count: number
  hold_reason: string
  hold_reasons: string[]
  follower_names: string[]
  contacts: WeComUnboundContact[]
}

export interface WeComCandidate {
  id: number
  name: string
  level?: string | null
  region?: string | null
  owner_id?: number | null
  pool_status?: string | null
  score: number
  reasons: string[]
}

export interface WeComCandidates {
  contact: {
    id: number
    external_userid: string
    name?: string | null
    corp_name?: string | null
    avatar?: string | null
    normalize_status: string
  }
  candidates: WeComCandidate[]
}

/** 未匹配账号对当前待确认客户的影响；只读，不触发账号或客户变更。 */
export interface WeComUnmatchedUserImpact {
  wecom_userid: string
  name?: string | null
  pending_contacts: number
  crm_status_label: string
}

export interface WeComUnmatchedUserImpacts {
  total_unmatched_users: number
  blocking_users: number
  blocked_contacts: number
  blocked_relations: number
  other_unmatched_users: number
  items: WeComUnmatchedUserImpact[]
}

export interface WeComSyncJob {
  id: number
  job_type: string
  job_type_label: string
  status: string
  status_label: string
  operator_id?: number | null
  started_at: string
  finished_at?: string | null
  success_count: number
  fail_count: number
  error_message?: string | null
  detail?: Record<string, unknown> | null
  /** 运行中的外部联系人同步进度；其他任务为 null。 */
  progress?: {
    members_total?: number
    members_done?: number
    members_started?: number
    contacts_fetched?: number
    contacts_total?: number
    batch_index?: number
    batch_total?: number
  } | null
}

export function listWeComTransferPeople() {
  return api.get<Array<{ id: number; name: string; username: string; status: string }>>('/integrations/wecom/transfer-people')
}

export function getWeComReadiness() {
  return api.get<WeComReadiness>('/integrations/wecom/readiness')
}

export function getWeComUnmatchedUserImpacts() {
  return api.get<WeComUnmatchedUserImpacts>('/integrations/wecom/unmatched-users')
}

export function syncWeComDepartments() {
  return api.post<WeComSyncJob>('/integrations/wecom/sync-departments')
}

export function syncWeComUsers() {
  return api.post<WeComSyncJob>('/integrations/wecom/sync-users')
}

export function syncWeComExternalContacts() {
  return api.post<WeComSyncJob>('/integrations/wecom/sync-external-contacts')
}

export function syncWeComFollowRelations() {
  return api.post<WeComSyncJob>('/integrations/wecom/sync-follow-relations')
}

export function listUnboundContacts(query: { keyword?: string; hold_reason?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<WeComUnboundContact>>('/integrations/wecom/unbound-contacts', query)
}

export function listUnboundCompanyGroups(query: { keyword?: string; hold_reason?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<WeComCompanyGroup>>('/integrations/wecom/unbound-company-groups', query)
}

export function bindUnboundCompanyGroup(payload: {
  contact_ids: number[]
  company_key: string
  customer_id: number
}) {
  return api.post<{ customer_id: number; customer_name: string; contact_count: number }>(
    '/integrations/wecom/unbound-company-groups/bind-customer',
    payload,
  )
}

export function createCustomerFromCompanyGroup(payload: {
  contact_ids: number[]
  company_key: string
  name: string
  region?: string | null
  level?: string | null
  remark?: string | null
  owner_id?: number | null
}) {
  return api.post<{ customer_id: number; customer_name: string; contact_count: number }>(
    '/integrations/wecom/unbound-company-groups/create-customer',
    payload,
  )
}

export type WeComLinkedContact = { id: number; name: string | null; crm_contact_id: number }

export function listWeComLinkedContacts(customerId: number) {
  return api.get<WeComLinkedContact[]>(`/integrations/wecom/customers/${customerId}/linked-contacts`)
}

export type WeComCompanyContact = {
  id: number
  name: string | null
  company: string | null
  customer_id: number
  customer_name: string
}

export function listWeComCompanyContacts(customerId: number) {
  return api.get<WeComCompanyContact[]>(`/integrations/wecom/customers/${customerId}/company-contacts`)
}

export function unlinkWeComCustomer(customerId: number, contact: WeComLinkedContact) {
  return api.delete<{ normalize_status: 'pending' }>(
    `/integrations/wecom/customers/${customerId}/linked-contacts/${contact.id}?crm_contact_id=${contact.crm_contact_id}`,
  )
}

export function getUnboundCandidates(contactId: number) {
  return api.get<WeComCandidates>(
    `/integrations/wecom/unbound-contacts/${contactId}/candidates`,
  )
}

export function bindUnboundContact(
  contactId: number,
  payload: { customer_id: number; is_primary?: boolean | null },
) {
  return api.post<{
    contact_id: number
    customer_id: number
    customer_name: string
    /**
     * 改挂（本来挂在别的客户上）时会带上这两项 —— 见 `Contact` 的说明与
     * `customer/router.py` 的 bind-customer：**跟进记录挂的是客户，不是联系人**，
     * 所以改挂之后过去的跟进仍留在原客户那里。界面必须把这件事说出来，
     * 否则改挂的人会以为历史一起搬走了、回头找不到就怀疑丢数据。
     */
    rebound_from_customer_id?: number
    stayed_followup_count?: number
  }>(
    `/integrations/wecom/unbound-contacts/${contactId}/bind-customer`,
    payload,
  )
}

export function createCustomerFromContact(
  contactId: number,
  payload: { name: string; region?: string | null; level?: string | null; remark?: string | null; owner_id?: number | null },
) {
  return api.post<{ customer_id: number; customer_name: string; contact_id: number }>(
    `/integrations/wecom/unbound-contacts/${contactId}/create-customer`,
    payload,
  )
}

export function ignoreUnboundContact(contactId: number, reason?: string) {
  return api.post<{ id: number; normalize_status: string }>(
    `/integrations/wecom/unbound-contacts/${contactId}/ignore`,
    { reason },
  )
}

export interface WeComTransferPeopleSelection {
  handover_user_id: number
  takeover_user_id: number
}

export function transferWeComRelations(payload: WeComTransferPeopleSelection & {
  transfer_wecom: boolean
  /** 逐项接手人：键 `"{kind}:{business_id}"`，不指定的项跟 takeover_user_id */
  item_assignees?: Record<string, number>
}) {
  return api.post<WeComSyncJob>('/integrations/wecom/transfer', payload)
}

/** 交接清单里的一项（预览与执行读的是同一份数据）。 */
export interface WeComTransferScopeItem {
  kind: string
  business_id: number
  label: string
  status: string
  /** 不能交接时的原因（撞单争议冻结）；能交接则为空 */
  blocked_reason?: string | null
}

export interface WeComTransferPreview {
  handover: { id: number; name: string }
  takeover: { id: number; name: string }
  sections: {
    kind: string
    label: string
    items: WeComTransferScopeItem[]
  }[]
  totals: Record<string, number>
  total: number
  /** 这次交接动不了的项（撞单争议冻结） */
  blocked: WeComTransferScopeItem[]
    /**
     * 清单**可能不完整**的提示（与 `blocked` 不同：那些是确定不交接，这些是"先处理某事"）。
     * 目前只有一条：离职人没绑企业微信 → 企微侧的客户关系列不出来、也不会随本次交接转移。
     */
    warnings?: string[]
  sample_count: number
  note: string
}

export function getWeComTransferPreview(handoverUserId: number, takeoverUserId: number) {
  return api.get<WeComTransferPreview>('/integrations/wecom/transfer-preview', {
    handover_user_id: handoverUserId,
    takeover_user_id: takeoverUserId,
  })
}

/** 交接的逐项结果：CRM 侧与企微侧分别记状态。 */
export interface WeComTransferItem {
  id: number
  job_id: number
  kind: string
  kind_label: string
  business_id?: number | null
  label?: string | null
  from_owner_name?: string | null
  to_owner_name?: string | null
  crm_status: string
  crm_status_label: string
  crm_error?: string | null
  /**
   * 这一项属于"对象已被别人先动过、交接主动让开"（客户被同事接手、
   * 各类负责人已改），不是"本来就不用管"。界面上要与真·无需处理分开显示。
   */
  crm_taken?: boolean
  wecom_status: string
  wecom_status_label: string
  wecom_error?: string | null
  attempts: number
  updated_at?: string | null
}

export function listWeComTransferItems(
  jobId: number,
  query: {
    kind?: string
    pending_only?: boolean
    /** 按 CRM 侧状态过滤：`skipped` 单独拉出"已跳过"的项 */
    crm_status?: string
    page?: number
    page_size?: number
  },
) {
  return api.get<PageResult<WeComTransferItem>>(
    `/integrations/wecom/transfer/${jobId}/items`,
    query,
  )
}

/** 按逐项状态重试没办完的项（已完成的外部转接不会重发）。 */
/**
 * 按逐项状态重试没办完的项。
 *
 * 返回里带上重算后的**任务汇总**（返修单第六批第 11 条）：重试会改动
 * 成功数/失败数/剩余数，页面要跟着更新，否则会一边显示"还剩 0 项"、
 * 一边挂着旧的失败数，两边对不上。
 */
export function retryWeComTransfer(jobId: number) {
  return api.post<{
    job_id: number
    retried: number
    remaining: number
    succeeded: number
    failed: number
  }>(`/integrations/wecom/transfer/${jobId}/retry`)
}

export function listWeComSyncJobs(query: {
  job_type?: string
  status?: string
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<WeComSyncJob>>('/integrations/wecom/sync-jobs', query)
}


export interface WeComCustomerImportPreview {
  digest: string
  pending_contacts: number
  import_contacts: number
  new_company_customers: number
  new_personal_customers: number
  existing_customer_contacts: number
  new_unassigned_customers: number
  held_contacts: number
  held_reasons: Record<string, number>
}
export function previewWeComCustomerImport() {
  return api.get<WeComCustomerImportPreview>('/integrations/wecom/customer-import/preview')
}
export function importWeComCustomers(digest: string) {
  return api.post<WeComCustomerImportPreview & { job_id: number }>('/integrations/wecom/customer-import', { digest })
}

/** 企微好友 → 线索（2026-12-05 新口径）：人不建客户，先落线索中心，由添加人补公司信息。 */
export interface WeComLeadImportPreview {
  digest: string
  /** 本次扫描到的待处理外部联系人 */
  pending_contacts: number
  /** 可生成线索的人数 */
  import_leads: number
  /** 已有线索、本次跳过的人数 */
  existing_leads: number
  /** 其中企微资料里带公司线索的人数 */
  with_company_hint: number
  /** 被扣下、需人工处理的人数 */
  held_contacts: number
  held_reasons: Record<string, number>
}
export function previewWeComLeadImport() {
  return api.get<WeComLeadImportPreview>('/integrations/wecom/lead-import/preview')
}
export function importWeComLeads(digest: string) {
  return api.post<WeComLeadImportPreview & { job_id: number }>('/integrations/wecom/lead-import', { digest })
}
