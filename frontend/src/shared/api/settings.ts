import { api } from './client'
import type { PageResult } from '../types'

export interface SystemSettingRow {
  /** 库里还没落行、用的是代码默认值时为 null */
  id: number | null
  key: string
  value?: Record<string, unknown> | null
  description?: string | null
  updated_at?: string | null
  customer_score_details?: {
    points: Record<string, number | string>
    name_similarity_min: number
    personal_name_max_points: number
    max_score: number
  }
  /**
   * true = 这一项还是**代码里的开发默认值**，系统里从没改过。
   * 回收预告期 / 暂缓等待期属于"口径未定、先用开发默认值跑"，
   * 界面上要照实标出来，不能让人以为已经是确认过的正式规则。
   */
  is_default?: boolean
}

export interface DictionaryItemRow {
  id: number
  type: string
  code: string
  label: string
  sort_no: number
  enabled: boolean
  remark?: string | null
}

export function listDictionaries(type?: string, enabledOnly = true) {
  return api.get<DictionaryItemRow[]>('/dictionaries', {
    ...(type ? { type } : {}),
    enabled_only: enabledOnly,
  })
}

export function createDictionary(payload: {
  type: string
  code: string
  label: string
  sort_no?: number
  enabled?: boolean
  remark?: string
}) {
  return api.post<DictionaryItemRow>('/dictionaries', payload)
}

export function updateDictionary(id: number, payload: Partial<Pick<DictionaryItemRow, 'label' | 'sort_no' | 'enabled' | 'remark'>>) {
  return api.patch<DictionaryItemRow>(`/dictionaries/${id}`, payload)
}

export function deleteDictionary(id: number) {
  return api.delete<null>(`/dictionaries/${id}`)
}

export interface PublicPoolRuleRow {
  id: number
  level: string
  days: number
  enabled: boolean
  remark?: string | null
}

export interface TaskRuleRow {
  id: number
  code: string
  name: string
  trigger_type: string
  trigger_config?: Record<string, unknown> | null
  action_config?: Record<string, unknown> | null
  status: string
}

export function listSettings() {
  return api.get<SystemSettingRow[]>('/settings')
}

export function saveSetting(key: string, value: Record<string, unknown>, description?: string) {
  return api.patch<SystemSettingRow>('/settings', { key, value, description })
}

export function listPublicPoolRules() {
  return api.get<PublicPoolRuleRow[]>('/public-pool/rules')
}

export function updatePublicPoolRule(id: number, payload: Record<string, unknown>) {
  return api.patch<PublicPoolRuleRow>(`/public-pool/rules/${id}`, payload)
}

/**
 * 触发一次**回收扫描**（返工单 6.3）。
 *
 * ⚠️ 语义与以前不同：现在只**提名**候选、不改归属 —— 老版本是一次调用就释放一批，
 * 不可逆。回收要等主管在候选列表里批。
 */
export function runPublicPoolRecycle() {
  return api.post<{
    nominated_count: number
    protected_count: number
    disputed_count: number
    already_open_count: number
    cooldown_count?: number
    enabled_rule_count?: number
    unknown_contact_count?: number
    /** 企业微信导入、尚未在 CRM 记录跟进：不是待补核，但暂不自动回收 */
    wecom_unfollowed_count?: number
    protection_overridden_count?: number
    /** 本轮实际发出的预告通知条数（原负责人与复核主管分别计） */
    notified_count: number
    notice_days: number
    released_count: number
    candidates: { candidate_id: number; customer_id: number; name: string; level: string }[]
  }>('/public-pool/run-recycle')
}

/** 回收候选（预告）：主管逐条或批量复核的对象。 */
export interface RecycleCandidateRow {
  id: number
  customer_id: number
  customer_name?: string | null
  owner_id?: number | null
  owner_name?: string | null
  level?: string | null
  rule_days?: number | null
  last_contact_at?: string | null
  last_progress_at?: string | null
  last_active_at?: string | null
  /** 提名那一刻的履约保护明细；批准执行前还会再算一次 */
  protection: string[]
  /**
   * **是不是「破例提名」**：有履约保护、但保护已过最长有效期（
   * `pool_recycle_max_protect_days` 天没活跃）仍被提名。
   * 复核名单上要单独点出来：「有履约事项仍被提名，请重点看」。
   * 判据由后端下发（`serialize_candidate`），前端只渲染。
   */
  protection_overridden?: boolean
  status: string
  status_label: string
  notice_at?: string | null
  due_at?: string | null
  /** 提名时用的预告天数快照（改配置不追溯旧候选） */
  notice_days?: number | null
  /**
   * **最早可回收时间**：待复核看预告到期、已暂缓看暂缓到期。
   * 到了这个点才能批准回收；没到只能走「提前回收」例外（要填原因）。
   */
  earliest_action_at?: string | null
  decided_at?: string | null
  reconsider_at?: string | null
  decision_note?: string | null
  deferred_until?: string | null
  defer_days?: number | null
  exception_approved?: boolean
  /** 是不是没等满等待期就收的（提前回收例外） */
  early_approved?: boolean
  executed_at?: string | null
  restored_at?: string | null
  restore_note?: string | null
  restore_conflict_owner_id?: number | null
}

/** 一次性把三条候选状态查出来（页面按状态分页签展示，不来回请求）。 */
export type RecycleStatus = 'pending' | 'deferred' | 'executed' | 'rejected'

export function listRecycleCandidates(query: {
  status?: string
  page?: number
  page_size?: number
} = {}) {
  return api.get<PageResult<RecycleCandidateRow>>('/public-pool/recycle-candidates', query)
}

/**
 * 复核一条候选：approve 执行回收 / reject 驳回 / defer 暂缓。
 *
 * `early` = **提前回收**（返修单第六批第 8 条）：等待期还没满就要求回收，
 * 必须填原因；不传它就在没到期时被后端挡下。
 */
export function decideRecycleCandidate(
  id: number,
  decision: 'approve' | 'reject' | 'defer',
  note?: string,
  early?: boolean,
) {
  return api.post<RecycleCandidateRow>(`/public-pool/recycle-candidates/${id}/decide`, {
    decision,
    note,
    early: early ?? false,
  })
}

/**
 * 批量复核。逐条处理、逐条报结果；被拦下的不会被执行。
 *
 * **id 与决定一起放请求体**（返修单第六批第 10 条）：此前 id 走地址栏、
 * 决定走请求体，而后端要求正好相反，两边从来没能调通。
 */
export function batchDecideRecycleCandidates(payload: {
  candidateIds: number[]
  decision: 'approve' | 'reject' | 'defer'
  note?: string
  early?: boolean
}) {
  return api.post<{
    done: { candidate_id: number; status: string }[]
    failed: { candidate_id: number; reason: string; code: number }[]
  }>('/public-pool/recycle-candidates/batch-decide', {
    candidate_ids: payload.candidateIds,
    decision: payload.decision,
    note: payload.note,
    early: payload.early ?? false,
  })
}

/** 恢复：把被回收的客户还给原负责人（客户已被别人领走时会报 409）。 */
export function restoreRecycleCandidate(id: number, note?: string) {
  return api.post<RecycleCandidateRow>(`/public-pool/recycle-candidates/${id}/restore`, { note })
}

export function listTaskRules() {
  return api.get<TaskRuleRow[]>('/task-rules')
}

export function updateTaskRule(id: number, payload: Record<string, unknown>) {
  return api.patch<TaskRuleRow>(`/task-rules/${id}`, payload)
}

export function runAutoTaskRules() {
  return api.post<{ created_count: number; failed_rule_count?: number; rule_errors?: { rule_id: number; code: string; error: string }[] }>('/tasks/run-auto-rules')
}

export function saveUnratedRules(payload: {
  reminder_days: number | null; reminder_enabled: boolean
  recycle_days: number | null; recycle_enabled: boolean
}) {
  return api.post('/customer-levels/unrated/rules', payload)
}
