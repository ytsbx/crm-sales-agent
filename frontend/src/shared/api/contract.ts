import { api } from './client'
import type { PageResult } from '../types'
import type { OaApprovalInstance } from './dingtalk'

export interface ContractTemplateFile {
  file_id: number
  file_name: string
  mime_type?: string | null
  size: number
  uploaded_at?: string | null
}

export interface ContractTemplate {
  id: number
  doc_type: string
  doc_type_label: string
  name: string
  version: number
  body: string
  enabled: boolean
  is_current: boolean
  created_at: string
  /** 上传人 id：资料文件只有上传本人或管理员能删除/恢复。 */
  created_by?: number | null
  /** 模板库的原文件；历史"文本模板"没有文件，为 null。 */
  file?: ContractTemplateFile | null
}

/** 生成时的抬头快照：下载出来的原件用的是这一组值，不随客户/公司资料变化。 */
export interface ContractHeaderSnapshot {
  company_name?: string | null
  customer_name?: string | null
  order_no?: string | null
  quote_no?: string | null
  quote_version_no?: number | null
}

/** 签署原件（上传回来的扫描件）。与「生成稿」是两个东西，别混。 */
export interface ContractSignedFile {
  file_id: number
  file_name: string
  size: number
  checksum: string | null
  attached_at: string
}

/** 衍生件（补充协议 / 续签）：挂在原文档下面的那一层。 */
export interface ContractAmendment {
  id: number
  doc_no: string
  doc_type: string
  doc_type_label: string
  effective_date: string | null
  status: string
  status_label: string
  created_at: string
}

/** 签署回传的外链：视频放 NAS，CRM 只存「哪个文件、在哪」。 */
export interface ContractMediaLink {
  id: number
  document_id: number
  /** 给业务员看的名字，如「签约现场」 */
  title: string
  /** http(s) 分享链接，或 \\server\share 共享路径 */
  url: string
  note: string | null
  /** 共享路径浏览器打不开，前端据此把「打开」换成「复制路径」 */
  is_share_path: boolean
  created_by: number | null
  created_at: string | null
}

export interface ContractDocument {
  ledger_number?: string | null
  preparation?: { draft_id: number | null; export_id: number | null; subject: string }
  id: number
  doc_no: string
  our_company?: string | null
  counterparty_name?: string | null
  doc_type: string
  doc_type_label: string
  title: string
  customer_id: number
  customer_name: string | null
  order_id: number | null
  quote_id: number | null
  /** 合同钉死的报价版本。报价后来出 V2/V3 都不影响这一份。 */
  quote_version_id: number | null
  quote_version_no: number | null
  original_file_id?: number | null
  contract_origin?: 'company' | 'customer' | null
  contract_origin_label?: string
  content_snapshot: string
  filled_data: Record<string, string> | null
  /** 生成时没填上的占位符：字段 -> 没填上的原因（后端已翻译成人话）。正文里保留着 {{...}} 原文。 */
  /** 生成时落盘的那份 PDF 的文件 id；为空说明是这一批之前的老数据，下载会实时渲染 */
  header_snapshot: ContractHeaderSnapshot | null
  /** 签署原件清单，只有详情接口返回 */
  signed_files?: ContractSignedFile[]
  /** 签署回传的外部文件（视频在 NAS/网盘，CRM 只存链接），只有详情接口返回 */
  media_links?: ContractMediaLink[]
  /** 已登记的签署视频链接条数（列表和详情都给），台账据此标"这单有视频" */
  media_link_count?: number
  status: string
  status_label: string
  expiry_date: string | null
  /** 协议生效日（续签时填） */
  effective_date: string | null
  parent_id: number | null
  /** 关系链往上一级：这份基于哪一份（补充协议 / 续签） */
  parent_doc_no?: string | null
  /** 关系链往下一级：这份被哪几份补充过，只有详情接口返回 */
  amendments?: ContractAmendment[]
  /**
   * 最新一轮 OA 行的**活数据**（只有详情接口返回）。
   *
   * 与 `dingtalk_oa` 的区别：那个是写进 `filled_data` 的快照，**没有行 id、
   * 也没有 `allowed_actions`** —— 而"结果待人工核对"时的认领/重发/作废按钮
   * 必须按服务端给的动作清单渲染，所以详情单独带出这一行。
   */
  dingtalk_oa_row?: OaApprovalInstance | null
  signed_at: string | null
  void_reason: string | null
  source_type?: 'crm_template' | 'customer_drafted'
  dingtalk_oa?: {
    provider?: 'dingtalk' | 'self_oa'
    oa_instance_id?: number
    instance_id?: string | null
    status?: string
    synced_at?: string | null
    result?: Record<string, unknown> | null
    /** 服务端给的"这个状态下还能做什么"，与询价侧同一份口径（类型见 dingtalk.ts 的 `OaAction`）。 */
    allowed_actions?: string[] | null
    /** 上一次发起失败/结果未知的原因；前端要显示它，不能只报成功。 */
    error?: string | null
  } | null
  created_at: string
}

export function listContractTemplates() {
  return api.get<ContractTemplate[]>('/contract-templates')
}

/**
 * 合同模板库：保存一版标准合同/月结协议原文件（只存档，不参与系统生成）。
 * 文件先走 `/files/upload`，这里只登记"类型 + 名称 + 文件"。
 */
export function createContractTemplate(payload: {
  doc_type: 'contract' | 'monthly'
  name: string
  file_id: number
}) {
  return api.post<ContractTemplate>('/contract-templates', payload)
}

/** 软删除合同模板/月结协议：移入回收站，原文件保留。 */
export function deleteContractTemplate(templateId: number) {
  return api.delete<null>(`/contract-templates/${templateId}`)
}

/** 从回收站恢复合同模板/月结协议。 */
export function restoreContractTemplate(templateId: number) {
  return api.post<ContractTemplate>(`/contract-templates/${templateId}/restore`, {})
}

export function listContractDocuments(
  query: {
    include_preparation?: boolean
    customer_id?: number
    /** 业务详情页用：只看挂在某一单下面的合同 */
    order_id?: number
    quote_id?: number
    status?: string
    page?: number
    page_size?: number
  } = {},
) {
  return api.get<PageResult<ContractDocument>>('/contract-documents', query)
}

/** 合同入口只接收用户上传的原文件，不提供系统模板生成。 */
export function uploadContractDocument(payload: {
  original_file_id: number
  ledger_export_id?: number
  contract_origin?: 'company' | 'customer'
  customer_id: number
  order_id?: number | null
  quote_id?: number | null
  quote_version_id?: number | null
  title?: string | null
  contract_number?: string | null
  our_company?: string | null
  counterparty_name?: string | null
  contract_number_rule_type?: 'manual' | 'rule' | null
  contract_number_rule_fix?: string | null
  expiry_date?: string | null
  effective_date?: string | null
  extra_fields?: Record<string, unknown>
  request_key?: string
}) {
  return api.post<ContractDocument>('/contract-documents', { ...payload, source_type: 'customer_drafted' })
}

/** 上传合同弹窗用：天初合同模板字段定义（不需要合同 id）。 */
export interface ContractOaField {
  id: string; label: string; type: string; required?: boolean; locked?: boolean; readonly?: boolean
  options?: string[]; multiline?: boolean; help_text?: string; presentation?: string
  visible_when?: { field: string; values: string[] }
  editable_contact?: boolean
  columns?: { id: string; label: string; required?: boolean }[]
}
export interface ContractOaDefinition { template_version?: number; expected_template_version?: number; fields: ContractOaField[]; defaults: Record<string, unknown>; people: { id: string; name: string }[] }

export function getContractOaFieldOptions() {
  return api.get<ContractOaDefinition & { message?: string }>(
    '/contract-documents/oa-field-options',
  )
}

/** 发起自研 OA 合同审批（2026-11-13 起新入口；审批在 OA 完成）。 */
export function startContractOaApproval(
  docId: number,
  payload: { our_company: string; counterparty_name: string; extra_fields?: Record<string, unknown>; expected_template_version?: number },
) {
  return api.post<OaApprovalInstance>(`/contract-documents/${docId}/oa-approval`, payload)
}

export function withdrawContractOaApproval(docId: number) {
  return api.post<Record<string, unknown>>(`/contract-documents/${docId}/oa-withdraw`, {})
}

/** 登记一条签署回传链接（视频在 NAS，CRM 只存位置）。 */
export function addContractMediaLink(
  docId: number,
  payload: { title: string; url: string; note?: string | null },
) {
  return api.post<ContractMediaLink>(`/contract-documents/${docId}/media-links`, payload)
}

/** 把一条链接从清单里去掉（软删，审计留痕）。 */
export function deleteContractMediaLink(linkId: number) {
  return api.delete<{ id: number }>(`/contract-media-links/${linkId}`)
}

export function getContractDocument(docId: number) {
  // 详情比列表多返回 `signed_files`（签署原件清单），已签状态下前端要据此给出
  // 「看签回来的那一份」的入口——只给生成稿会让人误以为下载的就是签署件。
  return api.get<ContractDocument>(`/contract-documents/${docId}`)
}

/** 下载**生成稿**（生成时落盘的那一份）。注意不是签署原件。 */
export function downloadContractDocument(doc: { id: number; doc_no: string }) {
  // **不传文件名**：让 `download` 从响应头 `Content-Disposition` 取服务端给的名字。
  // 服务端对正常存档发 `<单据编号>.pdf`，对**历史副本**发
  // `CT-LEGACY（依据历史数据生成的副本）.pdf`，并另给 `X-Contract-Source`。
  // 固定传 `${doc.doc_no}.pdf` 会把「这是副本」这个辨识**覆盖掉**
  // —— 用户下载完看不出差异，那 11.3 做的那套标识就白做了（复审 11.3）。
  return api.download(`/contract-documents/${doc.id}/download`)
}

export function signContractDocument(docId: number, payload: { file_id: number; note?: string | null; reuse_reason?: string }) {
  return api.post<ContractDocument>(`/contract-documents/${docId}/sign`, payload)
}

export function voidContractDocument(docId: number, reason: string) {
  return api.post<ContractDocument>(`/contract-documents/${docId}/void`, { reason })
}

export function deleteContractDocument(docId: number) {
  return api.delete(docId < 0 ? `/contracts/preparations/${docId}` : `/contract-documents/${docId}`)
}

// ===== 合同生成（草稿 → Word，2026-12-06） =====
//
// 口径：业务员先在系统里填完、保存草稿，再从草稿导出 Word。
// 草稿不占合同号、不进台账；导出走 POST 返回二进制，文件名由前端给。

/** 明细一行。字段名和后端/模板表头一致，中间不再翻一层英文名。 */
export interface ContractDocxItem {
  产品名称: string
  产品编码?: string | null
  规格型号?: string | null
  不含税单价: number | string
  数量: number | string
  产品备注?: string | null
}

/** 保存草稿 / 预览 / 导出共用的入参。 */
export interface ContractDocxDraftPayload {
  /** 打开已存草稿时带上：请求体没给的项沿用草稿值。 */
  draft_id?: number | null
  customer_id: number
  subject_id: number
  doc_no?: string | null
  /** YYYY-MM-DD */
  sign_date?: string | null
  quote_version_id?: number | null
  items?: ContractDocxItem[] | null
  fields: Record<string, string>
  /** 现填的乙方三项要不要存回主体档案（只补空、不覆盖） */
  save_subject_info?: boolean
  /** 客户开票三项要不要存回客户档案（只补空、不覆盖） */
  save_customer_info?: boolean
}

export interface ContractDraft {
  id: number
  customer_id: number
  customer_name?: string | null
  subject_id: number
  quote_version_id: number | null
  doc_no: string | null
  sign_date: string | null
  fields: Record<string, string>
  items: ContractDocxItem[]
  last_exported_at: string | null
  updated_at: string | null
}

/** 导出前核对：每个变量填了什么、是谁填的、还缺什么。 */
export interface ContractDocxPreview {
  values: Record<string, string>
  /** 客户档案 / 主体档案 / 手填 / 计算 / 待填 */
  sources: Record<string, string>
  items: Array<Record<string, string>>
  missing: string[]
}

export function listContractDrafts(query: { customer_id?: number; page?: number; page_size?: number }) {
  return api.get<PageResult<ContractDraft>>('/contracts/docx/drafts', query)
}

export function getContractDraft(id: number) {
  return api.get<ContractDraft>(`/contracts/docx/drafts/${id}`)
}

export function createContractDraft(payload: ContractDocxDraftPayload) {
  return api.post<ContractDraft>('/contracts/docx/drafts', payload)
}

export function updateContractDraft(id: number, payload: ContractDocxDraftPayload) {
  return api.put<ContractDraft>(`/contracts/docx/drafts/${id}`, payload)
}

export function deleteContractDraft(id: number) {
  return api.delete(`/contracts/docx/drafts/${id}`)
}

export function previewContractDocx(payload: ContractDocxDraftPayload) {
  return api.post<ContractDocxPreview>('/contracts/docx/preview', payload)
}

/**
 * 导出 Word。
 *
 * 缺必填时后端回 422 并列出中文名（在 `ApiError.message` 里），
 * 这里不再自己拼一份"缺什么"的判断——两处判断早晚会不一致。
 */
export async function exportContractDocx(payload: ContractDocxDraftPayload, filename: string) {
  return api.downloadPost('/contracts/docx', payload, filename)
}

/**
 * 导出留底的一条记录（2026-12-06 用户拍板"留底"）。
 *
 * 和草稿的区别：草稿是"正在填的工作台"，会被继续改；这里是**每一次真正导出**
 * 钉下来的那一份文件 + 当时的金额/抬头。只增不改，反复导出就有多条。
 * 不占合同号、不进台账——签没签看合同台账，这里只回答"系统出过哪几份 Word"。
 */
export interface ContractExport {
  id: number
  customer_id: number
  customer_name: string | null
  subject_id: number
  subject_name: string | null
  draft_id: number | null
  doc_no: string
  sign_date: string | null
  file_name: string
  /** 含税总金额，后端已转成两位小数字符串 */
  total_with_tax: string | null
  item_count: number
  /** 导出那一刻还剩几处红字要在 Word 里人工确认（0 = 全填满了） */
  pending_red_hints: number
  creator_name: string | null
  created_at: string | null
}

export function listContractExports(query: {
  customer_id?: number
  draft_id?: number
  page?: number
  page_size?: number
}) {
  return api.get<PageResult<ContractExport>>('/contracts/docx/exports', query)
}

/** 按留底记录下载当初那份字节（后端会核对 sha256，损坏件不下发）。 */
export function downloadContractExport(row: Pick<ContractExport, 'id' | 'file_name'>) {
  return api.download(`/contracts/docx/exports/${row.id}/download`, row.file_name)
}
