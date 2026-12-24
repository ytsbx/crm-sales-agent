/**
 * 天初 OA 询价审批（文档 §11.3 :152 / 场景11）。
 *
 * 口径：**发起审批会通知到审批人**（真人），所以这不是"随便试试"的功能。
 * 后端有推送总闸（默认关）：关着时发起只会记一条"未发起"，
 * 不会向天初 OA 发任何请求，也不会打扰任何人。
 */

import { api } from './client'

/**
 * 服务端给的「状态 → 允许动作」清单（第七批 7.7）。
 *
 * **按钮必须按它渲染，不要在前端再写一套 if 判断状态**：后端和前端各写一套
 * 必然分叉，分叉出去的那一侧就是"待审批/已通过还能再点一次重提"，
 * 而那会在天初 OA 里另建一张审批单（重复外部实例）。
 */
export type OaAction =
  | 'sync'
  | 'retry'
  | 'resubmit'
  | 'resolve_adopt'
  | 'resolve_resend'
  | 'resolve_abandon'

export interface OaApprovalInstance {
  contact_save_status?: 'saved' | 'failed' | 'skipped'
  contacts_added?: number
  id: number
  inquiry_id: number
  inquiry_version: number
  oa_type: string
  /** dingtalk = 历史天初 OA 单；self_oa = 自研 OA 单 */
  provider?: 'dingtalk' | 'self_oa' | 'crm'
  instance_id?: string | null
  status: string
  status_label: string
  /** 请求号（幂等键）：出问题时拿它和天初 OA 那一次请求对账 */
  request_no?: string | null
  submit_round?: number
  /** 这一轮向天初 OA 发起过几次（重试会累加；轮次看 submit_round） */
  attempt_count?: number
  result?: Record<string, unknown> | null
  error?: string | null
  /** 核定占用：processing 表示有人正在对这条记录做外部动作 */
  resolve_state?: string | null
  resolve_state_label?: string | null
  resolved_at?: string | null
  resolved_action?: string | null
  /** 当前允许的动作（服务端口径） */
  allowed_actions?: OaAction[]
  synced_at?: string | null
  sync_notice?: string | null
  created_at?: string | null
  last_attempt_at?: string | null
}

export interface OaResolvePayload {
  action: 'adopt' | 'resend' | 'abandon'
  instance_id?: string
  note?: string
  /**
   * 同一次核定的请求键：服务端用它保证"这次核定重发只生效一次，并回放同一份结果"。
   * **每次打开核定对话框生成一个**，同一个对话框里的重试复用同一个键——
   * 重试时换新键等于把"重试"变成"又一次核定"。
   */
  request_key?: string
}

/** 该需求历次提交的审批（被驳回的旧轮次也留着，重提不改写历史）。 */
export function listInquiryApprovals(inquiryId: number) {
  return api.get<OaApprovalInstance[]>(`/inquiries/${inquiryId}/oa-approvals`)
}

/**
 * 发起天初 OA 询价审批。
 *
 * `resubmit=true` 用于**驳回后重提**（新建一轮）；默认同一轮重复点只会复用原记录，
 * 而 `failed` / `not_sent` / `skipped` 会**同轮重新发起**（外部确定没建单，重试安全）。
 * 待审批、已通过、结果未知时后端会拒绝重提（`allowed_actions` 里没有 `resubmit`）。
 */
export function startInquiryApproval(inquiryId: number, resubmit = false, quoteOwnerUserId?: string, extraFields?: Record<string, string>, attachmentFileIds?: number[], expectedTemplateVersion?: number, addContacts?: {name:string; mobile:string}[]) {
  return api.post<OaApprovalInstance>(`/inquiries/${inquiryId}/oa-approval`, {
    resubmit,
    ...(addContacts?.length ? { add_contacts: addContacts } : {}),
    expected_template_version: expectedTemplateVersion,
    ...(quoteOwnerUserId ? { quote_owner_user_id: quoteOwnerUserId } : {}),
    ...(extraFields ? { extra_fields: extraFields } : {}),
    ...(attachmentFileIds ? { attachment_file_ids: attachmentFileIds } : {}),
  })
}

/**
 * 人工处理"结果不明"的发起（口径 2026-10-04：不自动重发，转人工）。
 *
 * - adopt：天初 OA 已建单 → 填实例号接过来（服务端会先核实模板/发起人/来源需求）；
 * - resend：确认没建 → 复用同一轮重新发起；
 * - abandon：确认不发了 → 作废本轮。
 */
export function resolveOaInstance(oaId: number, payload: OaResolvePayload) {
  return api.post<OaApprovalInstance>(`/oa-instances/${oaId}/resolve`, payload)
}

/** 撤回仍在天初 OA 流转中的询价或独立打样审批。 */
export function withdrawOaInstance(oaId: number) {
  return api.post<OaApprovalInstance>(`/oa-instances/${oaId}/withdraw`, {})
}

export function syncOaInstance(oaId: number) {
  return api.post<OaApprovalInstance>(`/oa-instances/${oaId}/sync`, {})
}

/** 将钉钉通讯录成员与 CRM 现有账号匹配，用于钉钉扫码登录。 */
export function syncDingTalkUsers() {
  return api.post<DingTalkSyncResult>('/dingtalk/sync-users')
}

/** 对不上的一条。`reason` 是机器判据，`reason_label` 是直接能显示的说明。 */
export interface DingTalkUnmatched {
  name: string
  mobile: string
  /** 天初身份；管理员可以直接用它建 CRM 账号 */
  dingtalk_userid?: string
  /** 天初里的部门名称 */
  department?: string
  reason: 'no_account' | 'ambiguous_mobile' | 'ambiguous_name'
  reason_label: string
}

/** 通讯录里还没绑定 CRM 的天初人员，给「新建用户」选身份用。 */
export interface DingTalkMember {
  userid: string
  name: string
  department: string
}

export function listDingTalkMembers() {
  return api.get<DingTalkMember[]>('/dingtalk/members')
}

export interface OaMember {
  id: string
  name: string
  department: string
  employee_number: string
  crm_user_id: number | null
}

export function listOaMembers() {
  return api.get<OaMember[]>('/oa/members')
}

export function setOaBinding(userId: number, oaUserId: string | null) {
  return api.patch<{ id: number; oa_user_id: string | null; department_synced: boolean }>(`/users/${userId}/oa-binding`, {
    oa_user_id: oaUserId,
  })
}

export function provisionOaUser(payload: {
  oa_user_id: string
  username: string
  password: string
  role_ids: number[]
}) {
  return api.post<{ id: number; oa_user_id: string }>('/oa/users', payload)
}

export interface DepartmentAlignResult {
  source: 'oa' | 'dingtalk'
  matched: number
  changes: {
    id: number
    name: string
    username: string
    current_department: string
    dingtalk_department: string
  }[]
}

/** 按天初（OA 不可用时回退钉钉）目录覆盖已有账号的部门。 */
export function alignDingTalkDepartments() {
  return api.post<DepartmentAlignResult>('/dingtalk/align-departments')
}

/** 用天初身份建 CRM 账号：姓名/部门取通讯录，登录名/密码/角色由管理员定。 */
export function provisionDingTalkUser(payload: {
  dingtalk_userid: string
  username: string
  password: string
  role_ids: number[]
}) {
  return api.post<{
    id: number
    name: string
    username: string
    department_id: number
    department: string
  }>('/dingtalk/provision-user', payload)
}

export interface DingTalkSyncResult {
  /**
   * 当前环境关闭了钉钉同步，未读取通讯录或写入绑定。
   */
  disabled: boolean
  message?: string
  /** 钉钉通讯录里一共多少人 */
  total: number
  /** 本次新绑上的 */
  bound: number
  /** 本次开始前就已经绑好的 */
  already_bound: number
  /** 对不上的（要管理员去处理，不是错误） */
  unmatched: DingTalkUnmatched[]
  /** CRM 中尚未绑定钉钉的在用账号 */
  unbound_crm: { id: number; name: string; username: string }[]
  /** 本次按天初部门补建的 CRM 部门数（只建真实用到的，不导入整棵树） */
  /** 本次给空白部门补上天初部门的账号数 */
  /** 已有部门与天初不一致、但没有自动改的账号 */
}


export interface InquirySubmissionOptions {
  template_version?: number
  expected_template_version?: number
  /**
   * 后端按**当前登录账号**算好的预填值（申请人姓名、部门）。
   *
   * 它只是表单的初始值，真正写进审批的是后端读取的当前人员与部门，
   * 前端改不动身份（见 AGENTS.md：不得伪造提报人）。字段可选：
   * 未配置天初/没有天初 OA 账号时后端整个字段不返回，界面就留空让人手填；
   * 返回时两个键一定都在（部门可能为空串）。
   */
  prefill?: { applicant_name: string; department: string }
  /** CRM 库里已有、可直接带入 OA 表单的值（键是下面 fields 的 id）。 */
  prefill_fields?: Record<string, string>
  configured: boolean
  enabled: boolean
  quote_owner_required: boolean
  quote_owners: Array<{ user_id: string; name: string }>
  selected_quote_owner?: string | null
  image_required: boolean
  message?: string
  file_business_type: string
  fields: Array<{ id: string; label: string; type: string; required: boolean; options: string[]; multiline?: boolean; hint?: string; help_text?: string }>
  template_fields?: Array<{ id: string; label: string; type: string; required?: boolean; hint?: string; help_text?: string; max_files?: number }>
}
export function getInquirySubmissionOptions(inquiryId?: number) {
  return api.get<InquirySubmissionOptions>(inquiryId ? `/inquiries/${inquiryId}/oa-submission` : '/inquiries/oa-submission-options')
}

/**
 * 查 OA 审批结果失败时要给**业务话术**，不是后端原话。
 *
 * 后端约定：查询失败（超时、配置异常等 OaError）统一 HTTP 502 + code=50201，
 * 它的 message 本身能用，但直接 toast 容易把 502 读成"审批被拒"。
 * 这里统一成一句短提示，并明确"没确认 ≠ 被拒绝"。
 */
export const OA_SYNC_UNCERTAIN_MESSAGE =
  '暂时无法确认最新审批结果，请稍后重试；审批确认前暂不能执行需要审批通过的操作'

export function oaSyncErrorMessage(error: unknown): string {
  const code = (error as { code?: number } | null)?.code
  if (code === 50201 || code === 502) return OA_SYNC_UNCERTAIN_MESSAGE
  const message = (error as { message?: string } | null)?.message
  return message && message.trim() ? message : OA_SYNC_UNCERTAIN_MESSAGE
}
