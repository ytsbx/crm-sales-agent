import { showDownloadResult } from '../../shared/download-feedback'
import { formatBeijingDate, formatBeijingTime } from '../../shared/beijing-time'
import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { ApprovalHistory, ContractBasis } from './CustomerApproval'
import ContractOaForm, { RequiredMark, ContractOaFields, missingContractOaField } from './ContractOaForm'
import { approvalProgress, formatApprovalEventTime } from '../knowledge/approval-progress'
import { ApiError } from '../../shared/api/client'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Banner,
  Button,
  DatePicker,
  Dropdown,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Toast,
  TextArea,
} from '@douyinfe/semi-ui'
import { IconAlertCircle, IconEdit, IconFile, IconLink, IconPlay, IconSend, IconUpload, IconVideo } from '@douyinfe/semi-icons'
import './contract-media.css'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import PageHeader from '../../shared/components/PageHeader'
import HelpTip from '../../shared/components/HelpTip'
import SectionCard from '../../shared/components/SectionCard'
import StatusChip from '../../shared/components/StatusChip'
import type { ChipTone } from '../../shared/components/StatusChip'
import { useBlockedNotify } from '../../shared/components/BlockedHint'
import GuardedButton from '../../shared/components/GuardedButton'
import { blockedReasons } from '../../shared/components/blocked-hint-reasons'
import { listCustomers } from '../../shared/api/customer'
import { listQuoteVersions, listQuotes } from '../../shared/api/quote'
import { downloadFile, listBusinessFiles, uploadFile } from '../../shared/api/file'
import { downloadContractDoc } from '../../shared/download-contract'
import {
  uploadContractDocument, downloadContractExport,
  getContractDocument,
  getContractOaFieldOptions,
  listContractDocuments,
  listContractTemplates,
  createContractTemplate,
  deleteContractTemplate,
  addContractMediaLink,
  deleteContractMediaLink,
  signContractDocument,
  startContractOaApproval,
  withdrawContractOaApproval,
  voidContractDocument,
  deleteContractDocument,
  type ContractDocument,
  type ContractMediaLink,
  type ContractSignedFile,
  type ContractTemplate,
} from '../../shared/api/contract'
import { optionMatcher, optionsWithCodeOnDuplicate } from '../../shared/components/optionMatch'
import { newRequestKey } from '../../shared/api/requestKey'
import AutoOaSync from '../../shared/components/AutoOaSync'
import SyncOaButton from '../../shared/components/SyncOaButton'

/* 台账状态用「浅底 + 深字」胶囊：草稿给蓝、已签给绿、作废给红。
   琥珀试过一版，主人说"不喜欢这种颜色"——待签是常态，用中性色；
   真正需要跳出来的只有已签署和作废。 */
const STATUS_TONE: Record<string, ChipTone> = {
  signed: 'green',
  draft: 'amber',
  void: 'red',
}

/** 天初的「文件分类」是级联选择：「合同 / 销售合同」拆成二级。 */
function contractStage(doc: ContractDocument) {
  const oaStatus = doc.dingtalk_oa_row?.status ?? doc.dingtalk_oa?.status
  const needsApproval = Boolean(doc.original_file_id || doc.dingtalk_oa || doc.dingtalk_oa_row)
  const provider = doc.dingtalk_oa_row?.provider ?? doc.dingtalk_oa?.provider
  const historical = Boolean(doc.dingtalk_oa_row || doc.dingtalk_oa) && provider !== 'self_oa'
  if (doc.status === 'signed') return { action: 'read', hint: '回签已归档，可在「签署原件」查看双方签好的合同' }
  if (doc.status !== 'draft') return { action: 'read', hint: '可在详情核对合同和已归档的文件' }
  if (historical && oaStatus !== 'approved') {
    return { action: 'review', hint: '这份合同的历史审批仅供查看' }
  }
  if (oaStatus === 'pending' || oaStatus === 'submitting') {
    return { action: 'review', hint: '等待天初 OA 审批。通过后，再把双方签好的合同登记回签' }
  }
  if (oaStatus === 'needs_review') {
    return { action: 'review', hint: '请按合同编号到天初 OA 核对上次是否发起成功，确认结果后再处理' }
  }
  if (oaStatus === 'rejected') {
    return { action: 'start', hint: '先查看天初 OA 的驳回意见，按意见处理合同后再发起审批' }
  }
  if (needsApproval && oaStatus !== 'approved') {
    return { action: 'start', hint: '核对合同原件和双方主体后，发起天初 OA 审批' }
  }
  if (doc.original_file_id && doc.doc_type !== 'monthly' && !doc.order_id && !doc.quote_id) {
    return { action: 'basis', hint: '先补上正式订单或已发出的报价，再登记回签' }
  }
  return { action: 'sign', hint: '收到双方签好的合同后，点「登记回签」上传并归档签署件' }
}

const DETAIL_VALUE = { fontSize: 14, lineHeight: '22px', color: 'var(--crm-text-1)' }
/* 详情弹窗排版（2026-12-08）。
   第一版做成了"每块一张边框卡片 + 12px 小字"，主人否掉："不要偷懒什么都做成卡片，
   要有好的布局设计，这种字体大小也不好看"。也对——六张卡叠在一起像控制台面板，
   信息被框切碎，字号反而更小。

   这一版按"资料页"来排：不套边框，用 `1px 分割线 + 大留白` 分区；
   分区标题 15/600，字段 96px 标签列 + 14px 正文，行高 22，行间 4px。
   卡片只留给真正需要强调的那块（下一步的蓝色提示条）。 */
const DETAIL_SECTION = {
  display: 'grid' as const,
  gap: 0,
  paddingTop: 18,
  borderTop: '1px solid #e9ecf2',
  minWidth: 0,
}
const DETAIL_SECTION_TITLE = {
  display: 'flex' as const,
  alignItems: 'center' as const,
  gap: 9,
  margin: '0 0 10px',
  fontSize: 15,
  fontWeight: 700,
  color: 'var(--crm-text)',
  letterSpacing: 0.1,
}
const DETAIL_ROW = {
  display: 'grid' as const,
  gridTemplateColumns: '96px minmax(0, 1fr)',
  gap: 16,
  alignItems: 'baseline' as const,
  padding: '6px 0',
}

/* 分区标题统一用「彩色小图标 + 加粗标题」，全站详情/弹窗同一套组件语言 */
function DetailHeading({ tone, icon, children }: { tone: string; icon: ReactNode; children: ReactNode }) {
  return (
    <h4 style={DETAIL_SECTION_TITLE}>
      <span className={`ds-icon tone-${tone}`}>{icon}</span>
      <span className="ds-head-title">{children}</span>
    </h4>
  )
}
const DETAIL_ROW_LABEL = { fontSize: 13, color: 'var(--crm-text-3)', lineHeight: '22px' }
const DETAIL_ROW_VALUE = { fontSize: 14, color: 'var(--crm-text-1)', lineHeight: '22px', overflowWrap: 'anywhere' as const, minWidth: 0 }

export default function DocumentsPage() {
  // 生成合同是"从零填一份"，和台账的"上传已签原件"是两件事，单独一页。
  const navigate = useNavigate()
  /* 1024 宽内容区约 700px，合同台账九列合计 1123px，整张表被裁在卡片外、
     底部常驻横向滚动条。窄屏切紧凑档：类型并进合同编号第二行，
     客户并进标题第二行，到期日 / 签署时间不在列表里占位，操作列收 3 个链接。 */
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const queryClient = useQueryClient()
  const { can, isReviewer, isAdmin } = usePermissions()
  const currentUserId = useAuthStore((state) => state.user?.id)
  const canManage = can('order:manage')
  // 资料库上传要两道权限：文件中心（file:manage）+ 合同模块（order:manage）
  const canUploadTemplateFile = canManage && can('file:manage')

  // 台账真分页：后端原来写死 limit 500，第 501 份合同在页面上永远不出现、也没有提示
  const [docPage, setDocPage] = useState(1)
  const [docPageSize, setDocPageSize] = useState(20)
  const documentsQuery = useQuery({
    queryKey: ['contract-documents', docPage, docPageSize, canManage, currentUserId],
    queryFn: () => listContractDocuments({ include_preparation: canManage, page: docPage, page_size: docPageSize }),
  })
  // 客户下拉改成服务端搜索：原来只拉前 200 个客户，第 201 个以后根本选不到
  const [customerKeyword, setCustomerKeyword] = useState('')
  const customersQuery = useQuery({
    queryKey: ['contract-customers', customerKeyword],
    queryFn: () => listCustomers({ keyword: customerKeyword, page: 1, page_size: 50 }),
  })

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['contract-documents'] })
  }

  // 合同资料库（2026-11-25）：存公司标准合同/月结协议的原文件，不挂客户。
  // 业务员从这里下载、按客户填写后，再新建合同并发起审批。
  const [templatesVisible, setTemplatesVisible] = useState(false)
  const [templateName, setTemplateName] = useState('')
  // 名称被人工改过就不再被文件名覆盖；没改过时选文件自动带出文件名（去扩展名）
  const [templateNameTouched, setTemplateNameTouched] = useState(false)
  const [templateType, setTemplateType] = useState<'contract' | 'monthly'>('monthly')
  const [templateFile, setTemplateFile] = useState<File | null>(null)
  const [templateFileId, setTemplateFileId] = useState<number | null>(null)
  const templateFileInput = useRef<HTMLInputElement>(null)
  const templatesQuery = useQuery({
    queryKey: ['contract-templates'],
    queryFn: listContractTemplates,
    enabled: templatesVisible,
  })
  const saveTemplateMutation = useMutation({
    mutationFn: async () => {
      if (!templateName.trim()) throw new Error('请填写资料名称')
      if (!templateFile) throw new Error('请选择资料文件（PDF / Word）')
      // 文件先传，再登记资料：创建失败时文件 id 留着，重试不用再传一遍
      let fileId = templateFileId
      if (!fileId) {
        const row = await uploadFile(templateFile)
        fileId = row.id
        setTemplateFileId(row.id)
      }
      return createContractTemplate({
        doc_type: templateType,
        name: templateName.trim(),
        file_id: fileId,
      })
    },
    onSuccess: (row) => {
      Toast.success(`资料「${row.name}」已存入合同资料库（v${row.version}）`)
      setTemplateName('')
      setTemplateNameTouched(false)
      setTemplateFile(null)
      setTemplateFileId(null)
      if (templateFileInput.current) templateFileInput.current.value = ''
      void queryClient.invalidateQueries({ queryKey: ['contract-templates'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const deleteTemplateMutation = useMutation({
    mutationFn: deleteContractTemplate,
    onSuccess: () => {
      Toast.success('已移入回收站，可在回收站恢复')
      void queryClient.invalidateQueries({ queryKey: ['contract-templates'] })
      void queryClient.invalidateQueries({ queryKey: ['recycle', 'templates'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 上传合同原文件，并明确条款版本的提供方
  const [uploadVisible, setUploadVisible] = useState(false)
  // 幂等键：打开弹窗时生成一个，同一张弹窗里的重复提交带的是同一个值。
  // 后端据此把第二次请求认成"刚才那份"，不再多建一份带独立编号的草稿。
  const [uploadRequestKey, setUploadRequestKey] = useState('')
  const [originRow, setOriginRow] = useState<ContractDocument | null>(null)
  const [originalFile, setOriginalFile] = useState<File | null>(null)
  const [originalFileId, setOriginalFileId] = useState<number | null>(null)
  const [contractTitle, setContractTitle] = useState('')
  const [contractNumber, setContractNumber] = useState('')
  const [numberRuleType, setNumberRuleType] = useState<'manual' | 'rule'>('manual')
  const [ourCompany, setOurCompany] = useState('')
  const [counterparty, setCounterparty] = useState('')
  const [contractOrigin, setContractOrigin] = useState<'company' | 'customer' | undefined>()
  // 天初合同模板的「文件分类」：上传时就填，发起审批时原样带回天初。
  const [newOaFields, setNewOaFields] = useState<Record<string, unknown>>({})
  const [newOaUploading, setNewOaUploading] = useState(false)
  const [newContractError, setNewContractError] = useState('')
  const [savedNewContract, setSavedNewContract] = useState<ContractDocument | null>(null)
  const newContractBusy = useRef(false)
  const pendingContractCreate = useRef<Parameters<typeof uploadContractDocument>[0] | null>(null)
  const [contractCreateUnconfirmed, setContractCreateUnconfirmed] = useState(false)
  const [uploadForm, setUploadForm] = useState({
    customer_id: undefined as number | undefined,
    // 正式依据（业务口径：条款可以先备，但登记签署前必须挂上订单或已发出的报价）
    quote_id: undefined as number | undefined,
    // 合同钉死的报价版本。报价能出 V2/V3，不指定就没法证明金额依据的是哪一版。
    quote_version_id: undefined as number | undefined,
    expiry_date: '',
    effective_date: '',
  })
  // 远程搜索清空后，当前客户可能不在默认的前 50 条中。
  const [selectedCustomer, setSelectedCustomer] = useState<{ value: number; label: string }>()
  const customerOptions = optionsWithCodeOnDuplicate<{ id: number; name: string }>(
    originRow ? [{ id: originRow.customer_id, name: originRow.customer_name ?? '' }] : customersQuery.data?.items ?? [],
    c => c.name,
    c => c.id,
  )
  // 订单 / 报价 / 报价版本三级联动，全部跟着所选客户走——
  // 不这么做的话，跨客户把别家的单子挂上来，只能等提交时被后端拒掉。
  // 同一客户下单据可能超过一页：循环取全，不能只取前 50 条。
  const genQuotesQuery = useQuery({
    queryKey: ['contract-gen-quotes', uploadForm.customer_id],
    queryFn: async () => {
      const filter = { customer_id: uploadForm.customer_id, page_size: 100 }
      const first = await listQuotes({ ...filter, page: 1 })
      const all = [...first.items]
      for (let page = 2; all.length < first.total; page += 1) {
        const next = await listQuotes({ ...filter, page })
        if (!next.items.length) break
        all.push(...next.items)
      }
      return { ...first, items: all }
    },
    enabled: Boolean(uploadForm.customer_id) && uploadVisible,
  })
  const genVersionsQuery = useQuery({
    queryKey: ['contract-gen-quote-versions', uploadForm.quote_id],
    queryFn: () => listQuoteVersions(uploadForm.quote_id!),
    enabled: Boolean(uploadForm.quote_id) && uploadVisible,
  })
  const contractOaFieldsQuery = useQuery({
    queryKey: ['contract-oa-field-options'],
    queryFn: getContractOaFieldOptions,
    enabled: uploadVisible,
    staleTime: 60_000,
  })
  const genQuotes = genQuotesQuery.data?.items ?? []
  const genVersions = genVersionsQuery.data ?? []
  const basisVersion = genVersions.find(version => version.id === uploadForm.quote_version_id)
  const quoteBasisAmount = basisVersion?.total_amount_exact ?? basisVersion?.total_amount
  const basisAmount = quoteBasisAmount
  const newTemplate = contractOaFieldsQuery.data
  const oaFieldId = (current: string, previous: string) =>
    newTemplate?.fields.some(field => field.id === current) ? current : previous
  const amountTypeId = oaFieldId('amount_type', 'contract_amount_type')
  const startDateId = oaFieldId('start_date', 'contract_period_start_date')
  const endDateId = oaFieldId('end_date', 'contract_period_end_date')
  const nativeContract = Boolean(newTemplate?.fields.some(field => field.id === 'our_parties'))
  const newOaDefinitions = (newTemplate?.fields ?? []).map(field =>
    basisAmount != null && [amountTypeId, 'contract_amount'].includes(field.id) ? { ...field, locked: true } : field)
  const newOaDefaults = {
    ...newTemplate?.defaults,
    [amountTypeId]: basisAmount == null ? '' : '收入',
    contract_amount: basisAmount == null ? '' : String(basisAmount),
    [oaFieldId('number_method', 'contract_number_rule_type')]:
      numberRuleType === 'manual' ? '手动填写' : '选择已有合同编号规则',
    [oaFieldId('number_rule', 'contract_number_rule_fix')]: numberRuleType === 'rule' ? '系统默认规则' : '',
    [oaFieldId('our_parties', 'contract_mine_info')]: [{ name: ourCompany, mine_company_name: ourCompany, contact: '' }],
    [oaFieldId('other_parties', 'contract_opposite_info')]: [{ name: counterparty, opposite_company_name: counterparty, contact: '' }],
  }
  const uploadMutation = useMutation({
    mutationFn: async (submit: boolean) => {
      if (submit && !newTemplate?.fields.length) throw new Error('请先读取天初 OA 合同模板')
      const extras = Object.fromEntries(newOaDefinitions
        .filter(field => (!field.locked || field.editable_contact) && !field.readonly)
        .map(field => [field.id, newOaFields[field.id] ?? (newOaDefaults as Record<string, unknown>)[field.id]])
        .filter(([, value]) => value !== undefined && value !== ''))
      const amountType = extras[amountTypeId]
      if (amountType === '无金额') extras.contract_amount = ''
      if (submit) {
        const required = missingContractOaField(newOaDefinitions, { ...newOaDefaults, ...newOaFields })
        if (required) throw new Error(`请填写${required.label}`)
        if (basisAmount == null && ['收入', '支出'].includes(String(amountType)) &&
            !/^[0-9]{1,12}(?:\.[0-9]{1,2})?$/.test(String(extras.contract_amount ?? '').trim())) {
          throw new Error('请输入有效的人民币合同总额，最多两位小数')
        }
      }

      if (!uploadForm.customer_id) throw new Error('请选择合同所属客户')
      if (!contractTitle.trim()) throw new Error('请填写合同名称')
      if (!ourCompany.trim()) throw new Error('请填写我方主体')
      if (!counterparty.trim()) throw new Error('请填写对方主体名称')
      let sourceId = originalFileId
      if (!originalFile) throw new Error('请上传合同 Word 或 PDF 原文件')
      if (!sourceId) {
        const row = await uploadFile(originalFile)
        sourceId = row.id
        setOriginalFileId(row.id)
      }
      const createPayload: Parameters<typeof uploadContractDocument>[0] = {
        original_file_id: sourceId,
        ledger_export_id: originRow?.preparation?.export_id ?? undefined,
        contract_origin: contractOrigin,
        title: contractTitle.trim(),
        our_company: ourCompany.trim(),
        counterparty_name: counterparty.trim(),
        contract_number: numberRuleType === 'manual' ? (contractNumber.trim() || undefined) : undefined,
        contract_number_rule_type: numberRuleType,
        contract_number_rule_fix: numberRuleType === 'rule' ? '系统默认规则' : undefined,
        customer_id: uploadForm.customer_id!,
        quote_id: uploadForm.quote_id ?? null,
        quote_version_id: uploadForm.quote_version_id ?? null,
        expiry_date: String(extras[endDateId] ?? uploadForm.expiry_date ?? '') || null,
        effective_date: String(extras[startDateId] ?? uploadForm.effective_date ?? '') || null,
        extra_fields: extras,
        request_key: uploadRequestKey || undefined,
      }
      let doc = savedNewContract
      if (!doc) {
        pendingContractCreate.current ??= createPayload
        try {
          doc = await uploadContractDocument(pendingContractCreate.current)
          pendingContractCreate.current = null
          setContractCreateUnconfirmed(false)
        } catch (error) {
          if (error instanceof ApiError && error.status && error.status < 500 && error.status !== 408) {
            pendingContractCreate.current = null
            setContractCreateUnconfirmed(false)
            throw error
          }
          setContractCreateUnconfirmed(true)
          throw new Error('合同保存结果尚未确认。请在当前窗口重试，系统会用原来的提交编号核对结果')
        }
      }
      setSavedNewContract(doc)
      refresh()
      if (!submit) return { doc }
      const approval = await startContractOaApproval(doc.id, {
        our_company: ourCompany.trim(),
        counterparty_name: counterparty.trim(),
        extra_fields: extras,
        expected_template_version: newTemplate?.expected_template_version,
      })
      return { doc, approval }
    },
    onSuccess: ({ doc, approval }) => {
      if (!approval) Toast.success(`合同 ${doc.doc_no} 已保存为草稿`)
      else if (approval.status === 'approved') Toast.success('天初 OA 审批已通过')
      else if (approval.status === 'pending' && approval.instance_id) Toast.success('已提交天初 OA 审批')
      else Toast.warning('请在合同详情核对审批进度，确认结果前请勿重复提交')
      setUploadVisible(false)
      setDetailTarget(doc)
      refresh()
    },
    onError: (error: Error) => {
      setNewContractError(error.message)
      refresh()
    },
    onSettled: () => { newContractBusy.current = false },
  })

  const saveNewContract = (submit: boolean) => {
    if (newContractBusy.current) return
    newContractBusy.current = true
    setNewContractError('')
    uploadMutation.mutate(submit)
  }

  const withdrawOaMutation = useMutation({
    mutationFn: (docId: number) => withdrawContractOaApproval(docId),
    onSuccess: () => {
      Toast.success('已撤回 OA 合同审批')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const [oaStartTarget, setOaStartTarget] = useState<ContractDocument | null>(null)
  // 天初 OA 模板字段的当前值（打开弹窗时由 ContractOaForm 按后端默认值初始化）。
  const [oaFields, setOaFields] = useState<Record<string, unknown>>({})
  const [oaFormBusy, setOaFormBusy] = useState(true)
  const [oaFormVersion, setOaFormVersion] = useState<number>()
  const [missingOaField, setMissingOaField] = useState('')
  const startOaMutation = useMutation({
    mutationFn: (vars: { id: number; our_company: string; counterparty_name: string; extra_fields: Record<string, unknown>; expected_template_version?: number }) =>
      startContractOaApproval(vars.id, {
        our_company: vars.our_company,
        counterparty_name: vars.counterparty_name,
        extra_fields: vars.extra_fields,
        expected_template_version: vars.expected_template_version,
      }),
    onSuccess: (row, { id }) => {
      if (row.status === 'approved') Toast.success('审批已通过，收到双方签署件后可登记回签')
      else if (row.status === 'pending' && row.instance_id) Toast.success('已进入天初 OA 审批，可在合同详情查看进度')
      else Toast.warning('请在合同详情核对审批进度，确认结果前请勿重复提交')
      if (oaStartTarget?.id === id) setDetailTarget(oaStartTarget)
      setOaStartTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['contract-detail', id] })
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const openOaStart = (record: ContractDocument) => {
    setOaFormVersion(undefined)
    setOaFields({})
    setOaFormBusy(true)
    setOaStartTarget(record)
  }

  const closeOaStart = () => {
    if (startOaMutation.isPending) return
    setOaStartTarget(null)
    setOaFields({})
    setOaFormBusy(true)
  }

  const submitOaStart = () => {
    if (!oaStartTarget) return
    if (missingOaField) { Toast.warning(`请填写${missingOaField}`); return }
    // 主体在上传合同时已填并落库，这里不再让用户确认/修改
    const our = (oaStartTarget.our_company ?? '').trim()
    const other = (oaStartTarget.counterparty_name ?? '').trim()
    if (!our || !other) {
      Toast.warning('这份合同上传时没有填写主体，请重新上传或联系管理员补齐')
      return
    }
    startOaMutation.mutate({
      id: oaStartTarget.id,
      our_company: our,
      counterparty_name: other,
      expected_template_version: oaFormVersion,
      extra_fields: (oaFields.amount_type ?? oaFields.contract_amount_type) === '无金额'
        ? { ...oaFields, contract_amount: '' }
        : oaFields,
    })
  }

  const openUploadModal = (source: ContractDocument | null = null) => {
    setOriginRow(source)
    setOriginalFile(null)
    setOriginalFileId(null)
    setContractTitle('')
    setContractNumber('')
    setNumberRuleType('manual')
    setOurCompany('')
    setCounterparty('')
    setContractOrigin(undefined)
    setNewOaFields({})
    setNewContractError('')
    setSavedNewContract(null)
    pendingContractCreate.current = null
    setContractCreateUnconfirmed(false)
    setSelectedCustomer(undefined)
    setCustomerKeyword('')
    setUploadForm({ customer_id: undefined, quote_id: undefined,
      quote_version_id: undefined, expiry_date: '', effective_date: '' })
    setUploadRequestKey(newRequestKey())
    if (source?.preparation) {
      setContractTitle(source.title.replace(/\.docx$/i, ''))
      setOurCompany(source.preparation.subject)
      setCounterparty(source.customer_name ?? '')
      setContractOrigin('company')
      setContractNumber(source.doc_no === '待编号' ? '' : source.doc_no)
      setUploadForm({ customer_id: source.customer_id, quote_id: source.quote_id ?? undefined,
        quote_version_id: source.quote_version_id ?? undefined, expiry_date: '', effective_date: '' })
    }
    setUploadVisible(true)
  }

  // 登记签署：直接在本弹窗里上传签署扫描件（或从已上传的文件里挑一份），
  // 不再要求用户手填文件 ID——那是给排障用的内部编号，业务看不懂也填不对。
  const [signTarget, setSignTarget] = useState<ContractDocument | null>(null)
  const [signFileId, setSignFileId] = useState<number | null>(null)
  const [signUploading, setSignUploading] = useState(false)
  const [signVideoUploading, setSignVideoUploading] = useState(false)
  const [signVideoCount, setSignVideoCount] = useState(0)
  const signVideoInput = useRef<HTMLInputElement>(null)
  const [signReuseWarning, setSignReuseWarning] = useState('')
  const [signReuseReason, setSignReuseReason] = useState('')
  const selectSignFile = (id: number | null) => {
    setSignFileId(id)
    setSignReuseWarning('')
    setSignReuseReason('')
  }
  const signFileInput = useRef<HTMLInputElement>(null)
  /** 合同原文件的隐藏输入框：可见触发器是按钮，不再露出浏览器原生控件 */
  const originalFileInput = useRef<HTMLInputElement>(null)
  // 弹窗里当前是哪份合同。上传是异步的，回来时得靠它判断"还是不是同一份合同"——
  // 直接读 state 只会拿到发起上传那一刻的旧值，中途切了合同也照样回填。
  const signTargetIdRef = useRef<number | null>(null)

  const openSignModal = (doc: ContractDocument) => {
    // 换合同必须把上一份选的文件清掉，否则可能把 A 的扫描件登记到 B 上
    signTargetIdRef.current = doc.id
    selectSignFile(null)
    setSignVideoCount(doc.media_link_count ?? 0)
    setSignTarget(doc)
  }

  const closeSignModal = () => {
    signTargetIdRef.current = null
    selectSignFile(null)
    setSignUploading(false)
    setSignVideoUploading(false)
    setSignTarget(null)
    if (signFileInput.current) signFileInput.current.value = ''
    if (signVideoInput.current) signVideoInput.current.value = ''
  }

  const signFilesQuery = useQuery({
    queryKey: ['contract-doc-files', signTarget?.id],
    // 类型必须写 `contract`：后端挂签署件用的就是它（contract/service.sign_document）。
    // 这里原来写的是 `contract_document`，而后端对没登记的类型**默认拒绝**，
    // 于是这个下拉永远 403、一个已上传的签署件都列不出来。
    queryFn: () => listBusinessFiles('contract', signTarget!.id),
    enabled: Boolean(signTarget),
  })

  const uploadSignFile = async (file: File) => {
    if (!signTarget) return
    const startedFor = signTarget.id
    setSignUploading(true)
    try {
      const row = await uploadFile(file, {
        businessType: 'contract',
        businessId: startedFor,
        category: 'pending_signature',
      })
      // 上传期间用户可能已经关了弹窗、或切到别的合同：那份文件不能算在当前这份头上
      if (signTargetIdRef.current !== startedFor) {
        Toast.info('文件已上传，但你已切换到别的合同，这次没有替你选中它')
        return
      }
      selectSignFile(row.id)
      Toast.success('签署件已上传，可直接确认签署')
      void queryClient.invalidateQueries({ queryKey: ['contract-doc-files', startedFor] })
    } catch (error) {
      Toast.error(error instanceof Error ? error.message : '上传失败')
    } finally {
      setSignUploading(false)
    }
  }

  const signMutation = useMutation({
    mutationFn: () => signContractDocument(signTarget!.id, {
      file_id: signFileId!,
      reuse_reason: signReuseWarning ? signReuseReason.trim() : undefined,
    }),
    onSuccess: () => {
      Toast.success('回签已归档，可在合同详情的「签署原件」查看')
      closeSignModal()
      refresh()
    },
    onError: (error: Error) => {
      if (error instanceof ApiError && error.code === 42206) {
        setSignReuseWarning(error.message)
        return
      }
      Toast.error(error.message)
    },
  })

  // 详情弹窗：抬头快照 + 依据（订单 / 报价版本）+ 关系链（基于谁、被哪几份补充）+
  // 签署原件。这几样散在一张列表上看不出来，得有个地方集中交代（审查阶段 C 第 5 点）。
  // 单独拿它当"看签署原件"的入口也是这个道理：只给一个「下载」，
  // 用户会以为拿到的是签回来的那一份，实际是我们自己生成的稿子，事后对账就会扯皮。
  const [detailTarget, setDetailTarget] = useState<ContractDocument | null>(null)
  const basisRef = useRef<HTMLDivElement>(null)
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedContract = searchParams.get('contract')
  useEffect(() => {
    if (!requestedContract || !/^\d+$/.test(requestedContract)) return
    let active = true
    getContractDocument(Number(requestedContract)).then((doc) => {
      if (active) setDetailTarget(doc)
    }).catch((error: Error) => { if (active) Toast.error(error.message) })
    return () => { active = false }
  }, [requestedContract])
  const detailQuery = useQuery({
    queryKey: ['contract-detail', detailTarget?.id],
    queryFn: () => getContractDocument(detailTarget!.id),
    enabled: Boolean(detailTarget),
    refetchInterval: 5000,
    refetchOnWindowFocus: true,
  })
  const detail = detailQuery.data
  const detailStage = detail ? contractStage(detail) : null
  /* 详情标题里的状态胶囊。判据与台账状态列完全一致：
     OA 在跑时显示「审批中」，否则用合同自己的状态和色调。 */
  const detailOa = detail?.dingtalk_oa_row?.status ?? detail?.dingtalk_oa?.status
  const detailInApproval = detailOa === 'pending' || detailOa === 'submitting'
  const approvalSnapshot = detail?.dingtalk_oa
  const approvalProvider = detail?.dingtalk_oa_row?.provider ?? approvalSnapshot?.provider
  const oaHistory = approvalProvider === 'self_oa'
    ? approvalProgress(detail?.dingtalk_oa_row?.result ?? approvalSnapshot?.result)
    : []
  const oaLabel = approvalProvider === 'self_oa' ? '天初 OA' : '历史'
  const signedFiles: ContractSignedFile[] = detail?.signed_files ?? []
  const mediaLinks: ContractMediaLink[] = detail?.media_links ?? []

  // 签署视频：文件在 NAS，CRM 记「哪个文件、在哪」。
  // 2026-12-08 主人去掉「粘贴已有链接」入口后，只剩直传 + 列表展示：
  // 共享路径（历史数据）浏览器打不开，给的是「复制路径」。
  const refreshDetail = () => queryClient.invalidateQueries({ queryKey: ['contract-detail', detail?.id] })
  /* 直接在 CRM 里传视频（2026-12-07 主人：「我直接在 crm 上传视频」）。
     文件落 data/files，登记进 media_link 的 url 是内部预览地址
     `/api/v1/files/{id}/preview` —— 点「播放」时浏览器直接拉流，能拖进度条。
     上限跟后端 MAX_UPLOAD_MB 对齐；前端先挡一道，省得用户等半分钟才收到 422。 */
  const [videoUploading, setVideoUploading] = useState(false)
  const videoInput = useRef<HTMLInputElement>(null)
  /* docId 参数化（2026-12-08）：详情页和「登记回签」弹窗都要能传签约视频，
     一套上传+登记逻辑给两处用，免得两边各写一份、以后改一处漏一处。 */
  const uploadVideoFor = async (docId: number, file: File): Promise<boolean> => {
    if (file.size > 500 * 1024 * 1024) {
      Toast.warning('视频不能超过 500 MB，请压缩后再传')
      return false
    }
    try {
      const uploaded = await uploadFile(file, {
        // 业务类型必须是 `contract`：文件模块的可见性登记表里没有 `contract_document`，
        // 传后者会被"没登记的类型默认拒绝"直接挡成 403。
        businessType: 'contract',
        businessId: docId,
        category: '签署视频',
      })
      await addContractMediaLink(docId, {
        title: file.name.replace(/\.[^.]+$/, '').slice(0, 60),
        url: `/api/v1/files/${uploaded.id}/preview`,
        note: null,
      })
      Toast.success('视频已上传并登记')
      return true
    } catch (error) {
      Toast.error(error instanceof Error ? error.message : '上传失败')
      return false
    }
  }
  const uploadVideo = async (file: File) => {
    if (!detail) return
    setVideoUploading(true)
    try {
      await uploadVideoFor(detail.id, file)
      await refreshDetail()
    } finally {
      setVideoUploading(false)
      if (videoInput.current) videoInput.current.value = ''
    }
  }
  /* 打开视频：内部文件地址要带 token —— 浏览器直开的 `<a>`/`window.open` 塞不进
     Authorization 头，所以 preview/download 这两个接口额外认 `?token=`。 */
  const openMedia = (url: string) => {
    let target = url
    if (url.startsWith('/api/')) {
      const token = useAuthStore.getState().token ?? ''
      target = `${url}${url.includes('?') ? '&' : '?'}token=${encodeURIComponent(token)}`
    }
    window.open(target, '_blank', 'noopener,noreferrer')
  }

  const removeMediaLink = async (id: number) => {    try {
      await deleteContractMediaLink(id)
      Toast.success('已删除')
      await refreshDetail()
    } catch (error) {
      Toast.error(error instanceof Error ? error.message : '删除失败')
    }
  }
  const copyMediaPath = async (url: string) => {
    try {
      await navigator.clipboard.writeText(url)
      Toast.success('路径已复制，去资源管理器地址栏粘贴')
    } catch {
      Toast.error('复制失败，请手动选中复制')
    }
  }
  // 关系链（amendments）2026-12-08 起详情页不再展示，故不再从 detail 里取。

  // 作废要填真实原因：原来前端写死"页面作废"，台账和审计里全是这四个字，等于没写
  const [voidTarget, setVoidTarget] = useState<ContractDocument | null>(null)
  const [voidReason, setVoidReason] = useState('')
  const closeVoidModal = () => {
    setVoidTarget(null)
    setVoidReason('')
  }
  const voidMutation = useMutation({
    mutationFn: ({ id, reason }: { id: number; reason: string }) => voidContractDocument(id, reason),
    onSuccess: () => {
      Toast.success('文档已作废')
      closeVoidModal()
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const deleteMutation = useMutation({
    mutationFn: (id: number) => deleteContractDocument(id),
    onSuccess: () => { Toast.success('合同已移入回收站'); refresh(); void queryClient.invalidateQueries({ queryKey: ['recycle', 'contracts'] }) },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 已选签署件的文件名：确认前要让用户看清"签的是哪份文件"，光给内部编号看不懂
  const signFiles = (signFilesQuery.data ?? []).filter((file) =>
    file.id !== signTarget?.original_file_id)
  const selectedSignFile = signFiles.find((row) => row.id === signFileId)
  const documents = documentsQuery.data?.items ?? []
  /* 「到期日」这一列在真实数据里几乎是空的（草稿合同一律没有到期日）。
     空着的 80px 一直占着首屏，把「标题」挤到只剩 12 个字、整列省略号。
     有值才出这一列，没值就把宽度还给标题 —— 而不是固定留一列横杠。 */
  const hasExpiry = documents.some((row) => Boolean(row.expiry_date))

  const canUploadSignFile = can('file:manage')
  const noFileManageReason =
    '你没有「文件管理」权限，无法上传签署件；请让有该权限的同事上传，或请管理员为你开通后重试'
  /* 依据没绑时，后端在「确认归档」那一刻才抛 422（service._ensure_signable_source）。
     原先前端不判，用户填完扫描件、点确认、被一句后端报错弹回来，还得自己猜去哪补。
     判据与后端第一条完全对齐：非月结、既没挂订单也没挂报价 = 一定过不去。
     挂着单但报价版本不对（V1 已被 V2 取代）这种细判仍留给后端——前端拿不到当前版信息，
     在这里瞎判只会把能签的合同挡在门外。 */
  const signNeedsBasis = Boolean(signTarget) && signTarget!.doc_type !== 'monthly'
    && !signTarget!.order_id && !signTarget!.quote_id
  const signBlocked = [
    { ok: !signNeedsBasis, reason: '归档前请在合同详情的「业务依据」中关联订单或报价' },
    // 已经选到签署件时不再说权限：这时确认键是**能点**的（从已上传的文件里选一份照样能登记），
    // 说了就变成「明明能签却告诉我还不能」的假话。只有选不出文件时这条才是真原因。
    { ok: canUploadSignFile || Boolean(signFileId), reason: noFileManageReason },
    // 上传中确认键也是灰的：这时说「请先选择或上传签署件」是句假话（文件正在传），要分开说
    { ok: !signUploading, reason: '签署件正在上传，等上传完成后再确认签署' },
    { ok: Boolean(signFileId) || signUploading, reason: '请先选择或上传要登记的签署件' },
    { ok: !signReuseWarning || Boolean(signReuseReason.trim()), reason: '请先填写复用这份文件的说明' },
  ]
  const signBlockedReasons = blockedReasons(signBlocked)
  const voidNeedsReviewerReason =
    '已签合同的作废需要复核人（主管）操作；请联系主管处理，或请管理员为你开通复核权限后重试'
  const notifyVoidBlocked = useBlockedNotify([voidNeedsReviewerReason], '作废')

  const contractFileControl = <>
    {/* 原来直接摆一个浏览器原生「选择文件 / 未选择任何文件」，
        和同页 Semi 控件不是一个物种（2026-11-17 视觉审视 V2-12）。
        改成和「上传签署件」同一套：自定义按钮 + 隐藏输入框，
        系统文件选择窗口仍然是浏览器原生的（这层该原生就原生）。 */}
    <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
      <Button onClick={() => originalFileInput.current?.click()}>选择文件</Button>
      <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
        {originalFile ? originalFile.name : '尚未选择文件（支持 .pdf / .doc / .docx）'}
      </span>
      {originalFile && (
        <button type="button" className="crm-text-action"
          onClick={() => {
            setOriginalFile(null)
            setOriginalFileId(null)
            if (originalFileInput.current) originalFileInput.current.value = ''
          }}
        >
          清除
        </button>
      )}
    </div>
    <input
      ref={originalFileInput}
      type="file"
      accept=".pdf,.doc,.docx"
      style={{ display: 'none' }}
      onChange={(e) => {
        const file = e.target.files?.[0] || null
        setOriginalFile(file); setOriginalFileId(null)
        if (file && !contractTitle) setContractTitle(file.name.replace(/\.[^.]+$/, ''))
      }}
    />
  </>

  const contractCoreDisabled = Boolean(savedNewContract) || uploadMutation.isPending
  const numberMethods = [
    { value: 'manual', label: '手动填写' },
    { value: 'rule', label: '选择已有合同编号规则' },
  ]

  return (
    <div className="page-container">
        {/* 原来直接从卡片开始，没有标题区；其他模块都有「XX 中心 + 一句说明」，
            切过来会觉得少了一块（2026-11-16 巡检）。 */}
        <PageHeader
          title={templatesVisible ? '合同资料库' : '合同管理'}
          subtitle={templatesVisible
            ? '公司标准合同 / 月结协议等文件的存放处，不挂客户；业务员下载后按客户填写，再新建合同并发起天初 OA 审批'
            : '我方合同、客户合同均上传原文件；审批在天初 OA 办理，CRM 同步进度并跟催回签归档'}
          /* 2026-11-20：原来「上传合同」单独占卡片内左上角一行，右边一整排空白，
             和其它列表页"新建类按钮在页头右上"（案例库「新建案例」）也不一致。
             挪到页头 extra，卡片从表格直接开始。 */
          extra={(
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              {templatesVisible ? (
                <Button theme="borderless" onClick={() => setTemplatesVisible(false)}>
                  返回台账
                </Button>
              ) : (
                <>
                  <Button theme="borderless" onClick={() => setTemplatesVisible(true)}>
                    合同资料库
                  </Button>
                  {canManage && (
                    <>
                      {/* 2026-12-08 主人第三次反馈后定稿：
                          ① 12-07 把「新建合同」做成无边框文字是为了分主次，但配上
                             6 个字的「新建并发起审批」后，左边按钮右边一长串裸蓝字，
                             并排像「按钮 + 副标题」，重心全歪（主人："你自己不觉得别扭吗"）。
                          ② 形状不再统一：生成合同去掉框、只留蓝字表主操作；
                             发起审批保持灰框黑字。主次靠颜色和形状一起分。
                          ③ 名字按主人要求直接叫「发起审批」——这个按钮点下去就是
                             填 OA 字段、传原件、推天初 OA，叫"发起审批"最直白。
                             （行内那颗也叫"发起审批"，区别是行内针对已有合同，
                              页头这颗是新建一份并发起；页头在最右、行内在表格里，
                              位置差得远，暂按主人要求保留同名。） */}
                      {/* 2026-12-08 主人第四次反馈：生成合同不要框。
                          保留 primary 蓝字表主操作，去掉描边，避免和「发起审批」并排成两个框。 */}
                      <Button theme="borderless" type="primary" onClick={() => navigate('/documents/generate')}>
                        生成合同
                      </Button>
                      <Button theme="outline" onClick={() => openUploadModal()}>
                        发起审批
                      </Button>
                    </>
                  )}
                </>
              )}
            </div>
          )}
        />
        {!templatesVisible && (
        <SectionCard
          className={(documents?.length ?? 0) <= 8 ? 'auto-height' : undefined}
        >
          {documentsQuery.isError && (
            <Banner type="warning" fullMode={false} closeIcon={null} title="合同列表加载失败"
              description={<Button size="small" theme="borderless" loading={documentsQuery.isFetching}
                onClick={() => void documentsQuery.refetch()}>重试</Button>} />
          )}
          {(!documentsQuery.isError || documents.length > 0) && <Table<ContractDocument> className="documents-table"
            columns={[
              // 140 放不下 12 位的合同编号（实测被截成「CT202610140…」）。
              // 156 是刚好够 + 又不把表格撑出横向滚动条的宽度。
              // 类型并到编号下面第二行（2026-11-19，原宽屏档有独立「类型」列 85px）：
              // 九列加起来 1118、容器约 1130，标题只分到 120（约 7 个字），
              // 15 字的「【全场景演示】销售合同-甲」整列都是省略号。
              // 把类型降级成 11px 小灰字挂在编号下，空出的 85px 全给标题（120→205）。
              // 不丢信息、不多行高（客户列本来就是两行），宽屏窄屏从此同一套读法。
              {
                title: '合同编号',
                dataIndex: 'doc_no',
                /* 14 位单号（CT202611220007）实测 133；134 时末位被吞成
                   CT20261122000，148 才是下限。宽度改从标题那里省。 */
                width: compact ? 128 : 148,
                /* 2026-12-08 主人截图：表头「合同编号」居中、单号也居中，
                   但下面「销售合同」那行是 flex 容器，默认从左边排，整列看着歪。
                   列上显式 align:center 管第一行，第二行再显式 justifyContent:center。 */
                align: 'center',
                render: (v: string, record: ContractDocument) => (
                  <div>
                    <div>{v}</div>
                    {record.ledger_number && record.ledger_number !== v && (
                      <small>原稿 {record.ledger_number}</small>
                    )}
                    <div style={{
                      marginTop: 2,
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      gap: 4,
                      minWidth: 0,
                      fontSize: 12,
                      fontWeight: 500,
                      color: 'var(--crm-text-3)',
                    }}>
                      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {record.doc_type_label ?? '-'}
                      </span>
                      {/* 签署回传视频只存 NAS 链接，台账得一眼看出这单传没传：
                          不标的话只能逐份点开详情才知道（2026-12-07 主人要求）。 */}
                      {(record.media_link_count ?? 0) > 0 && (
                        <span
                          title={`已登记 ${record.media_link_count} 个签署视频链接`}
                          style={{
                            flex: 'none',
                            padding: '0 4px',
                            borderRadius: 4,
                            background: 'rgba(47, 109, 246, .10)',
                            color: '#2f6df6',
                            fontSize: 12,
                            fontWeight: 600,
                            lineHeight: '15px',
                          }}
                        >
                          视频 {record.media_link_count}
                        </span>
                      )}
                    </div>
                  </div>
                ),
              },
              // 标题不给上限时它会吃掉所有剩余宽度（实测 270px），
              // 把后面的列全顶到屏幕外；205 是"销售合同-甲"这类标题的实测
              // 上限（约 12–13 字）再留些余量。
              {
                title: '标题',
                dataIndex: 'title',
                /* 205 只够 12–13 个字；「【验收】非正式合同 202611180001」被截成
                   「【验收】非正式合同 20261…」。没有到期日列时把省下的 80px 给它。 */
                /* 190 时「销售合同（化妆品外箱+内衬）」这种还是被截（2026-11-20 实拍），
                   而右边其实还剩七十来像素 —— 九列合计 1057 撑不满 1130。
                   把余量给标题：hasExpiry 档 190→240（无到期日档本来就 288）。 */
                width: compact ? 160 : hasExpiry ? 188 : 288,
                // 标题超过列宽会被省略成「【全场景演示】销售…」，悬停要看得到全文
                // （2026-11-17 视觉审视 V-03）。同时给 title 属性，键盘/读屏也能读到。
                render: (v: string, record: ContractDocument) => (
                  <div style={{ minWidth: 0 }}>
                    <span
                      title={v}
                      className="cell-strong"
                      style={{
                        display: 'block',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {v}
                    </span>
                    {compact && (
                      <div
                        title={record.customer_name ?? '-'}
                        style={{
                          marginTop: 2,
                          fontSize: 12,
                          color: 'var(--crm-text-3)',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {record.customer_name ?? '-'}
                      </div>
                    )}
                  </div>
                ),
              },
              ...(compact
                ? []
                : [// 客户名是台账的识别维度：原来 95px 只够放五个字，
                // 满屏「青岛包装…」「【全场景…」，一列全是省略号等于没有客户列。
                // 从标题（160→120）和到期日（90→80）各让一点，整表总宽不变。
                {
                  title: '客户',
                  dataIndex: 'customer_name',
                  width: 98,
                  // 140px 只放得下七八个字，「【全场景演示】华东复购采购客户」这
                  // 类名字照样截。改成最多两行：一行装不下的往下走，行的总高
                  // 只多一行，比整列显示成「【全场景演示】…」有用得多。
                  render: (v: string | null) => (
                    <span
                      title={v ?? ''}
                      style={{ display: 'block', whiteSpace: 'normal', lineHeight: 1.45 }}
                    >
                      {v || '-'}
                    </span>
                  ),
                }]),
              {
                title: '状态',
                dataIndex: 'status_label',
                /* 96 是列宽；胶囊本身要 76（四字 48 + 圆点 5 + 间距 5 + 内边距 16 + 边框 2）。
                   单元格默认左右各 16 的内边距会只剩 64，把胶囊右端切掉，
                   所以这一列单独把左右内边距收到 6，不动整表总宽。 */
                width: 96,
                onCell: () => ({ style: { paddingLeft: 6, paddingRight: 6 } }),
                render: (v: string, record: ContractDocument) => {
                  // OA 审批在跑的时候，合同本身还是 draft —— 但对业务员来说
                  // "等我发起审批" 和 "等领导点头" 是两件完全不同的事，
                  // 台账上必须一眼分得开，所以这里按 OA 状态盖一层显示。
                  const oa = record.dingtalk_oa_row?.status ?? record.dingtalk_oa?.status;
                  const inApproval = oa === 'pending' || oa === 'submitting';
                  return (
                    <StatusChip
                      label={record.preparation ? v : record.status === 'signed' ? '已归档'
                        : record.status !== 'draft' ? v : inApproval ? '审批中'
                        : oa === 'approved' ? '待回签' : oa === 'rejected' ? '已驳回'
                        : oa === 'needs_review' ? '待核对' : '待提交'}
                      tone={inApproval ? 'blue' : (STATUS_TONE[record.status] ?? 'grey')}
                    />
                  );
                },
              },
              {
                // 「依据」= 这份合同是照哪一版报价 / 哪张订单签的。
                // 报价能出 V2/V3，不写清版本，台账上光看单号证明不了金额依据。
                title: compact ? '依据' : (
                  <span className="crm-help-label">
                    依据 / 来源
                    <HelpTip forLabel="依据 / 来源" text="这份合同是照哪一版报价或哪张订单签的。报价会有 V2、V3，写清版本才能对上金额" />
                  </span>
                ),
                /* 130：13 位的 SO202611180001（13px 约 101）+ 内边距 24 = 125，刚好放下；
                   再宽就是白占，不够就是「Q202610120001 …」。 */
                /* 134 时实测「SO202611180001」还是被压成「SO2026111800…」（2026-11-20 截图），
                   14 位单号比注释里估的 13 位长一位。让 15px 给「标题」，单号就不省略了。 */
                /* 160：14 位单号 + 「 V1」后缀（Q202610120001 V1）在 149 时仍被压成
                   「Q202610120001 …」（2026-11-20 实拍）。 */
                width: compact ? 170 : 160,
                render: (_: unknown, record: ContractDocument) => {
                  if (record.preparation) return record.quote_version_id ? '报价生成' : '手工起草'
                  const header = record.header_snapshot
                  const basis = record.quote_version_no
                    ? `${header?.quote_no ?? '报价'} V${record.quote_version_no}`
                    : header?.order_no
                      ? `订单 ${header.order_no}`
                      : header?.quote_no
                        ? `报价 ${header.quote_no}`
                        : ''
                  // 单号本身带类型：SO 是订单、Q 是报价。以前一律黑字，
                  // 台账一屏全是黑单号；按类型上色后"这单照订单签的还是照报价签的"扫一眼就分开了。
                  const basisCode = basis.replace(/^(订单|报价) /, '')
                  const basisColor = basisCode.startsWith('SO')
                    ? '#146c40'
                    : basisCode.startsWith('Q')
                      ? '#1f4fa8'
                      : 'var(--crm-text-2)'
                  // 「依据」和「合同来源」合成一列：前者是照哪版报价签的，
                  // 后者是我方合同 / 客户合同，都属"这份合同从哪来"。
                  // 两列各占 170 / 105，加起来把整表顶出卡片；合成一列后
                  // 来源退成第二行小灰字，一屏就塞得下了，也省得横向拖。
                  return (
                    <div style={{ display: 'grid', gap: 2 }}>
                      {basis ? (
                        <span
                          title={basis}
                          /* 窄屏 170px 放不下「订单 + 15 位单号」：去掉前缀，
                             单号本身 SO / Q 开头就能认出是订单还是报价 */
                          data-compact={compact ? '1' : undefined}
                          style={{
                            overflow: 'hidden',
                            textOverflow: 'ellipsis',
                            whiteSpace: 'nowrap',
                            color: basisColor,
                            fontWeight: 500,
                          }}
                        >
                          {/* 宽屏也去掉「订单 / 报价」前缀：SO / Q 开头本来就认得出，
                              5 个字的前缀换 5 个字的单号，150px 才放得下完整单号。 */}
                          {basisCode}
                        </span>
                      ) : (
                        <span style={{ color: 'var(--crm-text-3)' }}>未绑定</span>
                      )}
                      <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                        {record.contract_origin_label || '来源未标注'}
                      </span>
                    </div>
                  )
                },
              },
              // 「合同来源」从第 4 位挪到「依据」后面：它是"我方合同 / 客户合同"，
              // 实际数据里满屏都是「来源未标注」，占着黄金位置却没信息；
              // 让位给「依据」——那份合同到底照哪一版报价签的，才是要一眼看到的。
              // 到期日 / 签署时间是两个**经常为空**的列（草稿合同一律是横杠），
              // 却排在首屏位置上，把真正有内容的「依据」挤到了滚动区。
              // 有值的往前、空着的往后 —— 用户不用横滑就能看见这段合同照哪版报价签的。
              // 到期日、签署时间原来各占一列（108+108），加上其余六列整表 1118px，
              // 而 1280 屏的内容区只有 ~990px —— 右边这两列直接被推到屏幕外，
              // 必须横滑才看得见，可它们恰恰是"签没签、什么时候到期"的答案。
              // 合成一列两行：省下 98px，一屏装得下整张表，信息一条不少。
              ...(compact
                ? []
                : [{
                    title: '签署 / 到期',
                    dataIndex: 'signed_at',
                    width: 118,
                    onCell: () => ({ style: { paddingLeft: 8, paddingRight: 8 } }),
                    render: (_v: string | null, record: ContractDocument) => (
                      <div style={{ fontSize: 12, lineHeight: 1.55, fontVariantNumeric: 'tabular-nums' }}>
                        <div>{record.signed_at ? formatBeijingDate(record.signed_at) : <span style={{ color: 'var(--crm-text-3)' }}>未签</span>}</div>
                        <div style={{ color: 'var(--crm-text-3)' }}>
                          {record.expiry_date ? `至 ${record.expiry_date}` : '无到期日'}
                        </div>
                      </div>
                    ),
                  }]),
              {
                // 「下载」不跟管理操作挤在一起：下载接口要的是 order:view，
                // 原来整列挂在 canManage 下，只读用户连下载入口都看不见。
                title: '操作',
                // 九个列宽加起来 1146，比内容区（1130）多 16，挤出横向滚动条。
                // 从「到期日」和「操作」各让一点：到期日 90 够放 2026-11-16。
                // 165 不变：加宽会把整张表撑出横向滚动条（2026-11-17 实拍到 200 就滚了）。
                // 所以这里靠"每个词只占该占的字数"来省地方：下载、签署都是两个字的动作词。
                /* 三个动作词（详情 / 下载 / 更多）实测 140，150 留一点余量。 */
                /* 170：草稿态的「详情 / 登记回签 / 更多」三个词，150 时最后那个被压成
                   「更多…」（2026-11-20 实拍）。总宽仍守在 1130 以内，标题让出 20。 */
                width: compact ? 144 : 162,
                // 这一列原来是 260 宽、还排在最后：整张表 1400、容器只有 1130，
                // 结果「下载 / 详情 / 登记签署」全被推到屏幕外，必须横向拖才能点 ——
                // 高频操作用户最不该找不着。固定在右侧，横滑时它始终在。
                // 170 是按"下载合同原稿 + 详情"两个链接实测的，少了会变省略号。
                fixed: 'right',
                // 操作列收敛（2026-11-17 视觉审视 D-01）：原来最多 7 个文字链接挤在
                // 165px 里，竖成 4 行、整行被撑高，看着像一列乱码。现在分三层：
                //   ① 详情 / 下载原稿       —— 谁都要用的两个
                //   ② 当前阶段该做的那一个   —— 草稿态是「登记签署」，OA 审批中是「查看 OA 审批」
                //   ③ 「更多」下拉          —— 撤回 OA / 发起 OA / 作废 / 删除这些长尾
                // 判据一个没动：能不能点、点了会失败还是成功，仍走原来的权限与状态判断；
                // 只是把"入口摆在哪"改了。作废被复核人挡住时，条目仍给，点一下弹原因。
                render: (_: unknown, record: ContractDocument) => {
                  if (record.preparation) {
                    const { draft_id, export_id } = record.preparation
                    return <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'center', gap: 8 }}>
                      {draft_id && <button className="crm-text-action" type="button"
                        onClick={() => navigate('/documents/generate?draft=' + draft_id)}>继续编辑</button>}
                      {export_id && <>
                        <button className="crm-text-action" type="button"
                          onClick={() => void downloadContractExport({ id: export_id, file_name: record.title })}>下载 Word</button>
                        {record.status_label !== '待重新导出' && <button className="crm-text-action" type="button"
                          onClick={() => openUploadModal(record)}>发起审批</button>}
                      </>}
                      {canManage && <button type="button" className="crm-text-action"
                        style={{ color: 'var(--semi-color-danger)' }}
                        onClick={() => Modal.confirm({
                          title: `删除${export_id ? '导出记录' : '合同草稿'}？`,
                          content: `${record.title} 将移入回收站${draft_id && export_id ? '，关联草稿一并移入' : ''}，可在回收站中恢复`,
                          okButtonProps: { type: 'danger' },
                          onOk: () => deleteMutation.mutate(record.id),
                        })}>删除</button>}
                    </div>
                  }
                  const oaPending = (record.dingtalk_oa_row?.status ?? record.dingtalk_oa?.status) === 'pending'
                  const { action, hint } = contractStage(record)
                  const stageAction = canManage && record.status === 'draft' ? {
                    label: action === 'sign' ? '登记回签' : action === 'start' && !record.dingtalk_oa
                      ? '发起审批' : action === 'basis' ? '补依据' : '看审批',
                    onClick: () => {
                      if (action === 'sign') openSignModal(record)
                      else if (action === 'start' && !record.dingtalk_oa) openOaStart(record)
                      else setDetailTarget(record)
                    },
                  } : null
                  // 主操作只能有一个（2026-11-17 复验 D-01 收尾）：
                  // 草稿态是「签署 / 看 OA」，其余状态（已签、作废）就是「下载」——
                  // 那一行的下一步动作本来就是把这单原件发出去。
                  const primaryAction = stageAction ?? {
                    label: '下载',
                    onClick: () => void downloadContractDoc(record),
                  }
                  // 「下载」不做主操作时退到「更多」里，仍是同一个入口、同一个权限判断，
                  // 只是不再跟主操作抢同一行的视觉重量。
                  const downloadInMore = Boolean(stageAction)

                  const more: { key: string; label: string; onClick?: () => void; danger?: boolean }[] = []

                  if (downloadInMore) {
                    more.push({ key: 'download', label: '下载原件', onClick: () => void downloadContractDoc(record) })
                  }

                  if (canManage && record.status === 'draft') {
                    if (oaPending && (record.dingtalk_oa_row?.provider ?? record.dingtalk_oa?.provider) === 'self_oa') {
                      more.push({
                        key: 'withdraw-oa',
                        label: '撤回 OA 审批',
                        onClick: () =>
                          Modal.confirm({
                            title: '撤回 OA 合同审批？',
                            content: '撤回只对仍在审批中的 OA 流程生效，已完成的审批不能撤回',
                            onOk: () => withdrawOaMutation.mutate(record.id),
                          }),
                      })
                    } else if ((record.dingtalk_oa_row?.provider ?? record.dingtalk_oa?.provider) === 'dingtalk') {
                      // 只读的历史天初 OA 审批：给一行说明，不占主位
                      more.push({ key: 'oa-readonly', label: '历史审批（只读）' })
                    }
                  }

                  if (canManage && record.status !== 'void') {
                    if (record.status !== 'signed' || isReviewer) {
                      more.push({
                        key: 'void',
                        danger: true,
                        label: '作废',
                        onClick: () => {
                          setVoidTarget(record)
                          setVoidReason('')
                        },
                      })
                    } else {
                      // 不是复核人：条目照样给，点一下把原因说出来（不静默消失）
                      more.push({ key: 'void-blocked', label: '作废（需复核人操作）', onClick: notifyVoidBlocked })
                    }
                  }

                  if (canManage && (record.status === 'draft' || record.status === 'void')) {
                    more.push({
                      key: 'delete',
                      danger: true,
                      label: '删除',
                      onClick: () =>
                        Modal.confirm({
                          title: `删除合同 ${record.doc_no}？`,
                          content: '合同将移入回收站，可在"回收站 → 合同"中恢复',
                          okButtonProps: { type: 'danger' },
                          onOk: () => deleteMutation.mutate(record.id),
                        }),
                    })
                  }

                  return (
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, whiteSpace: 'nowrap', fontSize: 13, paddingRight: 2 }}>
                      <button type="button" className="crm-text-action" onClick={() => setDetailTarget(record)}>详情</button>
                      {/* 收敛后只剩三样：详情（看）、一个主操作（做）、更多（长尾）。
                          原来「下载」和阶段动作并排都是蓝的，看不出这行该干什么。 */}
                      <button type="button" className="crm-text-action"
                        title={stageAction ? hint : '下载合同原件'}
                        style={{ color: 'var(--crm-primary)', fontWeight: 600 }}
                        onClick={primaryAction.onClick}
                      >
                        {primaryAction.label}
                      </button>
                      {more.length > 0 && (
                        <Dropdown
                          trigger="click"
                          position="bottomRight"
                          clickToHide
                          render={
                            <Dropdown.Menu>
                              {more.map((item) => (
                                <Dropdown.Item
                                  key={item.key}
                                  onClick={item.onClick ?? (() => Toast.info(item.label))}
                                >
                                  <span style={{ color: item.danger ? 'var(--crm-danger, #d45)' : undefined }}>
                                    {item.label}
                                  </span>
                                </Dropdown.Item>
                              ))}
                            </Dropdown.Menu>
                          }
                        >
                          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-text-2)' }}>更多</button>
                        </Dropdown>
                      )}
                    </span>
                  )
                },
              },
            ]}
            // 原来这里是 scroll={{ x: 'max(100%, 1400px)' }} —— 把表格最小宽硬锁在 1400，
            // 于是无论怎么调列宽都还是 1400、永远留着横向滚动条（容器只有 1130）。
            // Semi 对这类字符串写法会直接当 min-width 用。现在列宽和约 1110 < 1130，
            // 去掉它，表格就跟着容器走，一屏看完不用横滑。
            // 但少了 scroll 参数后 Semi 会按列宽合计撑开（实测 1146 > 容器 1130），
            // 所以补一条 x: '100%' 明确要求「宽度跟容器」，列多时按比例压。
            scroll={{ x: '100%' }}
            dataSource={documents}
            loading={documentsQuery.isLoading}
            rowKey="id"
            pagination={(documentsQuery.data?.total ?? 0) <= docPageSize ? false : {
              currentPage: docPage,
              pageSize: docPageSize,
              total: documentsQuery.data?.total ?? 0,
              onPageChange: setDocPage,
              showSizeChanger: true,
              pageSizeOpts: [10, 20, 50, 100],
              onPageSizeChange: (size: number) => { setDocPageSize(size); setDocPage(1) },
            }}
            empty={
              documentsQuery.isSuccess
                ? canManage
                  ? '暂无合同，点击「发起审批」填写信息并添加原文件'
                  : '暂无合同，上传需具备「订单管理」权限'
                : ''
            }
          />}
          {documentsQuery.isSuccess && documentsQuery.data.total <= docPageSize && (
            <div style={{ marginTop: 10, textAlign: 'right', fontSize: 12, color: 'var(--crm-text-3)' }}>
              共 {documentsQuery.data.total} 条
            </div>
          )}
        </SectionCard>
        )}

      <Modal
        title="发起审批"
        visible={uploadVisible}
        className="oa-form-modal" centered
        onCancel={() => {
          if (uploadMutation.isPending || newOaUploading || contractCreateUnconfirmed) return
          setUploadVisible(false)
            }}
        maskClosable={false}
        footer={<div className="oa-form-actions">
          {newContractError
            ? <div role="alert" className="contract-submit-alert">
                <IconAlertCircle aria-hidden="true" size="large" />
                <span>{newContractError}</span>
              </div>
            : (newOaUploading || !newTemplate?.fields.length) && (
              <span role="status" className="oa-form-hint" style={{ marginRight: 'auto' }}>
                {newOaUploading ? '附件上传中，请稍后提交' : contractOaFieldsQuery.isFetching ? '正在读取审批模板' : '审批模板不可用，请检查 OA 配置'}
              </span>
            )}
          <Button className="oa-form-cancel" disabled={uploadMutation.isPending || newOaUploading || contractCreateUnconfirmed} onClick={() => setUploadVisible(false)}>取消</Button>
          {!savedNewContract && <Button theme="borderless" disabled={uploadMutation.isPending || newOaUploading} onClick={() => saveNewContract(false)}>保存草稿</Button>}
          <Button theme="solid" type="primary" className="oa-form-primary" loading={uploadMutation.isPending}
            disabled={newOaUploading || !newTemplate?.fields.length}
            onClick={() => saveNewContract(true)}>提交审批</Button>
        </div>}
        width={720}
      >
        <fieldset disabled={uploadMutation.isPending || contractCreateUnconfirmed} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
          {/* 客户提到最上面（2026-12-08 主人："这啥意思呀，去哪填"）——
              它是必填，原来压在一整屏 OA 字段后面的「CRM 合同关联」里，
              报错红字在顶、输入框在底，等于让人找不着。 */}
          <div style={{ marginBottom: 12 }}>
            <div style={{ marginBottom: 4 }}>客户<RequiredMark /></div>
            <Select
              style={{ width: '100%' }}
              placeholder="搜索客户名称"
              filter={optionMatcher}
              remote
              loading={customersQuery.isFetching}
              onSearch={setCustomerKeyword}
              disabled={Boolean(savedNewContract || originRow)}
              value={uploadForm.customer_id}
              renderSelectedItem={(option: { label?: React.ReactNode }) => selectedCustomer && selectedCustomer.value === uploadForm.customer_id
                ? selectedCustomer.label : option.label}
              onChange={v => {
                const customer = customerOptions.find(option => option.value === v)
                if (!customer) return
                setSelectedCustomer(customer)
                setUploadForm({
                  ...uploadForm,
                  customer_id: customer.value,
                  quote_id: undefined,
                  quote_version_id: undefined,
                })
              }}
              optionList={customerOptions}
            />
          </div>
          {originRow && <p className="workflow-guide">已关联 {originRow.doc_no}，旧版 Word 的数量可能缺少末尾的零。请核对明细和合计数量，上传确认后的最终原件</p>}
          {savedNewContract && <p role="status" className="workflow-guide">合同 {savedNewContract.doc_no} 已保存，可以核对审批字段后重试</p>}
          {nativeContract && newTemplate && <>
            <ContractOaFields
              data={{ ...newTemplate, fields: newOaDefinitions, defaults: newOaDefaults }}
              docId={savedNewContract?.id}
              values={newOaFields}
              onChange={setNewOaFields}
              onUploadBusy={setNewOaUploading}
              templateLayout
              controls={{
                contract_files: <fieldset disabled={contractCoreDisabled} style={{ border: 0, padding: 0, margin: 0 }}>
                  {contractFileControl}
                </fieldset>,
                contract_name: <Input aria-label="合同名称" value={contractTitle} onChange={setContractTitle} disabled={contractCoreDisabled} />,
                number_method: <Select aria-label="合同编号生成方式" style={{ width: '100%' }}
                  value={numberRuleType} onChange={(value) => setNumberRuleType(value as 'manual' | 'rule')}
                  disabled={contractCoreDisabled} optionList={numberMethods} />,
                manual_number: <Input aria-label="合同编号" value={contractNumber} onChange={setContractNumber}
                  disabled={contractCoreDisabled} placeholder="留空时由 CRM 生成编号" />,
                number_rule: <Input readOnly aria-label="合同编号规则" value="系统默认规则" />,
              }}
              partyNames={{
                our_parties: { value: ourCompany, onChange: setOurCompany, disabled: contractCoreDisabled },
                other_parties: { value: counterparty, onChange: setCounterparty, disabled: contractCoreDisabled },
              }}
            />
            <h3 className="oa-form-section-title oa-form-divider">CRM 合同关联</h3>
          </>}
          <fieldset disabled={Boolean(savedNewContract) || uploadMutation.isPending} style={{ display: 'grid', gap: 12, padding: 0, margin: 0, minWidth: 0, border: 0 }}>
          <div>
            <div style={{ marginBottom: 4 }}>合同来源（选填）</div>
            <Select
              style={{ width: '100%' }}
              showClear
              placeholder="选择我方合同或客户合同"
              value={contractOrigin}
              onChange={(v) => setContractOrigin(v === 'company' || v === 'customer' ? v : undefined)}
              optionList={[{ value: 'company', label: '我方合同' }, { value: 'customer', label: '客户合同' }]}
            />
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 4 }}>
              我方合同：使用我方提供的条款版本；客户合同：使用客户提供的条款版本
            </div>
          </div>
          {!nativeContract && <>
          <div>
            <div style={{ marginBottom: 4 }}>合同名称<RequiredMark /></div>
            <Input value={contractTitle} onChange={setContractTitle} placeholder="填写合同名称，需与天初 OA 一致" />
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 12 }}>
            <div>
              <div style={{ marginBottom: 4 }}>我方主体<RequiredMark /></div>
              <Input value={ourCompany} onChange={setOurCompany} placeholder="请填写我方签约主体全称" />
            </div>
            <div>
              <div style={{ marginBottom: 4 }}>对方主体<RequiredMark /></div>
              <Input value={counterparty} onChange={setCounterparty} placeholder="请填写对方签约主体全称" />
            </div>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 12 }}>
            <div>
              <div style={{ marginBottom: 4 }}>合同编号生成方式<RequiredMark /></div>
              <Select
                value={numberRuleType}
                onChange={(v) => setNumberRuleType(v as 'manual' | 'rule')}
                optionList={[
                  { value: 'manual', label: '手动填写' },
                  { value: 'rule', label: '选择已有合同编号规则' },
                ]}
              />
            </div>
            <div>
              {numberRuleType === 'manual' ? (
                <div>
                  <div style={{ marginBottom: 4 }}>合同编号</div>
                  <Input
                    value={contractNumber}
                    onChange={setContractNumber}
                    placeholder="选填；留空则使用 CRM 自动生成的编号"
                  />
                </div>
              ) : (
                <div>
                  <div style={{ marginBottom: 4 }}>合同编号规则<RequiredMark /></div>
                  <Input value="系统默认规则" readOnly placeholder="系统默认规则" />
                  <div style={{ fontSize: 12, color: '#8a94a6', marginTop: 4 }}>
                    系统将根据所选规则自动生成合同编号
                  </div>
                </div>
              )}
            </div>
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>
              <span className="crm-help-label">
                合同原文件（Word / PDF）
                <HelpTip forLabel="合同原文件" text="未签署的合同原稿与回签后的「签署原件」分开保存" />
              </span>
            </div>
            {contractFileControl}
          </div>
          </>}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 12 }}>
            <div>
              <div style={{ marginBottom: 4 }}>关联报价（可选）</div>
              <Select
                style={{ width: '100%' }}
                placeholder={uploadForm.customer_id ? '该客户的报价单' : '先选客户'}
                filter={optionMatcher}
                disabled={Boolean(originRow) || !uploadForm.customer_id}
                loading={genQuotesQuery.isFetching}
                value={uploadForm.quote_id}
                onChange={(v) =>
                  setUploadForm({
                    ...uploadForm,
                    quote_id: v as number,
                    // 换报价就清掉版本：那是上一张报价的版本号，挂到新报价上必然对不上
                    quote_version_id: undefined,
                  })
                }
                optionList={genQuotes.map((q) => ({
                  value: q.id,
                  label: `${q.quote_no}（${q.status_label}）`,
                }))}
              />
            </div>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 260px), 1fr))', gap: 12 }}>
            <div>
              <div style={{ marginBottom: 4 }}>报价版本（决定合同上的金额与条款）</div>
              <Select
                style={{ width: '100%' }}
                placeholder={uploadForm.quote_id ? '选具体版本' : '先选报价单'}
                disabled={Boolean(originRow) || !uploadForm.quote_id}
                loading={genVersionsQuery.isFetching}
                value={uploadForm.quote_version_id}
                onChange={(v) => setUploadForm({ ...uploadForm, quote_version_id: v as number })}
                optionList={genVersions.map((v) => ({
                  value: v.id,
                  label: `V${v.version_no} · ¥${v.total_amount}`,
                }))}
              />
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 4 }}>
                合同会钉死这一版：报价之后出 V2、V3 都不会改动已保存的合同。
                不选也能先备条款，但登记签署前必须补上正式依据
              </div>
            </div>
            {!newTemplate?.fields.length && <div>
              <div style={{ marginBottom: 4 }}>合同到期日（可选）</div>
              <DatePicker type="date" format="yyyy-MM-dd" showClear style={{ width: '100%' }}
                value={uploadForm.expiry_date ? new Date(uploadForm.expiry_date) : undefined}
                onChange={(_, dateStr) => setUploadForm({ ...uploadForm, expiry_date: (dateStr as string) || '' })} />
            </div>}
          </div>
          </fieldset>
          {!nativeContract && <div style={{ marginTop: 16 }}>
            {newTemplate?.fields.length ? <ContractOaFields
              data={{ ...newTemplate, fields: newOaDefinitions, defaults: newOaDefaults }}
              docId={savedNewContract?.id}
              values={newOaFields}
              onChange={setNewOaFields}
              onUploadBusy={setNewOaUploading}
              contactsOnly
              omitted={['contract_name', 'contract_files', 'applicant_name', 'applicant', 'department', 'start_type',
                'number_method', 'contract_number_rule_type', 'manual_number', 'contract_number', 'number_rule', 'contract_number_rule_fix']}
            /> : <div role="status">
              {contractOaFieldsQuery.isPending ? '正在读取天初 OA 合同模板…' :
                newTemplate?.message || '暂时无法读取天初 OA 合同模板。可以先保存草稿'}
              {!contractOaFieldsQuery.isPending && <Button onClick={() => void contractOaFieldsQuery.refetch()}>重新读取</Button>}
            </div>}
          </div>}
        </fieldset>
      </Modal>

      {templatesVisible && (
        <SectionCard className="auto-height">
        <div style={{ display: 'grid', gap: 14 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--crm-text-3)' }}>
            <span>同一份资料再存一次会自动成为新版本，旧版本保留可追溯；同一份文件重复保存不会建重复版本</span>
            <HelpTip
              forLabel="合同资料库"
              text="公司标准合同 / 月结协议等文件的存放处，不挂客户。业务员下载后按客户填写，再新建合同并发起天初 OA 审批；这里只存档，不参与系统自动生成"
            />
          </div>
          {canUploadTemplateFile ? (
            <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 132px minmax(0, 1fr) auto', gap: 8, alignItems: 'center' }}>
              <Input
                value={templateName}
                onChange={(v) => { setTemplateName(v); setTemplateNameTouched(true) }}
                maxLength={128}
                placeholder="资料名称，例如：货款月结协议（一件代发专用）"
              />
              <Select
                value={templateType}
                onChange={(v) => setTemplateType(v as 'contract' | 'monthly')}
                optionList={[
                  { value: 'contract', label: '销售合同' },
                  { value: 'monthly', label: '月结协议' },
                ]}
              />
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                <Button disabled={saveTemplateMutation.isPending} onClick={() => templateFileInput.current?.click()}>
                  选择文件
                </Button>
                <span
                  title={templateFile?.name}
                  style={{
                    fontSize: 12,
                    color: 'var(--crm-text-3)',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}
                >
                  {templateFile ? templateFile.name : '支持 .pdf / .doc / .docx'}
                </span>
                <input
                  ref={templateFileInput}
                  type="file"
                  accept=".pdf,.doc,.docx"
                  style={{ display: 'none' }}
                  onChange={(e) => {
                    const file = e.target.files?.[0] || null
                    setTemplateFile(file)
                    setTemplateFileId(null)
                    // 选文件自动带出名称：名称没被人改过时才覆盖，改过就尊重人的输入
                    if (file && !templateNameTouched) {
                      setTemplateName(file.name.replace(/\.[^.]+$/, ''))
                    }
                  }}
                />
              </div>
              <Button
                type="primary"
                loading={saveTemplateMutation.isPending}
                disabled={!templateName.trim() || !templateFile || saveTemplateMutation.isPending}
                onClick={() => saveTemplateMutation.mutate()}
              >
                保存资料
              </Button>
            </div>
          ) : (
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              上传资料需要「订单管理」和「文件管理」权限；没有权限时只能查看和下载已有资料
            </div>
          )}
          <Table<ContractTemplate>
            rowKey="id"
            size="small"
            loading={templatesQuery.isFetching}
            dataSource={(templatesQuery.data ?? []).filter((row) => Boolean(row.file))}
            pagination={false}
            empty={templatesQuery.isPending ? '正在读取合同资料库…' : '合同资料库还是空的——点「选择文件」上传一份标准合同文件'}
            columns={[
              {
                title: '资料名称',
                dataIndex: 'name',
                width: '24%',
                ellipsis: true,
                render: (v: string) => (
                  <span className="cell-strong" title={v} style={{ display: 'inline-block', maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', verticalAlign: 'bottom' }}>{v}</span>
                ),
              },
              { title: '类型', dataIndex: 'doc_type_label', width: '10%' },
              {
                title: '版本',
                dataIndex: 'version',
                width: '8%',
                render: (v: number, record) => (
                  <span>
                    v{v}
                    {record.is_current ? <span style={{ marginLeft: 4, fontSize: 12, color: 'var(--crm-text-3)' }}>当前</span> : null}
                  </span>
                ),
              },
              {
                title: '原文件',
                dataIndex: 'file',
                width: '30%',
                ellipsis: true,
                render: (file: ContractTemplate['file']) => {
                  if (!file) {
                    return <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>—</span>
                  }
                  const textStyle = {
                    display: 'inline-block',
                    maxWidth: '100%',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                    verticalAlign: 'bottom',
                    textAlign: 'left',
                  } as const
                  if (!can('file:view')) return <span style={textStyle} title={file.file_name}>{file.file_name}</span>
                  return (
                    <button
                      type="button"
                      className="crm-text-action"
                      title={file.file_name}
                      style={textStyle}
                      onClick={() => void showDownloadResult(downloadFile(file.file_id, file.file_name))}
                    >
                      {file.file_name}
                    </button>
                  )
                },
              },
              {
                title: '保存时间',
                dataIndex: 'created_at',
                width: '14%',
                render: (v: string) => formatBeijingDate(v),
              },
              ...(canManage
                ? [{
                    title: '操作',
                    width: '14%',
                    render: (_: unknown, record: ContractTemplate) => {
                      if (!record.file) return <span style={{ color: 'var(--crm-text-3)' }}>—</span>
                      if (!isAdmin && record.created_by !== currentUserId) {
                        return <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>仅上传人可删</span>
                      }
                      return (
                        <Popconfirm
                          title="把这份合同资料移入回收站？"
                          content="原文件会保留，可在回收站恢复"
                          onConfirm={() => deleteTemplateMutation.mutate(record.id)}
                        >
                          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-danger)' }}>
                            删除
                          </button>
                        </Popconfirm>
                      )
                    },
                  }]
                : []),
            ]}
          />
        </div>
        </SectionCard>
      )}

      <Modal
        width={520}
        title={
          <span className="crm-help-label">
            登记回签：{signTarget?.doc_no ?? ''}
            <HelpTip forLabel="登记回签" text="把客户盖章后寄回的合同扫描件上传归档。回签完成，这份合同才算正式生效" />
          </span>
        }
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        visible={Boolean(signTarget)}
        onCancel={() => { if (!signMutation.isPending) closeSignModal() }}
        footer={
          <div className="workflow-modal-actions">
            <Button type="tertiary" onClick={() => { if (!signMutation.isPending) closeSignModal() }}>取消</Button>
            <GuardedButton type="primary" theme="solid" loading={signMutation.isPending}
              disabled={!signFileId || signUploading || Boolean(signReuseWarning && !signReuseReason.trim())}
              blockedReasons={signBlockedReasons} onClick={() => signMutation.mutate()}
            >确认归档</GuardedButton>
          </div>
        }
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            上传或选择双方签好的合同。确认归档后，在合同详情的「签署原件」可以找到这份文件
          </div>
          {/* 光一个单号不足以确认"签的是哪份"——把客户、合同名、双方主体摆出来对一眼 */}
          <div className="inline-note" style={{ margin: 0, display: 'grid', gap: 2 }}>
            <div>客户：<strong>{signTarget?.customer_name || '—'}</strong> · {signTarget?.doc_type_label || '合同'}</div>
            <div>合同名称：{signTarget?.title || '—'}</div>
            <div>我方：{signTarget?.our_company || '—'}</div>
            <div>对方：{signTarget?.counterparty_name || '—'}</div>
          </div>
          {/* 光把按钮禁用会变成"点不动也没说为什么"，原因必须写在脸上 */}
          {signNeedsBasis && (
            <div role="alert" style={{ color: 'var(--crm-danger, #d45)', fontSize: 12 }}>
              归档前请在合同详情的「业务依据」中关联报价
            </div>
          )}
          <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            {/* 灰按钮要能解释自己：用共用件 `GuardedButton`（2026-10-15 换），
              它内部就是"禁用态 pointerEvents:none + 外层接点击"，页面不用再手写。 */}
            <GuardedButton
              loading={signUploading}
              disabled={!canUploadSignFile || signMutation.isPending}
              blockedReasons={canUploadSignFile ? [] : [noFileManageReason]}
              action="上传"
              onClick={() => signFileInput.current?.click()}
            >
              上传签署件
            </GuardedButton>
            <input
              ref={signFileInput}
              type="file"
              style={{ display: 'none' }}
              onChange={(event) => {
                const file = event.target.files?.[0]
                if (file) void uploadSignFile(file)
                event.target.value = ''
              }}
            />
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {signFileId
                ? `已选：${selectedSignFile?.file_name ?? '已选文件'}`
                : '尚未选择文件'}
            </span>
          </div>
          {signFiles.length > 0 && (
            <Select
              placeholder="或从已上传的文件里选"
              value={signFileId ?? undefined}
              onChange={(value) => selectSignFile(value as number)}
              disabled={signMutation.isPending || signUploading}
              optionList={signFiles.map((row) => ({
                value: row.id,
                label: row.file_name,
              }))}
            />
          )}
          {/* 签署视频（2026-12-08 主人："那个上传视频这里为啥没有"）——
              签约录像最自然的时点就是回签这一刻。原来只能关掉弹窗回详情页再传，
              这里给个独立上传：走同一套 uploadVideoFor，立即登记成 media_link，
              不参与归档提交，传不传都不影响「确认归档」。
              也正因为是独立请求，扫件上传中不能点它——两个上传并发会各占带宽。 */}
          <div style={{ borderTop: '1px solid var(--crm-border)', paddingTop: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <b>签署视频（选填）</b>
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                {signVideoCount > 0 ? `已登记 ${signVideoCount} 个` : '未上传'}
              </span>
            </div>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)', margin: '4px 0 8px' }}>
              签约现场录像传上来留档，单个不超过 500 MB。不传也能归档
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <GuardedButton
                loading={signVideoUploading}
                disabled={signMutation.isPending || signUploading}
                blockedReasons={signUploading ? ['请等待签署件上传完成后再上传视频'] : []}
                action="上传视频"
                onClick={() => signVideoInput.current?.click()}
              >上传签约视频</GuardedButton>
              <input
                ref={signVideoInput}
                type="file"
                accept="video/*"
                style={{ display: 'none' }}
                onChange={(event) => {
                  const file = event.target.files?.[0]
                  const targetId = signTargetIdRef.current
                  if (!file || !targetId) return
                  void (async () => {
                    setSignVideoUploading(true)
                    const ok = await uploadVideoFor(targetId, file)
                    setSignVideoUploading(false)
                    if (ok) setSignVideoCount((count) => count + 1)
                    if (signVideoInput.current) signVideoInput.current.value = ''
                  })()
                }}
              />
            </div>
          </div>
          {signReuseWarning && (
            <div style={{ display: 'grid', gap: 8, border: '1px solid var(--crm-border)', borderRadius: 8, padding: 12 }}>
              <div role="alert">{signReuseWarning}</div>
              <label htmlFor="sign-file-reuse-reason">回签文件复用说明</label>
              <TextArea id="sign-file-reuse-reason" aria-label="回签文件复用说明"
                placeholder="例如：两份合同已签字盖章，扫描在同一个 PDF 里"
                maxCount={255} value={signReuseReason} onChange={setSignReuseReason}
                disabled={signMutation.isPending} />
            </div>
          )}

        </div>
      </Modal>

      <Modal
        width={900}
        title={`发起天初 OA 合同审批：${oaStartTarget?.doc_no ?? ''}`}
        className="oa-form-modal" centered
        visible={Boolean(oaStartTarget)}
        onCancel={closeOaStart}
        onOk={submitOaStart}
        confirmLoading={startOaMutation.isPending}
        maskClosable={!startOaMutation.isPending}
        okText="提交 OA 审批"
        okButtonProps={{
          className: "oa-form-primary",
          disabled: oaFormBusy || !oaStartTarget?.our_company?.trim() || !oaStartTarget?.counterparty_name?.trim(),
        }}
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 10 }}>
          <div className="inline-note" style={{ margin: 0, overflowWrap: 'anywhere' }}>
            CRM 关联客户 <strong>{oaStartTarget?.customer_name || '客户名称暂不可显示'}</strong>
          </div>
          <p className="workflow-guide">
            下方列出天初 OA 合同审批字段。CRM 已有的信息会预填，带 * 的是本次必填项
          </p>
          <div>我方主体：{oaStartTarget?.our_company || '未填写'}</div>
          <div>对方签约主体：{oaStartTarget?.counterparty_name || '未填写'}</div>
          {(!oaStartTarget?.our_company?.trim() || !oaStartTarget?.counterparty_name?.trim()) &&
            <p className="workflow-guide">这份合同缺少签约主体。请联系管理员补齐信息后再提交</p>}
          {oaStartTarget && (
            <ContractOaForm
              key={oaStartTarget.id}
              docId={oaStartTarget.id}
              values={oaFields}
              onChange={setOaFields}
              onBusy={setOaFormBusy}
              onMissing={setMissingOaField}
              onTemplateVersion={setOaFormVersion}
            />
          )}
        </div>
      </Modal>

      <Modal
        width={520}
        title={`作废：${voidTarget?.doc_no ?? ''}`}
        visible={Boolean(voidTarget)}
        onCancel={closeVoidModal}
        onOk={() => voidMutation.mutate({ id: voidTarget!.id, reason: voidReason.trim() })}
        confirmLoading={voidMutation.isPending}
        okButtonProps={{ disabled: !voidReason.trim(), type: 'danger' }}
        okText="确认作废"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 8 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            作废后不可恢复，已上传或存档的原件仍保留。原因会写进台账和审计，请写清楚真实原因
            —— 原来这里固定写死「页面作废」，等于什么也没说
          </div>
          <TextArea
            placeholder="作废原因（必填）"
            value={voidReason}
            onChange={setVoidReason}
            rows={3}
            maxCount={255}
          />
        </div>
      </Modal>

      <Modal
        title={
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <span>文档详情：{detailTarget?.doc_no ?? ''}</span>
            {detail && (
              <StatusChip
                label={detailInApproval ? '审批中' : detail.status_label}
                tone={detailInApproval ? 'blue' : (STATUS_TONE[detail.status] ?? 'grey')}
              />
            )}
          </span>
        }
        visible={Boolean(detailTarget)}
        onCancel={() => {
          setDetailTarget(null)
          if (requestedContract) {
            setSearchParams((previous) => {
              const next = new URLSearchParams(previous)
              next.delete('contract')
              return next
            }, { replace: true })
          }
        }}
        footer={null}
        width={700}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
      >
        {detailQuery.isLoading && <div>读取中…</div>}
        {detailQuery.isError && <Button onClick={() => void detailQuery.refetch()}>重新读取合同详情</Button>}
        {detail && (
          <div style={{ display: 'grid', gap: 16 }}>
            {detailStage && <div className="workflow-next">
              <strong>下一步</strong>
              <p className="workflow-guide">{detailStage.hint}</p>
              {canManage && detailStage.action === 'start' &&
                <Button onClick={() => openOaStart(detail)}>发起天初 OA 审批</Button>}
              {canManage && detailStage.action === 'sign' &&
                <Button onClick={() => openSignModal(detail)}>登记回签</Button>}
              {canManage && detailStage.action === 'basis' && <Button onClick={() => {
                basisRef.current?.scrollIntoView({ block: 'start' })
                basisRef.current?.focus({ preventScroll: true })
              }}>去补业务依据</Button>}
            </div>}
            <div style={DETAIL_SECTION}>
              <DetailHeading tone="blue" icon={<IconFile size="small" />}>基础信息</DetailHeading>
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>客户</span>
                <span style={DETAIL_ROW_VALUE}>
                  {detail.header_snapshot?.customer_name ?? detail.customer_name ?? '—'}
                </span>
              </div>
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>合同来源</span>
                <span style={DETAIL_ROW_VALUE}>{detail.contract_origin_label || '未标注'}</span>
              </div>
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>依据</span>
                <span style={DETAIL_ROW_VALUE}>
                  {(detail.quote_version_no || detail.header_snapshot?.order_no) ? (
                    <>
                      {detail.quote_version_no
                        ? `${detail.header_snapshot?.quote_no ?? '报价'} V${detail.quote_version_no}`
                        : `订单 ${detail.header_snapshot?.order_no}`}
                      {detail.effective_date ? ` · 生效日 ${detail.effective_date}` : ''}
                      {detail.expiry_date ? ` · 到期日 ${detail.expiry_date}` : ''}
                    </>
                  ) : (
                    <span className="ds-chip tone-red">未绑定 · 往下翻到「业务依据」补一张</span>
                  )}
                </span>
              </div>
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>抬头</span>
                <span style={DETAIL_ROW_VALUE}>
                  {detail.header_snapshot?.company_name || '（未设置公司抬头）'}
                  <span style={{ display: 'block', fontSize: 12, color: 'var(--crm-text-3)' }}>
                    建档时固定；公司或客户后来改名，不影响已下载的文件
                  </span>
                </span>
              </div>
            </div>
            {/* 关系链区块 2026-12-08 主人明确"不需要这个"，整段移除。
                后端 parent_doc_no / amendments 数据仍在（补充协议、续签的派生关系
                照常入库），只是详情页不再展示这一栏。要恢复时把这段 JSX 加回来即可。 */}
            <div style={DETAIL_SECTION}>
              <DetailHeading tone="green" icon={<IconEdit size="small" />}>签署</DetailHeading>
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>
                  <span className="crm-help-label">
                    签署原件
                    <HelpTip forLabel="签署原件" text="请上传客户盖章后的回签件，未签署的原稿不可替代" />
                  </span>
                </span>
                <div style={{ display: 'grid', gap: 6 }}>
                  {signedFiles.length === 0 ? (
                    detail.status === 'signed' ? (
                      <span style={{ color: 'var(--crm-danger, #d45)', fontSize: 12 }}>
                        没有找到签署原件：登记时挂上的文件可能已被删除或解绑。不能拿未签原稿当签署件用，请向经手人确认原件去向
                      </span>
                    ) : (
                      <span className="ds-chip tone-orange">尚未签署</span>
                    )
                  ) : (
                    signedFiles.map((row) => (
                      <div key={row.file_id} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        {can('file:view') ? (
                          <button type="button" className="crm-text-action" onClick={() => void showDownloadResult(downloadFile(row.file_id, row.file_name))}>{row.file_name}</button>
                        ) : (
                          <span>{row.file_name}</span>
                        )}
                        <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                          {Math.max(1, Math.round(row.size / 1024))} KB
                          {row.attached_at ? ` · 登记于 ${formatBeijingDate(row.attached_at)}` : ''}
                        </span>
                      </div>
                    ))
                  )}
                </div>
              </div>

              {/* 视频和签署原件是一件事的两面（文件 + 录像），占同一张「签署」里的两行；
                  空态不画容器，只留一行灰字 + 右侧按钮，免得空盒子抢视觉。 */}
              <div style={DETAIL_ROW}>
                <span style={DETAIL_ROW_LABEL}>
                  <span className="crm-help-label">
                    签署视频
                    <HelpTip
                      forLabel="签署视频"
                      text="视频上传后自动登记，单个文件不超过 500 MB。历史共享路径请复制到文件资源管理器打开"
                    />
                  </span>
                </span>
                <div style={{ display: 'grid', gap: 8, minWidth: 0 }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
                    <span style={{ fontSize: 13, color: mediaLinks.length ? 'var(--crm-text-2)' : 'var(--crm-text-3)' }}>
                      {mediaLinks.length ? `已登记 ${mediaLinks.length} 条录像` : '暂无签约录像'}
                    </span>
                    {canManage && (
                      <>
                        <button type="button" className="cvm-upload" disabled={videoUploading} onClick={() => videoInput.current?.click()}>
                          <IconUpload size="small" />
                          {videoUploading ? '上传中…' : '上传视频'}
                        </button>
                        <input
                          ref={videoInput}
                          type="file"
                          accept="video/mp4,video/quicktime,video/webm,.mp4,.mov,.webm"
                          style={{ display: 'none' }}
                          onChange={(e) => {
                            const file = e.target.files?.[0]
                            if (file) void uploadVideo(file)
                          }}
                        />
                      </>
                    )}
                  </div>
                  {mediaLinks.length > 0 && (
                    <div className="cvm-list">
                      {mediaLinks.map((row) => (
                        <div key={row.id} className="cvm-item">
                          <span className="cvm-icon" aria-hidden="true"><IconVideo /></span>
                          <div className="cvm-main">
                            <div className="cvm-title" title={row.title}>{row.title}</div>
                            {row.note && <div className="cvm-note">{row.note}</div>}
                          </div>
                          {row.is_share_path ? (
                            <button type="button" className="cvm-act" onClick={() => void copyMediaPath(row.url)}>
                              复制路径
                            </button>
                          ) : (
                            <button type="button" className="cvm-act cvm-act-play" onClick={() => openMedia(row.url)}>
                              <IconPlay size="small" />播放
                            </button>
                          )}
                          {canManage && (
                            <button
                              type="button"
                              className="cvm-del"
                              title="删除这条登记"
                              onClick={() => void removeMediaLink(row.id)}
                            >
                              删除
                            </button>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
            {canManage && detail.status === 'draft' && detail.original_file_id && detail.doc_type !== 'monthly'
              && !detail.order_id && !detail.quote_id &&
              <div ref={basisRef} tabIndex={-1} style={DETAIL_SECTION}>
                <DetailHeading tone="purple" icon={<IconLink size="small" />}>业务依据</DetailHeading>
                <ContractBasis doc={detail} />
              </div>}
            {(approvalSnapshot || detail.dingtalk_oa_row) && (
              <div style={DETAIL_SECTION}>
                <DetailHeading tone="teal" icon={<IconSend size="small" />}>{oaLabel} 合同审批</DetailHeading>
                {/* 5 秒那次只能读 CRM 里存着的快照 —— OA 那边批了，CRM 不动它也永远是 pending。
                    这里挂 AutoOaSync：打开详情先对一次 OA，仍在审批中时每 10 秒对一次，
                    拿到"已通过"就立刻回写并刷新本页，用户不必自己去点"立即同步"。
                    只在 self_oa + pending 时启用，权限沿用页面的 canManage。 */}
                <AutoOaSync
                  enabled={canManage}
                  row={detail.dingtalk_oa_row}
                  invalidateKeys={[['contract-detail', detail.id], ['contract-documents']]}
                />
                {canManage && detail.dingtalk_oa_row?.provider === 'self_oa' && detail.dingtalk_oa_row.instance_id && <SyncOaButton oaId={detail.dingtalk_oa_row.id} invalidateKeys={[[ 'contract-detail',detail.id ],['contract-documents']]}/>}
                <div style={DETAIL_VALUE}>
                  {detail.dingtalk_oa_row?.status_label || '审批进度'}
                  {approvalSnapshot?.synced_at
                    ? ` · 最近同步 ${formatBeijingTime(approvalSnapshot.synced_at)}`
                    : ''}
                </div>
                {approvalProvider !== 'self_oa' && approvalSnapshot?.result && <ApprovalHistory result={approvalSnapshot.result} />}
                {approvalProvider === 'self_oa' && (oaHistory.length > 0 ? (
                  <ul className="contract-oa-history" aria-label="天初 OA 审批记录">
                    {oaHistory.map((entry, index) => (
                      <li key={index}>
                        <div className="contract-oa-history-heading">
                          <strong>{entry.person} · {entry.node}</strong>
                          <span>{entry.status}{entry.time ? ` · ${formatApprovalEventTime(entry.time)}` : ''}</span>
                        </div>
                        {entry.remark && <p>{entry.remark}</p>}
                      </li>
                    ))}
                  </ul>
                ) : (detail.dingtalk_oa_row?.status ?? approvalSnapshot?.status) === 'rejected' && (
                  <p className="workflow-guide">处理意见待同步，可在天初 OA 查看</p>
                ))}
              </div>
            )}
          </div>
        )}
      </Modal>
    </div>
  )
}
