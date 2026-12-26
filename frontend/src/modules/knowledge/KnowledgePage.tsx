import { beginInquiryTask, clearInquiryTask, submittingInquiry, useInquiryTask } from './inquiryTask'
import InquiryContacts from './InquiryContacts'
import { inquiryContacts, oaContact, contactChoice, phoneKey } from './inquiry-contacts'
import InquiryOaDiscussion from './InquiryOaDiscussion'
import InquiryPictures from './InquiryPictures'
import './inquiry-editor.css'
import { CodeButton } from '../product/ProductCode'
import { ApiError } from '../../shared/api/client'
import AutoOaSync from '../../shared/components/AutoOaSync'
import ApplicantIdentity from '../../shared/components/ApplicantIdentity'
import { formatBeijingDate, formatBeijingTime } from '../../shared/beijing-time'
import { useEffect, useRef, useState, type ComponentProps, type ReactNode } from 'react'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Dropdown,
  Tabs,
  DatePicker,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  TextArea,
  Toast,
  Upload,
} from '@douyinfe/semi-ui'

import type { FileItem } from '@douyinfe/semi-ui/lib/es/upload/interface'
import { listBusinessFiles, uploadFile } from '../../shared/api/file'
import { formatApprovalTime } from './approval-progress'
import InquiryTimeline from './InquiryTimeline'
import AttachmentPanel from '../common/AttachmentPanel'
import InquirySampleModal from '../sample/InquirySampleModal'
import { inquiryPieceInput, optionalInquiryPieces, parseOptionalDecimal } from '../../shared/number-input'
import { usePermissions } from '../../shared/hooks/permissions'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import type { TagTone } from '../../shared/types'
import { emptyText } from '../../shared/hooks/emptyText'
import {
  createCustomInquiry,
  customInquiryStatusSummary,
  deleteCustomInquiry,
  listCustomInquiries,
  updateCustomInquiry,
  customInquiryHistory,
  reviseCustomInquiry,
  type CustomInquiryPayload,
  factoryPrices,
  type CustomInquiryRow,
} from '../../shared/api/inquiry'
import { getCustomer, listContacts, listCustomers } from '../../shared/api/customer'
import {
  listInquiryApprovals,
  getInquirySubmissionOptions,
  resolveOaInstance,
  withdrawOaInstance,
  startInquiryApproval,
  type OaApprovalInstance,
} from '../../shared/api/dingtalk'
import { newRequestKey } from '../../shared/api/requestKey'
import FactoryPriceDialog from './FactoryPriceDialog'
import FormLabel from '../../shared/components/FormLabel'
import OaFormSnapshot from '../../shared/components/OaFormSnapshot'
import SyncOaButton from '../../shared/components/SyncOaButton'

import RecordSearchSelect from '../../shared/components/RecordSearchSelect'

type TagColor = ComponentProps<typeof Tag>['color']
const STATUS_TONE: Record<string, TagColor> = {
  draft: 'grey', pending: 'blue', rejected: 'red', pricing: 'orange',
  ready: 'indigo', unsent: 'orange', quoted: 'green', archived: 'grey', check: 'amber', history: 'grey',
}

interface InquiryForm {
  title: string
  description: string
  requested_delivery_date: string
  customer_id?: number | null
  quantity: string
  target_price: string
  remark: string
  status?: string
}

const EMPTY_FORM: InquiryForm = {
  title: '',
  description: '',
  requested_delivery_date: '',
  customer_id: undefined,
  quantity: '',
  target_price: '',
  remark: '',
}

/** 定制需求（文档 §3.3「产品知识库」三态里的定制询价那一类）：客户问了但没有标准产品的需求沉淀。
 *  标签此前叫「知识库」，与文档里的伞概念重名，2026-10-06 统一改成「定制需求」。 */
export default function KnowledgePage() {
  /* 1024 宽内容区约 700px，定制询价表八列合计 1103px，「记录人 / 记录时间 /
     操作 / 状态」整块被裁到卡片外、底部常驻横向滚动条。窄屏切紧凑档：
     数量与目标价并一列两行，记录时间并进记录人第二行。 */
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const archived = searchParams.get('tab') === 'history'
  const rawInquiryId = Number(searchParams.get('inquiry_id'))
  const inquiryFilter = Number.isSafeInteger(rawInquiryId) && rawInquiryId > 0 ? rawInquiryId : undefined
  const { can } = usePermissions()
  const canManage = can('quote:manage')
  const [moreTargetId, setMoreTargetId] = useState<number | null>(null)
  const [photoTarget, setPhotoTarget] = useState<CustomInquiryRow | null>(null)
  const [submitTarget, setSubmitTarget] = useState<CustomInquiryRow | null>(null)
  const [contactSelections, setContactSelections] = useState<Record<number, string>>({})
  const [submitAttachments, setSubmitAttachments] = useState<number[]>([])
  const [submitFields, setSubmitFields] = useState<Record<string, string>>({})
  const [submitResubmit, setSubmitResubmit] = useState(false)
  const [submitQuoteOwner, setSubmitQuoteOwner] = useState<string | undefined>()
  const [sampleSourceId, setSampleSourceId] = useState<number | null>(null)
  const [statusFilter, setStatusFilter] = useState<string | undefined>()
  // 深链（第五批 §6.2(6)）：`?keyword=需求编号` 直接从别处跳进来就能筛出那一条。
  // 用 keyword 而不是新增一个参数：列表本来就有编号检索，共用同一套逻辑，
  // 少一个"只在深链时才生效"的分支。
  const [keywordInput, setKeywordInput] = useState(() => searchParams.get('keyword') ?? '')
  const [keyword, setKeyword] = useState(() => searchParams.get('keyword') ?? '')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const searchInquiries = () => {
    setKeyword(keywordInput.trim())
    setPage(1)
  }
  /* 输入即查（2026-12-08 主人）：输入停 300ms 自动提交，不用回车或点查询 */
  const debouncedKeyword = useDebouncedValue(keywordInput)
  useEffect(() => {
    setKeyword(debouncedKeyword.trim())
    setPage(1)
  }, [debouncedKeyword])
  const resetInquiryFilters = (includeScope = false) => {
    setKeywordInput('')
    setKeyword('')
    setStatusFilter(undefined)
    setPage(1)
    setSearchParams((params) => {
      const next = new URLSearchParams(params)
      next.delete('keyword')
      if (includeScope) {
        next.delete('inquiry_id')
        next.delete('opportunity_id')
      }
      return next
    }, { replace: true })
  }
  const [editVisible, setEditVisible] = useState(() => canManage && searchParams.get('new') === '1')
  const [editing, setEditing] = useState<CustomInquiryRow | null>(null)
  const [form, setForm] = useState<InquiryForm>(() => {
    const customerId = Number(searchParams.get('customer_id'))
    return editVisible && Number.isSafeInteger(customerId) && customerId > 0
      ? { ...EMPTY_FORM, customer_id: customerId }
      : EMPTY_FORM
  })
  const [pendingPhotos, setPendingPhotos] = useState<File[]>([])
  const [issues, setIssues] = useState<Record<string, string>>({})
  const [customerName, setCustomerName] = useState('')
  const [pendingAttachments, setPendingAttachments] = useState<FileItem[]>([])
  const uploadedPhotos = useRef(0)
  const busy = useInquiryTask(s => s.task?.state === 'running')
  const editorSession = useRef(0)
  useEffect(() => () => { editorSession.current++ }, [])
  function canOpenEditor() {
    if (submittingInquiry()) {
      Toast.info('询价正在提交，请在后台任务中查看进度')
      return false
    }
    editorSession.current++
    return true
  }
  const savedInquiry = useRef<CustomInquiryRow | null>(null)
  const [revising, setRevising] = useState(false)
  const [revisionNote, setRevisionNote] = useState('')
  const [excludedImages, setExcludedImages] = useState<number[]>([])
  const [historyTarget, setHistoryTarget] = useState<CustomInquiryRow | null>(null)
  // 天初 OA 审批记录：查看历次提交；"结果不明"的单子在这里转人工处理
  const [expandedApproval, setExpandedApproval] = useState<number | null>(null)
  const [approvalTarget, setApprovalTarget] = useState<CustomInquiryRow | null>(null)
  const [adoptTarget, setAdoptTarget] = useState<OaApprovalInstance | null>(null)
  const [adoptInstanceId, setAdoptInstanceId] = useState('')
  /** 当前这次人工核定的请求键：打开对话框时生成，成功后清掉（重试复用同一个） */
  const resolveKeyRef = useRef<string | null>(null)
  const [priceTarget, setPriceTarget] = useState<CustomInquiryRow | null>(null)

  const historyQuery = useQuery({
    queryKey: ['inquiry-history', historyTarget?.id],
    queryFn: () => customInquiryHistory(historyTarget!.id),
    enabled: Boolean(historyTarget),
  })
  const approvalsQuery = useQuery({
    queryKey: ['inquiry-approvals', approvalTarget?.id],
    queryFn: () => listInquiryApprovals(approvalTarget!.id),
    enabled: Boolean(approvalTarget),
    refetchInterval: 5000,
    refetchOnWindowFocus: true,
  })
  const resolveMutation = useMutation({
    mutationFn: ({
      oaId,
      action,
      instanceId,
      requestKey,
    }: {
      oaId: number
      action: 'adopt' | 'resend' | 'abandon'
      instanceId?: string
      requestKey?: string
    }) =>
      resolveOaInstance(oaId, {
        action,
        instance_id: instanceId,
        note: action === 'abandon' ? '人工核对确认天初 OA 未建单，作废本轮' : undefined,
        // 同一次核定带同一个请求键：重试只生效一次并回放同一份结果。
        // 换新键等于告诉后端"这是一次新的核定"（就会再打一次天初 OA）
        request_key: requestKey,
      }),
    onSuccess: (row) => {
      Toast.success(`已处理：${row.status_label}`)
      setAdoptTarget(null)
      setAdoptInstanceId('')
      resolveKeyRef.current = null
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['inquiry-approvals'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const approvalRows = approvalsQuery.data ?? []
  // 只有**最新一轮**才谈得上重提/重试：旧轮次即使状态允许，服务端也会按最新一轮拒绝
  const latestApprovalRound = approvalRows.reduce(
    (max, row) => Math.max(max, row.submit_round ?? 1),
    0,
  )

  const summaryQuery = useQuery({
    queryKey: ['custom-inquiry-summary'],
    queryFn: () => customInquiryStatusSummary(),
  })
  // Direct links can target a record in either list.
  const scopedLink = !searchParams.has('tab') && (inquiryFilter || (keyword && keyword === searchParams.get('keyword')))
  const query = useQuery({
    queryKey: ['custom-inquiries', { archived, scopedLink, statusFilter, keyword, page, pageSize, inquiryFilter }],
    refetchInterval: 15000,
    queryFn: () =>
      listCustomInquiries({ archived: scopedLink ? undefined : archived, stage: archived ? undefined : statusFilter, keyword, page, page_size: pageSize,
        inquiry_id: inquiryFilter }),
  })
  useEffect(() => {
    if (query.data && page > 1 && (page - 1) * pageSize >= query.data.total)
      setPage(Math.max(1, Math.ceil(query.data.total / pageSize)))
  }, [query.data, page, pageSize])
  useEffect(() => {
    if (scopedLink && query.data?.items.length && query.data.items.every(row => row.status === 'archived')) {
      const next = new URLSearchParams(searchParams)
      next.set('tab', 'history')
      setSearchParams(next, {replace: true})
    }
  }, [scopedLink, query.data, searchParams, setSearchParams])
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['inquiry-review-list'] })
    void queryClient.invalidateQueries({ queryKey: ['custom-inquiries'] })
    void queryClient.invalidateQueries({ queryKey: ['custom-inquiry-summary'] })
    void queryClient.invalidateQueries({ queryKey: ['inquiry-history'] })
  }

  type Job = ReturnType<typeof beginInquiryTask>
  const submissionFeedback = (job: Job, result: Awaited<ReturnType<Job['submit']>>) => {
    if (!job.active()) return
    if (!result) return job.update('提交结果待核对，请查看审批记录，避免重复提交。', 'warning')
    if (['skipped', 'not_sent', 'failed'].includes(result.status))
      throw new Error(result.error || result.status_label || '提交失败，请核对询价信息')
    if (result.instance_id && ['pending', 'approved'].includes(result.status)) {
      const message = result.status === 'approved' ? '天初 OA 审批已通过' : '已提交至天初 OA'
      if (result.contact_save_status === 'saved') {
        const added = result.contacts_added || 0
        job.update(message + (added ? '，客户档案已新增 ' + added + ' 位联系人' : '，已有联系人未重复添加'), 'success')
        for (const key of ['contacts', 'customer', 'inquiry-customer-contacts'])
          void queryClient.invalidateQueries({queryKey:[key, customerId]})
      } else if (toAdd.length) {
        job.update(message + '，请在客户档案核对联系人，无需重复提交审批', 'warning')
      } else job.update(message, 'success')
    } else job.update('询价已保存，提交结果待核对。请查看审批记录，避免重复提交。', 'warning')
  }
  const background = (title: string, run: (job: Job) => Promise<void>, restore: () => void) => {
    const session = editorSession.current
    const job = beginInquiryTask(title)
    void run(job).catch((error: Error) => {
      job.update(error.message || '提交失败，请核对询价资料', 'warning', () => {
        if (session !== editorSession.current) {
          Toast.info('请在定制需求列表中打开原询价，核对后再提交')
          return
        }
        clearInquiryTask()
        restore()
      })
    }).finally(() => {
      if (!job.active()) return
      refresh()
      void queryClient.invalidateQueries({queryKey:['inquiry-approvals']})
    })
  }
  const saveInquiry = async (payload: CustomInquiryPayload, job?: Job) => {
      uploadedPhotos.current = 0
      const existing = revising ? null : editing ?? savedInquiry.current
      const attachmentIds = existing && submissionFiles.isSuccess
        ? submitAttachments.filter(id => submissionFiles.data.some(file => file.id === id))
        : submitAttachments
      const draft = {
        fields: nativeFields ? {
          ...submitFields,
          business_reporter: editableValue('business_reporter'),
          business_department: editableValue('business_department'),
          ...(hasCustomerField && contactText && !loadingContacts ? { customer_contact: contactText } : {}),
        } : submitFields,
        quote_owner_user_id: selectedAllowedQuoteOwner ?? submitQuoteOwner ?? null,
        attachment_file_ids: attachmentIds,
      }
      const data = { ...payload, oa_draft: draft }
      let row = revising && editing ? await reviseCustomInquiry(editing.id, {
        title: payload.title, description: payload.description, quantity: payload.quantity,
        revision_note: revisionNote.trim() || null,
        expected_updated_at: editing.updated_at ?? editing.created_at,
        retained_image_ids: storedImages.map(file => file.id),
        oa_draft: draft,
      }) : existing ? await updateCustomInquiry(existing.id, {
        ...data,
        expected_updated_at: existing.updated_at ?? existing.created_at,
      }) : await createCustomInquiry(data)
      // 创建成功即记住真实 ID；照片失败后重试只能更新这条需求，不能再创建一条。
      savedInquiry.current = row
      for (const photo of pendingPhotos) {
        job?.stage(`正在上传产品图案 ${uploadedPhotos.current + 1}/${pendingPhotos.length}`)
        try {
          await uploadFile(photo, { businessType: 'inquiry', businessId: row.id })
        } catch (error) {
          throw new Error(`询价已保存，照片尚未全部上传：${error instanceof Error ? error.message : '上传失败'}。请核对后重试`)
        }
        uploadedPhotos.current++
      }
      const ids = [...attachmentIds]
      for (const [index, file] of pendingAttachments.entries()) {
        job?.stage(`正在上传附件 ${index + 1}/${pendingAttachments.length}`)
        if (!file.fileInstance) throw new Error('附件内容已失效，请重新选择')
        const uploaded = await uploadFile(file.fileInstance, { businessType: 'inquiry', businessId: row.id, category: 'oa_attachment' }).catch((error: Error) => {
          throw new Error(`草稿已保存，附件「${file.name}」上传失败：${error.message}。未发起审批，请核对后重试`)
        })
        ids.push(uploaded.id)
        setSubmitAttachments([...ids])
        setPendingAttachments((current) => current.filter((item) => item.uid !== file.uid))
        void queryClient.invalidateQueries({ queryKey: ['business-files', 'inquiry', row.id] })
      }
      if (ids.length !== draft.attachment_file_ids.length) {
        job?.stage('正在保存附件信息')
        row = await updateCustomInquiry(row.id, {
          oa_draft: { ...draft, attachment_file_ids: ids },
          expected_updated_at: row.updated_at ?? row.created_at,
        })
        savedInquiry.current = row
      }
      if (job) {
        const resubmit = ['withdrawn','rejected'].includes(existing?.oa_review_status || '')
        const result = await job.submit(row.id, () => startInquiryApproval(row.id, resubmit, draft.quote_owner_user_id || undefined,
          approvalFields(row), submissionOptions.data?.fields.some(f=>f.id==="attachments") ? ids : [], submissionOptions.data?.expected_template_version, toAdd), resubmit)
        submissionFeedback(job, result)
      }
      return row
  }
  const recoverSave = () => {
      const saved = savedInquiry.current
      if (saved) {
        const uploaded = uploadedPhotos.current
        setPendingPhotos(files => files.slice(uploaded))
        setEditing({...saved, oa_review_status: revising ? undefined : editing?.oa_review_status})
        setForm(current => ({...current, status: saved.status}))
        setRevising(false)
        setExcludedImages([])
        void queryClient.invalidateQueries({queryKey:['business-files','inquiry',saved.id]})
      }
      refresh()
      void queryClient.invalidateQueries({queryKey:['inquiry-oa-submission']})
  }
  const saveMutation = useMutation({
    mutationFn: (payload: CustomInquiryPayload) => saveInquiry(payload),
    onSuccess: row => {
      void queryClient.invalidateQueries({queryKey:['business-files','inquiry',row.id]})
      Toast.success('草稿已保存')
      setEditVisible(false)
      savedInquiry.current = null
      refresh()
    },
    onError: (error: Error) => {
      recoverSave()
      Toast.error(error.message)
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (id: number) => deleteCustomInquiry(id),
    onSuccess: () => {
      Toast.success('询价已移入回收站')
      void queryClient.invalidateQueries({ queryKey: ['recycle', 'inquiries'] })
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const openCreate = () => {
    if (!canOpenEditor()) return
    setRevising(false)
    setExcludedImages([])
    setIssues({})
    setCustomerName('')
    saveMutation.reset()
    savedInquiry.current = null
    setPendingPhotos([])
    setPendingAttachments([])
    setContactSelections({})
    setSubmitFields({})
    setSubmitQuoteOwner(undefined)
    setSubmitAttachments([])
    setEditing(null)
    setForm(EMPTY_FORM)
    setEditVisible(true)
  }

  useEffect(() => {
    if (searchParams.get('new') !== '1') return
    setSearchParams((params) => {
      const next = new URLSearchParams(params)
      next.delete('new')
      next.delete('customer_id')
      return next
    }, { replace: true })
  }, [searchParams, setSearchParams])

  const openRevise = (row: CustomInquiryRow) => openEdit(row, true)

  const openEdit = (row: CustomInquiryRow, revision = false) => {
    if (!canOpenEditor()) return
    setRevising(revision)
    setRevisionNote('')
    setExcludedImages([])
    setIssues({})
    setCustomerName('')
    saveMutation.reset()
    savedInquiry.current = null
    setPendingPhotos([])
    setPendingAttachments([])
    setContactSelections({})
    setSubmitFields(row.extra?.oa_draft?.fields ?? {})
    setSubmitQuoteOwner(row.extra?.oa_draft?.quote_owner_user_id ?? undefined)
    setSubmitAttachments(row.extra?.oa_draft?.attachment_file_ids ?? [])
    setEditing(row)
    setForm({
      title: row.title,
      description: row.description ?? '',
      requested_delivery_date: row.requested_delivery_date ?? '',
      customer_id: row.customer_id ?? undefined,
      quantity: inquiryPieceInput(row.quantity_exact ?? row.quantity),
      target_price: String(row.target_price_exact ?? row.target_price ?? ''),
      remark: row.remark ?? '',
      status: row.status,
    })
    setEditVisible(true)
  }

  const changeStatus = (row: CustomInquiryRow, status: string) => {
    updateCustomInquiry(row.id, { status })
      .then(() => {
        Toast.success('已移至「已归档需求」')
        refresh()
      })
      .catch((error: Error) => Toast.error(error.message))
  }

  const submissionOptions = useQuery({
    queryKey: ['inquiry-oa-submission', submitTarget?.id ?? editing?.id ?? 'new', editVisible, Boolean(submitTarget)],
    queryFn: () => getInquirySubmissionOptions(submitTarget?.id ?? editing?.id),
    enabled: canManage,
  })
  const requestedQuoteOwner = submitQuoteOwner ?? submissionOptions.data?.selected_quote_owner
  const selectedAllowedQuoteOwner = submissionOptions.data?.quote_owners?.some((person) => person.user_id === requestedQuoteOwner)
    ? requestedQuoteOwner ?? undefined
    : undefined
  // OA 模板里 CRM 本来就有的资料（客户名称/联系人/电话、产品名称或编号、备注）直接带入，
  // 只补空白格：已保存的草稿和用户手填的值优先，不被覆盖。
  useEffect(() => {
    const prefill = submissionOptions.data?.prefill_fields
    if (!prefill || !submitTarget) return
    setSubmitFields((current) => {
      const missing = Object.entries(prefill).filter(([key, value]) => key !== 'product_reference' && key !== 'customer_contact' && value && !current[key]?.trim())
      return missing.length ? { ...current, ...Object.fromEntries(missing) } : current
    })
  }, [submissionOptions.data, submitTarget])
  const submissionFiles = useQuery({
    queryKey: ['business-files', submissionOptions.data?.file_business_type || 'inquiry', submitTarget?.id ?? editing?.id],
    queryFn: () => listBusinessFiles(submissionOptions.data?.file_business_type || 'inquiry', (submitTarget?.id ?? editing?.id)!),
    enabled: Boolean(submitTarget || (editVisible && editing)) && can('file:view'),
  })
  const withdrawMutation = useMutation({
    mutationFn: (oaId: number) => withdrawOaInstance(oaId),
    onSuccess: () => {
      Toast.success('已撤回天初 OA 审批')
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['inquiry-approvals'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const startApproval = (row: CustomInquiryRow, resubmit = false) => {
    if (!canOpenEditor()) return
    if (row.crm_review) return setApprovalTarget(row)
    if (!row.has_inquiry_approval) return openEdit(row)
    if (!resubmit && (!row.customer_id || !row.description?.trim() || !row.quantity)) {
      openEdit(row)
      return
    }
    setRevising(false)
    setSubmitResubmit(resubmit)
    setContactSelections({})
    setSubmitFields(row.extra?.oa_draft?.fields ?? {})
    setSubmitAttachments(row.extra?.oa_draft?.attachment_file_ids ?? [])
    setSubmitQuoteOwner(row.extra?.oa_draft?.quote_owner_user_id ?? undefined)
    setSubmitTarget(row)
  }

  const registerPrice = (row: CustomInquiryRow) => {
    if (!row.oa_price_approved) {
      if (row.has_inquiry_approval === false) return startApproval(row)
      return setApprovalTarget(row)
    }
    setPriceTarget(row)
  }
  const canResubmit = (row: CustomInquiryRow) =>
    canManage && row.status !== 'archived' && !row.is_superseded && row.oa_review_status === 'rejected'

  const actionLabel = (row: CustomInquiryRow) => {
    if (canResubmit(row)) return '修改并重新提交'
    if (row.linked_quotes?.length) return row.progress === 'unsent' ? '继续报价' : '查看原报价'
    if (row.is_superseded) return '查看新版'
    if (row.status === 'archived') return '修订后报价'
    if (!row.oa_price_approved) return row.has_inquiry_approval === false ? '提交审批' : '查看审批'
    return factoryPrices(row).length ? '去报价' : '登记出厂价'
  }

  const openQuote = (row: CustomInquiryRow) => {
    if (canResubmit(row)) return openEdit(row)
    if (row.linked_quotes?.length) {
      navigate(`/quotes/${row.linked_quotes[0].id}`)
      return
    }
    if (row.is_deleted) return
    if (row.is_superseded) {
      setHistoryTarget(row)
      return
    }
    if (!can('quote:manage')) return
    if (row.status === 'archived') {
      openRevise(row)
      return
    }
    if (!row.oa_price_approved) {
      if (row.has_inquiry_approval === false) return startApproval(row)
      return setApprovalTarget(row)
    }
    if (!factoryPrices(row).length) return registerPrice(row)
    if (!row.customer_id) {
      Toast.warning('请先关联客户')
      openEdit(row)
      return
    }
    navigate(`/quotes?inquiry_id=${row.id}`)
  }

  const columns = [
    {
      title: '产品名称',
      dataIndex: 'title',
      /* 237 → 225：给「客户 / 状态 / 记录人」各让出几个像素，
         八列合计压在 1130 以内，桌面版不再冒出横向滚动条。 */
      width: compact ? 156 : 240,
      // 这一列原来不设宽，标题一长就把整表顶到 1320、横滑才能看到操作列。
      // 定宽 320，标题正文超过 14 字截断（悬停看全），编号仍然完整显示 ——
      // 编号是报价 / 打样明细回溯用的，一个字都不能少。
      render: (text: string, record: CustomInquiryRow) => (
        <div>
          {record.oa_review_status && <Tag>天初 OA · {({pending:'审批中',approved:'已通过',rejected:'已拒绝',withdrawn:'已撤回',submitting:'提交中'} as Record<string,string>)[record.oa_review_status] || '待核对'}</Tag>}
          {record.crm_review && <Tag>{record.crm_review.status==='pending'?'审批中':record.crm_review.status==='approved'?'已通过':'已拒绝'}</Tag>}
          {/* 编号从第一行挪到第二行（和说明并列）：
              原来编号 + 标题挤在一行，13 位的等宽编号占掉 90px，
              标题只剩 10 来字就被截。现在标题独占一整行。 */}
          <div
            style={{ fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
            title={text}
          >
            {text}
            {record.version && record.version > 1 && (
              <Tag size="small" style={{ marginLeft: 6 }}>{`v${record.version}`}</Tag>
            )}
          </div>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', display: 'flex', justifyContent: 'flex-start', gap: 8, marginTop: 2 }}>
            {record.inquiry_no && (
              <span style={{ fontFamily: 'monospace', flexShrink: 0 }}>{record.inquiry_no}</span>
            )}
            {record.revision_note && (
              <span title={record.revision_note} style={{ color: 'var(--crm-warning)', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                本次修改：{record.revision_note}
              </span>
            )}
            {record.description && (
              <span
                title={record.description}
                style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0 }}
              >
                {record.description}
              </span>
            )}
          </div>
        </div>
      ),
    },
    {
      title: '客户',
      dataIndex: 'customer_name',
      /* 190 → 202：客户名带「【全场景演示】」前缀时 190 差两三个字就被截，
         客户是这一页判断「给谁做的」，整列全是省略号等于没有客户列。
         窄屏同理：102 只剩「【全场景…」，实测六列合计 700、容器 740，
         还有 38px 余量，索性给到 140。 */
      width: compact ? 140 : 190,
      // 交给 Semi 按列宽省略（ellipsis）—— 不再按字数硬截。
      // 主人 2026-11-16：「还有这么多空间怎么还是省略呢」：宽屏下这一列
      // 会跟着拉宽，按字数截就永远只显示 13 个字。
      ellipsis: true,
      // 客户名带场景后缀能到 12 字（"宁波家电01厂【演示造数】"），
      // 这一列给不了 180 —— 整表要塞进 1130，一张卡片看全不许横向拖。
      // 超过 10 字截断，鼠标悬停看全称。
      render: (v: string | null) => v || '-',
    },
    ...(compact
      ? [{
          title: '数量 / 目标价',
          width: 74,
          className: 'cell-money',
          render: (_: unknown, record: CustomInquiryRow) => (
            <div style={{ display: 'grid', gap: 2, justifyItems: 'start' }}>
              <span>{record.quantity ?? '-'}</span>
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                {record.target_price != null ? `¥${record.target_price}` : '-'}
              </span>
            </div>
          ),
        }]
      : [
          {
            title: '数量',
            dataIndex: 'quantity',
            /* 60px 连「3,000」都放不下，被裁成「3,...」——六位数直接「500,0...」。
               96 才装得下「500,000」，八列合计 1184 仍在 1224 内容区内、不出横向滚动条。 */
            width: 96,
            render: (v: number | null) => (v == null ? '-' : v.toLocaleString()),
          },
          {
            title: '目标价',
            dataIndex: 'target_price',
            width: 84,
            className: 'cell-money',
            render: (v: number | null) => (v != null ? `¥${v}` : '-'),
          },
        ]),
    {
      title: '状态',
      dataIndex: 'progress',
      /* 90 放不下「● 已生成报价」四个字 + 圆点，一律截成「已生成报价…」——
         状态这一列被截，等于看不出这条需求走到哪一步。104 刚好。 */
      width: 128,
      render: (v: string, row: CustomInquiryRow) => (
        <div style={{ display: 'grid', gap: 5, justifyItems: 'start' }}>
        <StatusDot
          label={summaryQuery.data?.find(o => o.status === v)?.label ?? "—"}
          tone={(STATUS_TONE[v] ?? 'grey') as TagTone}
        />
        {!!row.sample_progress?.length && <span style={{ fontSize: 12, color: 'var(--crm-text-2)' }}
          title={row.sample_progress.join('、')}>
          打样 · {row.sample_progress[0]}{row.sample_progress.length > 1 ? ' 等' + row.sample_progress.length + '单' : ''}
        </span>}
        </div>
      ),
    },
    {
      title: compact ? '记录人 / 时间' : '记录人',
      dataIndex: 'creator_name',
      /* 96 放在「系统管理员」五个字上差两三个像素，
         结果这一列永远是「系统管理…」。108 才装得下。 */
      width: compact ? 96 : 100,
      render: (v: string | null, record: CustomInquiryRow) =>
        compact ? (
          <div style={{ display: 'grid', gap: 2, justifyItems: 'start' }}>
            <span style={{ fontSize: 12 }}>{v ?? '-'}</span>
            <span style={{ fontSize: 11, color: 'var(--crm-text-3)' }}>
              {formatBeijingDate(record.created_at)}
            </span>
          </div>
        ) : (
          v ?? '-'
        ),
    },
    ...(compact
      ? []
      : [{
          title: '记录时间',
          dataIndex: 'created_at',
          /* 102 时日期被截成 "2026-11-…" —— 这一列等于白给。118 刚好。 */
          width: 110,
          // 列表里精确到秒没有意义，反而把这一列撑到 160。
          // 只给日期，具体时分秒在详情里看。
          render: (v: string) => formatBeijingDate(v),
        }]),
    {
      title: '操作',
      width: compact ? 176 : 220,
      render: (_: unknown, record: CustomInquiryRow) => {
        // 次要动作收进「更多」下拉。原来 9~11 个操作全铺在这一格里，容器是
        // inline-flex 且 flex-wrap: nowrap —— 挤不下时每个链接被压扁成
        // 17px 宽、100px 高（"申请打样"四个字竖着一字一行，2026-10-06 实测）。
        // 只把最常用的留在外面，其余进下拉；容器补上 flex-wrap 兜底。
        const frozen = ['pending','approved','submitting','needs_review'].includes(record.oa_review_status || record.crm_review?.status || '')
        const moreActions: { key: string; label: string; onClick: () => void }[] = []
        if (can('sample:manage') && record.status !== 'archived') {
          moreActions.push({ key: 'sample', label: '申请打样', onClick: () => setSampleSourceId(record.id) })
        }
        if (!frozen && can('quote:manage')) moreActions.push({ key: 'photo', label: '上传照片', onClick: () => setPhotoTarget(record) })
    // 「上传照片」和「修订」原来铺在外面，六个动作一个格塞不下，换行成两排；
    // 它们都不是常用动作，收进「更多」，外边只留 编辑 / 转报价 / 删除。
        if (canManage) {
          if (!record.is_superseded && (!frozen || record.oa_price_approved)) moreActions.push({ key: 'revise', label: '修订询价', onClick: () => openRevise(record) })
          if (record.linked_quotes?.length && record.has_inquiry_approval === false && !record.is_superseded && record.status !== 'archived') moreActions.push({ key: 'oa-start', label: '提交询价审批', onClick: () => startApproval(record) })
        }
        // 历次审批 + "结果不明"的人工处理入口（认领/重发/作废）
        if (record.has_inquiry_approval !== false && (!canManage || actionLabel(record) !== '查看审批')) moreActions.push({ key: 'oa-log', label: '审批记录', onClick: () => setApprovalTarget(record) })
        if ((record.version ?? 1) > 1) {
          moreActions.push({ key: 'history', label: '历史', onClick: () => setHistoryTarget(record) })
        }
        if (canManage && (!frozen || record.oa_price_approved) && record.status !== 'archived' && !record.is_superseded) {
          moreActions.push({ key: 'archived', label: '归档', onClick: () => changeStatus(record, 'archived') })
        }
        // 在菜单末尾说明操作受限的原因。
        const moreMissing: string[] = []
        if (!can('sample:manage')) moreMissing.push('申请打样需具备「打样管理」权限')
        if (!((record.version ?? 1) > 1)) moreMissing.push('当前为初版，暂无历史版本')
        if (record.status === 'archived') moreMissing.push(`询价已归档`)
        if (record.source_insight_id != null && record.status !== 'archived') {
          moreMissing.push(record.is_superseded
            ? '请在最新版本中归档该询价'
            : '源自新品洞察的询价可通过归档结束处理')
        }
  return (
          <span
            style={{
              display: 'inline-flex',
              gap: compact ? 6 : 10,
              flexWrap: 'wrap',
              alignItems: 'center',
            }}
          >
            {canManage && <CodeButton inquiry={record.id} label="商品编码"/>}
            {canManage && !frozen && !canResubmit(record) && <button type="button" className="crm-text-action" onClick={() => openEdit(record)}>编辑</button>}
            {canManage && record.oa_price_approved && !record.is_superseded && record.status !== 'archived' && !record.linked_quotes?.length && factoryPrices(record).length > 0 && (
              <button type="button" className="crm-text-action" onClick={() => registerPrice(record)}>
                {factoryPrices(record).length === 1 ? '出厂价 ¥' + factoryPrices(record)[0].price : '出厂价 · ' + factoryPrices(record).length + ' 档'}
              </button>
            )}
            {(record.linked_quotes?.length || record.is_superseded || can('quote:manage')) ? (
              <button type="button" className="crm-text-action" onClick={() => openQuote(record)} title={actionLabel(record)}>
                {actionLabel(record)}
              </button>
            ) : null}
            {canManage && record.can_recycle && (!frozen || record.oa_price_approved) && !record.linked_quotes?.length && record.source_insight_id == null && <Popconfirm title="将此版本移入回收站？" content="可在回收站恢复，原审批记录将保留。" onConfirm={() => deleteMutation.mutate(record.id)}>
              <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>移入回收站</button>
            </Popconfirm>}
            <Dropdown
              trigger="click"
              position="bottomRight"
              visible={moreTargetId === record.id}
              onVisibleChange={(visible) => setMoreTargetId(visible ? record.id : null)}
              render={
                <Dropdown.Menu>
                  {moreActions.map((action) => (
                    <Dropdown.Item key={action.key} onClick={() => { setMoreTargetId(null); action.onClick() }}>
                      {action.label}
                    </Dropdown.Item>
                  ))}
                  {/* 缺项说明：故意**不套 Dropdown.Item、也不给 onClick** —— 它不是
                      一个能按的动作，只是一段灰字，免得用户点了以为要发生什么。
                      菜单里没有缺项时整段不出现。 */}
                  {moreMissing.length > 0 && (
                    <li
                      style={{
                        listStyle: 'none',
                        maxWidth: 240,
                        marginTop: 4,
                        padding: '6px 12px 4px',
                        borderTop: '1px solid var(--crm-outline)',
                        fontSize: 12,
                        lineHeight: 1.7,
                        whiteSpace: 'normal',
                        color: 'var(--crm-text-3)',
                      }}
                    >
                      {moreMissing.map((text) => (
                        <div key={text}>{text}</div>
                      ))}
                    </li>
                  )}
                </Dropdown.Menu>
              }
            >
              <button type="button" className="crm-text-action" title="更多操作">更多</button>
            </Dropdown>
          </span>
        )
      },
    },
  ]

  const nativeFields = submissionOptions.data?.template_fields
  const renderSubmissionFields = (target: CustomInquiryRow | null, only?: string) => <>
    {!only && submissionOptions.isPending && <div>正在读取审批信息</div>}
    {!only && submissionOptions.isError && <div style={{ color: 'var(--crm-error)' }}>审批信息加载失败，请重试或保存草稿</div>}
    {!only && submissionOptions.data?.message && <div style={{ color: 'var(--crm-text-3)' }}>{submissionOptions.data.message}</div>}
    {(!only || only === 'quoter') && submissionOptions.data?.quote_owner_required && <div>
      <FormLabel required>对接报价员</FormLabel>
      <Select style={{ width: '100%' }} placeholder={submissionOptions.data.quote_owners.length ? '请选择对接报价员' : '暂未获取 OA 报价员'}
        disabled={!submissionOptions.data.quote_owners.length || busy || saveMutation.isPending}
        value={selectedAllowedQuoteOwner}
        onChange={(value) => setSubmitQuoteOwner(value as string)}
        optionList={submissionOptions.data.quote_owners.map((item) => ({ value: item.user_id, label: item.name }))}
      />
    </div>}
    {submissionOptions.data?.fields.filter((field) => only
      ? field.id === only
      : field.id !== 'reply_date' || !editVisible).map((field) => <div key={field.id}>
      <FormLabel required={field.required}>{field.label}</FormLabel>
      {field.type === 'DDAttachment' ? (
        <section className="oa-form-upload">
          <p className="oa-form-hint">图纸、PDF、表格等补充资料，最多 10 个，每个不超过 20 MB</p>
          {editVisible ? <div>
            <Upload action="" uploadTrigger="custom" multiple fileList={pendingAttachments}
              disabled={saveMutation.isPending || !can('file:manage')} maxSize={20 * 1024}
              onSizeError={() => Toast.warning('单个附件不能超过20 MB')}
              onChange={({ fileList }) => setPendingAttachments(fileList)}>
              <Button disabled={saveMutation.isPending || !can('file:manage')}>＋ 选择附件</Button>
            </Upload>
            {!can('file:manage') && <p className="oa-form-hint">暂无上传权限，请联系管理员开通文件管理权限</p>}
          </div> : target && <AttachmentPanel businessType={submissionOptions.data!.file_business_type} businessId={target.id} unlinkOnly={(target.version ?? 1) > 1}
            category="oa_attachment" onlyCategory="oa_attachment" writePermission="quote:manage"
            compact hint="先上传文件，再选择本次随申请提交的附件" />}
          {editVisible && target && (submissionFiles.data ?? []).some(file => file.category === 'oa_attachment') && <div style={{ marginTop: 12 }}><AttachmentPanel businessType={submissionOptions.data!.file_business_type} businessId={target.id} unlinkOnly={(target.version ?? 1) > 1}
              category="oa_attachment" onlyCategory="oa_attachment" writePermission="quote:manage" readOnly={revising} compact showUpload={false} /></div>}
          {(submissionFiles.data ?? []).some(file => file.category === 'oa_attachment') && <div style={{ borderTop: '1px solid var(--crm-border)', paddingTop: 16 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, marginBottom: 9, fontSize: 13 }}>
              <span>本次随申请提交</span><span style={{ color: 'var(--crm-text-3)' }}>已选 {submitAttachments.length} / 10</span>
            </div>
            <Select multiple style={{ width: '100%' }} placeholder="选择已上传的附件" maxTagCount={2}
              value={submitAttachments} disabled={busy || saveMutation.isPending}
              optionList={(submissionFiles.data ?? []).filter(file => file.category === 'oa_attachment').map(file => ({ value: file.id, label: file.file_name }))}
              onChange={value => {
                const ids = value as number[]
                if (ids.length > 10) { Toast.warning('单次最多提交10个附件'); return }
                setSubmitAttachments(ids)
              }} />
          </div>}
          {submissionFiles.isError && <div style={{ color: 'var(--crm-error)', fontSize: 12 }}>附件列表读取失败，请重试</div>}
        </section>
      ) : field.type === 'DDSelectField' ? (
        <Select style={{ width: '100%' }} placeholder="请选择" disabled={busy || saveMutation.isPending}
          value={submitFields[field.id] || undefined}
          optionList={field.options.map((value) => ({ value, label: value }))}
          onChange={(value) => setSubmitFields((current) => ({ ...current, [field.id]: value as string }))} />
      ) : field.type === 'DDDateField' ? (
        <DatePicker type={nativeFields ? "date" : "dateTime"} format={nativeFields ? "yyyy-MM-dd" : "yyyy-MM-dd HH:mm"} style={{ width: '100%' }}
          disabled={busy || saveMutation.isPending} placeholder="请选择期望回复时间" showClear
          value={submitFields[field.id] || undefined}
          onChange={(_, value) => setSubmitFields((current) => ({ ...current, [field.id]: (value as string) || '' }))} />
      ) : nativeFields && !field.multiline ? (
        <Input value={submitFields[field.id] || ''} disabled={busy || saveMutation.isPending}
          placeholder={field.id === 'quote_scope' ? '请输入负责范围' : field.hint} onChange={(value) => setSubmitFields((current) => ({ ...current, [field.id]: value }))} />
      ) : (
        <TextArea value={submitFields[field.id] || ''} rows={2} disabled={busy || saveMutation.isPending}
          placeholder={field.hint || `填写${field.label}`}
          onChange={(value) => setSubmitFields((current) => ({ ...current, [field.id]: value }))} />
      )}
      {field.help_text && <small>{field.help_text}</small>}
      {field.id === 'customer_contact' && (
        <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-text-3)' }}>
          此处修改仅用于本次审批
        </div>
      )}
    </div>)}
  </>

  const customerId = submitTarget ? submitTarget.customer_id : form.customer_id
  const linkedCustomer = useQuery({
    queryKey: ['inquiry-customer-detail', customerId],
    queryFn: () => getCustomer(customerId!),
    enabled: editVisible && !!customerId && !customerName && editing?.customer_id !== customerId,
  })
  const linkedName = submitTarget ? submitTarget.customer_name : customerName ||
    (editing?.customer_id === customerId ? editing?.customer_name : linkedCustomer.data?.name)
  const hasCustomerField = nativeFields?.some(field => field.id === 'customer')
  const contacts = useQuery({
    queryKey: ['inquiry-customer-contacts', customerId],
    queryFn: () => listContacts(customerId!),
    enabled: (editVisible || !!submitTarget) && !!customerId && !!hasCustomerField,
  })
  const rows = [...(contacts.data ?? [])]
  const assigned = rows.find(c => c.id === (submitTarget ?? editing)?.contact_id)
  const selectedContacts = assigned ? [assigned] : rows.sort((a, b) =>
    Number(!!b.mobile) - Number(!!a.mobile) || Number(b.is_primary) - Number(a.is_primary) || a.id - b.id
  ).slice(0, 3)
  const customerLabel = linkedName?.trim() || ''
  const prefilledContact = (submitTarget || revising) && !selectedContacts.length
    ? submissionOptions.data?.prefill_fields?.customer_contact : undefined
  const contactRows = inquiryContacts(customerLabel, prefilledContact && !submitFields.customer_contact
    ? { customer_contact: prefilledContact } : submitFields, selectedContacts.map(c =>
    ({name: c.name || '', mobile: c.mobile || ''})))
  const contactKeys = contactRows.map(row => JSON.stringify([customerId, row.name, row.mobile]))
  const choices = contactRows.map((row, i) => {
    if (!can('customer:update')) return '暂无客户档案编辑权限'
    if (!contacts.isSuccess) return '暂无法核对客户档案'
    const reason = contactChoice(row, rows)
    if (reason) return reason
    return contactRows.slice(0, i).some(other => phoneKey(other.mobile) === phoneKey(row.mobile))
      ? '与上方联系电话重复' : ''
  })
  const selected = contactKeys.map((key, i) => !choices[i] && contactSelections[i] === key)
  const toAdd = hasCustomerField && customerId ? contactRows.filter((_, i) => selected[i])
    .map(row => ({name:row.name.trim(), mobile:row.mobile.trim()})) : []
  const contactText = customerLabel ? oaContact(customerLabel, contactRows) : ''
  const loadingContacts = hasCustomerField && !!customerId && contacts.isPending && !submitFields.customer_contact
  const photoLimit = Math.min(9, nativeFields?.find(field => field.id === 'reference_images')?.max_files ?? 9)
  const storedImages = (submissionFiles.data ?? []).filter(file => file.category !== 'oa_attachment' &&
    file.mime_type?.startsWith('image/') && (!revising || !excludedImages.includes(file.id)))
  const storedPhotos = storedImages.length
  const revisionLoading = revising && can('file:view') && (submissionFiles.isFetching || !submissionFiles.isSuccess)
  const photoCount = storedPhotos + pendingPhotos.length
  const identity = submissionOptions.data?.prefill
  const defaults: Record<string, string> = {
    business_reporter: identity?.applicant_name || '',
    business_department: identity?.department || '',
  }
  const editableValue = (key: string) => submitFields[key] ?? defaults[key]
  const editableField = (key: string, label: string, placeholder: string) => <div>
    <FormLabel required>{label}</FormLabel>
    <Input aria-label={label} placeholder={placeholder} value={editableValue(key)}
      disabled={saveMutation.isPending || busy}
      onChange={value => setSubmitFields(current => ({ ...current, [key]: value }))} />
  </div>
  const customerField = hasCustomerField && !!customerId && (
    loadingContacts ? <small className="inq-contact-loading" role="status">正在读取联系人…</small> :
    <InquiryContacts rows={contactRows} disabled={saveMutation.isPending || busy}
      choices={choices} selected={selected}
      toggle={(i, checked) => setContactSelections(current => ({...current, [i]:checked ? contactKeys[i] : ''}))}
      failed={contacts.isError} change={next => setSubmitFields(current => ({
        ...current, contact_rows: JSON.stringify(next), customer_contact: oaContact(customerLabel, next),
      }))} />
  )
  const reporterFields = <>
    {editableField('business_reporter', '提报人', '请输入提报人')}
    {editableField('business_department', '提报部门', '请输入提报部门')}
  </>
  const approvalFields = (row: CustomInquiryRow) => nativeFields ? {
    ...(hasCustomerField ? { customer_contact: contactText } : {}),
    special_note: submitFields.special_note,
    quote_scope: submitFields.quote_scope,
    provide_sample: submitFields.provide_sample,
    reply_date: submitFields.reply_date,
    business_reporter: editableValue('business_reporter').trim(),
    business_department: editableValue('business_department').trim(),
    ...(nativeFields.some(f=>f.id==='product_reference' && f.required) ? { product_reference: row.inquiry_no || row.title } : {}),
    ...(nativeFields.some(f=>f.id==='specification') ? { product_model: row.description?.trim() || '' } : {}),
  } : submitFields

  const missingApprovalField = () => hasCustomerField && !customerLabel ? { label: '关联客户' } : (nativeFields && [
    { id: 'business_reporter', label: '提报人' },
    { id: 'business_department', label: '提报部门' },
  ].find(field => !editableValue(field.id).trim())) || submissionOptions.data?.fields.find(field => {
    if (!field.required) return false
    if (nativeFields && ['product_reference', 'product_model', 'customer_contact'].includes(field.id)) return false
    return field.type === 'DDAttachment' ? !submitAttachments.length && !pendingAttachments.length : !submitFields[field.id]?.trim()
  })

  const approvalControls = (target: CustomInquiryRow | null) => <div className="inq-routing">
    {reporterFields}
    {renderSubmissionFields(target, 'quoter')}
    {submissionOptions.data?.fields.some(f=>f.id==='quote_scope' && f.required) && renderSubmissionFields(target, 'quote_scope')}
    {renderSubmissionFields(target, 'provide_sample')}
    {submissionOptions.data?.fields.filter(f => f.required && !['product_reference', 'product_model', 'customer_contact',
      'reply_date', 'quote_scope', 'provide_sample'].includes(f.id)).map(f =>
      <div key={f.id}>{renderSubmissionFields(target, f.id)}</div>)}
  </div>

  const supplements = (target: CustomInquiryRow | null) => {
    const fields = submissionOptions.data?.fields ?? []
    const ids = ['special_note', 'attachments'].filter(id => fields.some(field => field.id === id && !field.required))
    const oldFiles = !!submitAttachments.length && !fields.some(field => field.id === 'attachments')
    if (!ids.length && !oldFiles) return null
    return <section className="inq-approval">
      <h3>补充资料（选填）</h3>
      <div className="inq-supplements">
        {ids.map(id => <div key={id}>{renderSubmissionFields(target, id)}</div>)}
        {oldFiles && <div>原附件保留在 CRM，当前 OA 模板不支持普通附件</div>}
      </div>
    </section>
  }

  const saveForm = (submit: boolean) => {
    if (submittingInquiry() || saveMutation.isPending || revisionLoading) return
    const errors: Record<string, string> = {}
    if (submit && !form.customer_id) errors.customer = revising ? '原询价未关联客户，请保存新版草稿后编辑关联客户' : '请选择客户'
    if (submit && !submitFields.reply_date) errors.date = '请选择期望回复日期'
    if (!form.title.trim()) errors.title = '请输入产品名称'
    let quantity: string | null = null
    try {
      quantity = optionalInquiryPieces(form.quantity)
      if ((submit || (revising && editing?.quantity != null)) && !quantity) errors.quantity = '请输入数量'
    } catch {
      errors.quantity = '订购数量须为正整数，最多 13 位'
    }
    if (submit && !form.description.trim()) errors.description = '请填写产品材质与规格'
    if (submit && !photoCount) errors.photos = '请上传产品图案'
    if (photoCount > photoLimit) errors.photos = '产品图案最多上传 ' + photoLimit + ' 张'
    setIssues(errors)
    if (Object.keys(errors).length) {
      requestAnimationFrame(() => document.querySelector('.inq-invalid')?.scrollIntoView({ block: 'nearest' }))
      return
    }
    if (submitAttachments.length + pendingAttachments.length > 10) { Toast.warning('附件数量超过 10 个'); return }
    if (submit) {
      const options = submissionOptions.data
      if (!options?.configured || !options.enabled || !nativeFields) { Toast.warning('询价审批暂不可用，请先保存草稿'); return }
      if (options.quote_owner_required && !selectedAllowedQuoteOwner) { Toast.warning('请选择对接报价员'); return }
      if (loadingContacts) { Toast.warning('正在读取联系人，请稍后提交'); return }
      const missing = missingApprovalField()
      if (missing) { Toast.warning('请补充' + missing.label); return }
    }
    const targetPrice = parseOptionalDecimal(form.target_price)
    if (Number.isNaN(targetPrice)) { Toast.warning('客户目标价格式不正确'); return }
    const payload = { title: form.title.trim(), description: form.description.trim() || null,
      requested_delivery_date: form.requested_delivery_date || null,
      customer_id: form.customer_id ?? null,
      quantity, target_price: targetPrice,
      remark: form.remark.trim() || null, status: editing ? (form.status ?? editing.status) : undefined }
    if (!submit) return saveMutation.mutate(payload)
    setEditVisible(false)
    background(payload.title, async job => {
      try {
        const row = await saveInquiry(payload, job)
        if (!job.active()) return
        void queryClient.invalidateQueries({queryKey:['business-files','inquiry',row.id]})
        savedInquiry.current = null
      } catch (error) {
        if (job.active()) recoverSave()
        throw error
      }
    }, () => setEditVisible(true))
  }

  const renderApprovalActions = (row: OaApprovalInstance) => {
    // **按钮只看服务端给的 allowed_actions**：前端不再自己判断状态，
    // 两边各写一套 if 必然分叉，分叉出去的那一侧就是重复建实例的入口
    const actions = row.allowed_actions ?? []
    const isLatest = (row.submit_round ?? 1) === latestApprovalRound
    const buttons: ReactNode[] = []
    if (row.provider === 'self_oa' && row.instance_id && can('quote:manage')) {
      buttons.push(<SyncOaButton key="sync" oaId={row.id} invalidateKeys={[['inquiry-approvals', approvalTarget?.id], ['custom-inquiries'], ['inquiry-history']]} />)
    }
    if (actions.includes('resolve_adopt')) {
      buttons.push(
        <button type="button" className="crm-text-action"
          key="adopt"
          onClick={() => {
            resolveKeyRef.current = newRequestKey()
            setAdoptTarget(row)
            setAdoptInstanceId('')
          }}
        >
          认领
        </button>,
      )
    }
    if (actions.includes('resolve_resend')) {
      buttons.push(
        <Popconfirm
          key="resend"
          title="确认审批系统中无对应审批单？"
          content="重发会再向审批系统 发起一次；若其实已经建过，就会多出一张审批单"
          onConfirm={() =>
            resolveMutation.mutate({
              oaId: row.id,
              action: 'resend',
              requestKey: newRequestKey(),
            })
          }
        >
          <button type="button" className="crm-text-action">重发</button>
        </Popconfirm>,
      )
    }
    if (actions.includes('resolve_abandon')) {
      buttons.push(
        <Popconfirm
          key="abandon"
          title="作废本轮记录？"
          content="仅在本系统里作废，不会动审批系统"
          onConfirm={() =>
            resolveMutation.mutate({
              oaId: row.id,
              action: 'abandon',
              requestKey: newRequestKey(),
            })
          }
        >
          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>作废</button>
        </Popconfirm>,
      )
    }
    if (canManage && isLatest && actions.includes('resubmit')) {
      buttons.push(
        <Popconfirm
          key="resubmit"
          title="驳回或撤回后重新提交？"
          content="会向审批系统「新建一轮」审批（旧轮次保留在记录里）"
          onConfirm={() => {
            if (!approvalTarget) return
            const target = approvalTarget
            setApprovalTarget(null)
            startApproval(target, true)
          }}
        >
          <button type="button" className="crm-text-action">修改后重新提交</button>
        </Popconfirm>,
      )
    }
    if (isLatest && actions.includes('retry')) {
      buttons.push(
        <Popconfirm
          key="retry"
          title="重新发起？"
          content="重新提交本轮申请；请先确认审批系统没有已存在的申请"
          onConfirm={() => {
            if (!approvalTarget) return
            const target = approvalTarget
            setApprovalTarget(null)
            startApproval(target, false)
          }}
        >
          <button type="button" className="crm-text-action">重新发起</button>
        </Popconfirm>,
      )
    }
    if (isLatest && row.provider === 'self_oa' && row.status === 'pending' && row.instance_id && row.oa_type === 'inquiry') {
      buttons.push(
        <Popconfirm
          key="withdraw"
          title="撤回这张审批？"
          content="只对仍在审批中的审批系统 流程生效；已完成的审批不能撤回"
          onConfirm={() => withdrawMutation.mutate(row.id)}
        >
          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>撤回审批</button>
        </Popconfirm>,
      )
    }
    return buttons
  }

  const renderApprovalDetails = (row: OaApprovalInstance) => (
    <div className="inq-round-details">
      {row.provider === 'self_oa' && row.instance_id
        ? <InquiryOaDiscussion key={row.instance_id} approvalId={row.instance_id} row={row} />
        : <InquiryTimeline row={row} />}
      <OaFormSnapshot result={row.result} />
    </div>
  )

  return (
    <div className="page-container">
      <PageHeader
        title="定制需求"
        subtitle="管理客户定制需求，跟踪询价审批与报价进度"
      />

      <SectionCard>
        {/* 审批暂停要**在页面上先说**，不能等点了提交失败才弹一句 toast。
            两种情况分开写：
            · 明确暂停（configured/enabled 由后端下发）→ 说清"能做什么、不能做什么"；
            · 接口取不到 → 只说"不确定"，不擅自判定暂停，也不挡草稿保存。
            提示条放进内容卡顶部，页头和内容卡保持连成一张卡。 */}
        {(submissionOptions.isError
          || (submissionOptions.data && (!submissionOptions.data.configured || !submissionOptions.data.enabled))) && (
          <div style={{ display: 'grid', gap: 10, marginBottom: 14 }}>
            {submissionOptions.isError && (
              <div className="inline-note" role="status" style={{ margin: 0 }}>
                暂时无法确认询价审批是否可用；保存需求和内部报价草稿不受影响，请稍后重试
              </div>
            )}
            {submissionOptions.data && !submissionOptions.data.configured && (
              <div className="inline-note" role="status" style={{ margin: 0 }}>
                {submissionOptions.data.message || '天初 OA 询价模板尚未配置，可先保存需求和内部报价草稿'}；正式对外报价仍需通过核价及报价复核
              </div>
            )}
            {submissionOptions.data && submissionOptions.data.configured && !submissionOptions.data.enabled && (
              <div className="inline-note" role="status" style={{ margin: 0 }}>
                {submissionOptions.data.message || '询价审批暂未启用，可先保存需求和内部报价草稿'}；正式对外报价仍需通过核价及报价复核
              </div>
            )}
          </div>
        )}
        <Tabs type="line" activeKey={archived ? 'history' : 'active'}
          tabList={[{itemKey:'active', tab:'定制需求'}, {itemKey:'history', tab:'已归档需求'}]}
          onChange={key => {
            const next = new URLSearchParams(searchParams)
            next.delete('inquiry_id')
            next.delete('keyword')
            next.set('tab', key)
            setSearchParams(next, {replace:true})
            setPage(1)
            setStatusFilter(undefined)
            setKeywordInput('')
            setKeyword('')
          }} />
        <div style={{marginTop:16}}>
        {inquiryFilter && <div style={{ marginBottom: 12 }}>
          当前查看新品洞察转出的询价及其修订版
          <Button theme="borderless" onClick={() => resetInquiryFilters(true)}>查看全部询价</Button>
        </div>}
        {!archived && <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 14 }}>
          {summaryQuery.data?.filter(item => item.status !== 'archived' && (item.count || !['history', 'check', 'unsent'].includes(item.status))).map((item) => (
            <Tag key={item.status} color={STATUS_TONE[item.status] ?? 'grey'} type="light">
              {item.label} {item.count}
            </Tag>
          ))}
        </div>}
        <div className="toolbar">
          <Input
            placeholder="输入需求名称或编号"
            value={keywordInput}
            onChange={setKeywordInput}
            onEnterPress={searchInquiries}
            style={{ width: 220 }}
            showClear
          />
          {!archived && <Select
            placeholder="状态"
            value={statusFilter}
            onChange={(value) => {
              setStatusFilter(value as string | undefined)
              setPage(1)
            }}
            optionList={summaryQuery.data?.filter(o => o.status !== 'archived').map(o => ({ value: o.status, label: o.label }))}
            style={{ width: 130 }}
            showClear
          />}
          <Button type="primary" theme="outline" onClick={searchInquiries}>查询</Button>
          {canManage && !archived && <Button theme="solid" onClick={openCreate}>
            新建定制询价
          </Button>}
        </div>

        </div>
        <Table<CustomInquiryRow>
          className="inquiries-table"
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          size="middle"
          empty={emptyText(query,
            keyword || statusFilter ? '没有符合筛选条件的定制询价'
              : inquiryFilter ? '找不到这条询价，可能已删除或没有查看权限'
                : archived ? '暂无已归档需求' : '暂无定制询价记录',
            keyword || statusFilter ? undefined : canManage && !archived && !inquiryFilter ? '新建询价后可跟踪审批进度' : undefined,
            keyword || statusFilter ? <Button size="small" onClick={() => resetInquiryFilters()}>清除筛选</Button>
              : canManage && !archived && !inquiryFilter ? <Button size="small" onClick={openCreate}>新建定制询价</Button> : undefined,
          )}
          pagination={((query.data?.total ?? 0) <= pageSize) ? false : {
            currentPage: page,
            pageSize,
            total: query.data?.total ?? 0,
            onPageChange: (nextPage: number) => setPage(nextPage),
            showSizeChanger: true,
            pageSizeOpts: [10, 20, 50, 100],
            onPageSizeChange: (size: number) => { setPageSize(size); setPage(1) },
          }}
        />
      </SectionCard>

      {sampleSourceId != null && <InquirySampleModal inquiryId={sampleSourceId} onClose={() => { setSampleSourceId(null); refresh() }} />}
      <Modal title="询价照片与附件" visible={Boolean(photoTarget)} width={720}
        bodyStyle={{ maxHeight: '65vh', overflowY: 'auto' }}
        onCancel={() => setPhotoTarget(null)} footer={<Button onClick={() => setPhotoTarget(null)}>完成</Button>}>
        <div style={{ marginBottom: 12 }}>{photoTarget?.title}：上传的图片将用于询价审批</div>
        {photoTarget && <AttachmentPanel businessType="inquiry" businessId={photoTarget.id} unlinkOnly={(photoTarget.version ?? 1) > 1} writePermission="quote:manage" excludeCategory="oa_attachment" uploadLabel="上传照片" accept="image/jpeg,image/png,image/gif,image/webp,image/bmp" />}
      </Modal>
      <Modal
        title="提交询价到天初 OA"
        visible={Boolean(submitTarget)}
        width={720}
        className="oa-form-modal" centered
        onCancel={() => { if (!busy) setSubmitTarget(null) }}
        okText={busy ? '提交中…' : '确认提交到天初 OA'}
        confirmLoading={busy}
        okButtonProps={{ className: "oa-form-primary", disabled: submissionOptions.isPending || submissionOptions.isError || !submissionOptions.data?.configured || !submissionOptions.data?.enabled }}
        onOk={() => {
          if (busy || !submitTarget || !submissionOptions.data) return
          const quoteOwner = selectedAllowedQuoteOwner
          if (submissionOptions.data.quote_owner_required && !quoteOwner) { Toast.warning('请选择对接报价员'); return }
          if (!submitTarget.customer_id) { Toast.warning('请先编辑询价并选择客户'); return }
          if (submissionOptions.data.image_required && !storedPhotos) { Toast.warning('请上传产品图案'); return }
          if (loadingContacts) { Toast.warning('正在读取联系人，请稍后提交'); return }
          const missing = missingApprovalField()
          if (missing) { Toast.warning(`请填写${missing.label}`); return }
          if (submittingInquiry()) return
          setSubmitTarget(null)
          background(submitTarget.title, async job => {
            const result = await job.submit(submitTarget.id, () => startInquiryApproval(submitTarget.id,
              submitResubmit, quoteOwner, approvalFields(submitTarget),
              submissionOptions.data?.fields.some(f => f.id === 'attachments') ? submitAttachments : [],
              submissionOptions.data?.expected_template_version, toAdd), submitResubmit)
            submissionFeedback(job, result)
          }, () => setSubmitTarget(submitTarget))
        }}
      >
        <div className="oa-form-stack">
          {submitTarget && <div className="inq-customer-block">
            {submitTarget.customer_id
              ? <>CRM 关联客户 <strong>{submitTarget.customer_name || '客户名称暂不可显示'}</strong></>
              : '请先编辑询价并选择客户'}
            {customerField}
          </div>}
          {nativeFields && submissionOptions.data?.message && (
            <div className="inline-note" role="status">{submissionOptions.data.message}{!submissionOptions.data.enabled && (
              <Button size="small" theme="borderless" loading={submissionOptions.isFetching}
                onClick={() => void submissionOptions.refetch()}>重新读取 OA 模板</Button>
            )}</div>
          )}
          {nativeFields ? submitTarget && <>
            <div className="inq-review"><strong>{submitTarget.title} × {inquiryPieceInput(submitTarget.quantity_exact ?? submitTarget.quantity)}</strong>
              <div>{submitTarget.description}</div></div>
            {renderSubmissionFields(submitTarget, 'reply_date')}
            {approvalControls(submitTarget)}
            {supplements(submitTarget)}
            <div><FormLabel required>产品图案</FormLabel>
              <AttachmentPanel businessType="inquiry" businessId={submitTarget.id} unlinkOnly={(submitTarget.version ?? 1) > 1} writePermission="quote:manage"
                excludeCategory="oa_attachment" uploadLabel="上传图案" accept="image/jpeg,image/png" maxFiles={photoLimit} compact /></div>
          </> : <>
            <ApplicantIdentity prefill={submissionOptions.data?.prefill} />
            <div>提交后按天初 OA 模板流转，可在 CRM 查看审批进度</div>
            <div><strong>{submitTarget?.title}</strong>（第 {submitTarget?.version ?? 1} 版）</div>
            <div style={{ whiteSpace: 'pre-wrap' }}>{submitTarget?.description || '尚未填写需求描述'}</div>
            <div>数量：{submitTarget?.quantity ?? '未填写'}</div>
            {submissionOptions.isError && <div style={{ color: 'var(--crm-error)' }}>{submissionOptions.error.message}</div>}
            {submissionOptions.data && !submissionOptions.data.configured && <div>尚未配置天初 OA 询价模板，请联系管理员</div>}
            {submissionOptions.data && !submissionOptions.data.enabled && <div>天初 OA 询价提交暂未开启，请联系管理员</div>}
            {submitTarget && submissionOptions.data && <div>
              <FormLabel required={submissionOptions.data.image_required}>产品参考图片</FormLabel>
              <div style={{ marginBottom: 8, color: 'var(--crm-text-3)', fontSize: 12 }}>上传真实产品参考图片后再提交；审批结果可在「审批记录」查看，可点击「立即同步」查询最新结果</div>
              <AttachmentPanel businessType={submissionOptions.data.file_business_type} businessId={submitTarget.id} unlinkOnly={(submitTarget.version ?? 1) > 1}
                writePermission="quote:manage" excludeCategory="oa_attachment" uploadLabel="上传照片" accept="image/jpeg,image/png,image/gif,image/webp,image/bmp" />
            </div>}
            {renderSubmissionFields(submitTarget)}
          </>}

        </div>
      </Modal>

      <Modal
        title={<div className="inq-title">
          <span>{revising ? '修订定制询价' : editing ? '编辑定制询价' : '新建定制询价'}</span>
        </div>}
        visible={editVisible}
        afterClose={() => {
          if (editVisible || useInquiryTask.getState().task?.resume || submittingInquiry()) return
          setEditing(null)
          setPendingPhotos([])
          setPendingAttachments([])
          setForm(EMPTY_FORM)
        }}
        maskClosable={false}
        onCancel={() => { if (!saveMutation.isPending) setEditVisible(false) }}
        footer={<div className="oa-form-actions">
          <Button className="oa-form-cancel" disabled={saveMutation.isPending} onClick={() => setEditVisible(false)}>取消</Button>
          <Button loading={saveMutation.isPending} disabled={saveMutation.isPending || revisionLoading} onClick={() => saveForm(false)}>{revising ? '保存新版草稿' : '保存草稿'}</Button>
          {(revising || !editing?.crm_review) && <Button theme="solid" className="oa-form-primary" loading={busy}
            disabled={saveMutation.isPending || revisionLoading || submissionOptions.isPending || (editing != null && submissionFiles.isFetching)}
            onClick={() => saveForm(true)}>{busy ? '提交中…' : revising ? '提交新版至天初 OA' : ['withdrawn','rejected'].includes(editing?.oa_review_status || '') ? '重新提交至天初 OA' : '提交至天初 OA'}</Button>}
        </div>}
        width={912} className="oa-form-modal inq-modal" centered
      >
        <div className="oa-form-stack">
          {saveMutation.error instanceof ApiError && saveMutation.error.code === 40902 && editing && (
            <div className="inline-note" role="alert">
              同事已修改这份草稿，当前输入已保留。请在新标签页把你的改动合并到最新版后保存
              {' '}<a href={`/inquiries?inquiry_id=${editing.id}`} target="_blank" rel="noreferrer">打开最新版核对</a>
            </div>
          )}
          {revising && editing ? <div className="inq-revision-bar">
            <div><strong>{editing.inquiry_no} · V{editing.version ?? 1}</strong>
              <span>原版及审批记录保留，新版需重新审批</span></div>
            <Input aria-label="修订说明" maxLength={255} value={revisionNote}
              placeholder="修订说明（选填）" onChange={setRevisionNote} />
          </div> : editing?.inquiry_no && <div className="inq-identity">询价编号　{editing.inquiry_no}</div>}
          {editVisible && <>
          <div className="inq-editor" inert={saveMutation.isPending}>
            <div className="inq-product">
              <div className="inq-customer-block">
                <div className={issues.customer ? 'inq-invalid' : ''}>
                  <FormLabel required>关联客户</FormLabel>
                  <RecordSearchSelect scope="inquiry-customer" enabled={editVisible}
                    disabled={saveMutation.isPending || revising} fallbackLabel={linkedName || undefined} placeholder="搜索客户名称或编号" value={form.customer_id ?? undefined}
                    list={listCustomers} lookup={getCustomer} labelOf={customer => customer.name}
                    onChange={customer => {
                      if (customer?.id !== form.customer_id) setContactSelections({})
                      if (customer?.id !== form.customer_id) setSubmitFields(current => {
                        const next = { ...current }
                        delete next.business_customer
                        delete next.customer_contact
                        delete next.contact_rows
                        return next
                      })
                      setCustomerName(customer?.name || '')
                      setForm({ ...form, customer_id: customer?.id ?? null })
                      setIssues({ ...issues, customer: '' })
                    }} style={{ width: '100%' }} />
                  {issues.customer && <small role="alert">{issues.customer}</small>}
                </div>
                <div className={issues.date ? 'inq-invalid' : ''}>
                  <FormLabel required>期望回复日期</FormLabel>
                  <DatePicker type="date" format="yyyy-MM-dd" style={{width:'100%'}} placeholder="选择日期"
                    value={submitFields.reply_date?.slice(0, 10) || undefined} showClear
                    onChange={(_, value) => {
                      setSubmitFields({ ...submitFields, reply_date: String(value || '') })
                      setIssues({ ...issues, date: '' })
                    }} />
                  {issues.date && <small role="alert">{issues.date}</small>}
                </div>
                {customerField}
              </div>
              <div className={issues.title ? 'inq-invalid' : ''}>
                <FormLabel required>产品名称</FormLabel>
                <Input aria-label="产品名称" maxLength={200} value={form.title} placeholder="请输入产品名称"
                  onChange={title => { setForm({ ...form, title }); setIssues({ ...issues, title: '' }) }} />
                {issues.title && <small role="alert">{issues.title}</small>}
              </div>
              <div className={issues.quantity ? 'inq-invalid' : ''}>
                <FormLabel required>数量</FormLabel>
                <Input inputMode="numeric" aria-label="数量" value={form.quantity} placeholder="订购件数"
                  onChange={quantity => { setForm({ ...form, quantity }); setIssues({ ...issues, quantity: '' }) }} />
                {issues.quantity && <small role="alert">{issues.quantity}</small>}
              </div>
              <div className={issues.description ? 'inq-invalid' : ''}>
                <FormLabel required>材质与规格描述</FormLabel>
                <TextArea rows={4} aria-label="材质与规格描述" value={form.description}
                  placeholder="请说明材质、尺寸、颜色及工艺要求"
                  onChange={description => { setForm({ ...form, description }); setIssues({ ...issues, description: '' }) }} />
                {issues.description && <small role="alert">{issues.description}</small>}
              </div>
            </div>
            <div className={issues.photos ? 'inq-invalid' : ''}>
              <span className="inq-count">{photoCount} / {photoLimit}</span>
              <FormLabel required>产品图案</FormLabel>
              <InquiryPictures retained={revising ? storedImages : []}
                onExclude={id => setExcludedImages(ids => [...ids, id])}
                files={pendingPhotos} change={files => { setPendingPhotos(files); setIssues({ ...issues, photos: '' }) }}
                total={photoCount} limit={photoLimit} busy={saveMutation.isPending || submissionFiles.isFetching}
                allowed={can('file:manage') && canManage} />
              {issues.photos && <small role="alert">{issues.photos}</small>}
              {editing && submissionFiles.isError && <Button onClick={() => submissionFiles.refetch()}>重新加载图片</Button>}
              {revising && excludedImages.length > 0 && <Button size="small" theme="borderless"
                onClick={() => setExcludedImages([])}>恢复已移除的原图（{excludedImages.length}）</Button>}
              {!revising && editing && storedPhotos > 0 && <AttachmentPanel businessType="inquiry" businessId={editing.id} unlinkOnly={(editing.version ?? 1) > 1}
                writePermission="quote:manage" excludeCategory="oa_attachment" showUpload={false} compact />}
            </div>
          </div>
          <div className="inq-approval">
            <h3>审批信息</h3><div>提报人和部门可修改，仅用于本次询价</div>
            {nativeFields ? approvalControls(editing) : renderSubmissionFields(editing)}
            {submissionOptions.isError && <Button onClick={() => submissionOptions.refetch()}>重新加载审批信息</Button>}
            {submissionOptions.data?.message && <div role="status">{submissionOptions.data.message}{!submissionOptions.data.enabled && (
              <Button size="small" theme="borderless" loading={submissionOptions.isFetching}
                onClick={() => void submissionOptions.refetch()}>重新读取 OA 模板</Button>
            )}</div>}
          </div>
          {nativeFields && supplements(editing)}
          </>}
        </div>
      </Modal>

      <Modal
        title={`版本历史：${historyTarget?.title ?? ''}`}
        visible={Boolean(historyTarget)}
        onCancel={() => setHistoryTarget(null)}
        footer={null}
        width={680}
      >
        <Table<CustomInquiryRow>
          columns={[
            { title: '版本', dataIndex: 'version', width: 70, render: (v: number) => `v${v ?? 1}` },
            {
              title: '状态',
              dataIndex: 'version_state_label',
              width: 110,
              render: (v: string | null, row: CustomInquiryRow) => (
                <Tag color={row.is_superseded ? 'grey' : 'green'}>{v ?? '当前版'}</Tag>
              ),
            },
            { title: '需求描述', dataIndex: 'description', render: (v: string | null) => v ?? '-' },
            { title: '数量', dataIndex: 'quantity', width: 80, render: (v: number | null) => v ?? '-' },
            { title: '目标价', dataIndex: 'target_price', width: 90, className: 'cell-money', render: (v: number | null) => v ?? '-' },
            { title: '本版说明', dataIndex: 'revision_note', render: (v: string | null) => v ?? '（原始要求）' },
            { title: '操作', render: (_: unknown, row: CustomInquiryRow) => (
              <div>
                {!row.is_deleted && (row.linked_quotes?.length || (can('quote:manage') && !row.is_superseded)) ? (
                  <button type="button" className="crm-text-action" style={{ display: 'block' }} onClick={() => { setHistoryTarget(null); openQuote(row) }}>
                    {actionLabel(row)}
                  </button>
                ) : null}
                {can('sample:manage') && <button type="button" className="crm-text-action" onClick={() => { setHistoryTarget(null); setSampleSourceId(row.id) }}>按此版本申请打样</button>}
              </div>
            ) },
            {
              title: '提交时间',
              dataIndex: 'created_at',
              width: 150,
              render: (v: string) => formatBeijingTime(v),
            },
          ]}
          dataSource={historyQuery.data ?? []}
          loading={historyQuery.isLoading}
          rowKey="id"
          pagination={false}
        />
      </Modal>

      <Modal
        title={<div className="inq-history-title">
          <span>审批记录{approvalTarget?.inquiry_no && ` · ${approvalTarget.inquiry_no}`}</span>
          {approvalTarget?.title && <strong>{approvalTarget.title}</strong>}
        </div>}
        visible={Boolean(approvalTarget)}
        onCancel={() => { setApprovalTarget(null); setExpandedApproval(null) }}
        footer={null}
        className="inq-history-modal"
        motion={false}
        centered
        width={730}
        style={{ maxWidth: 'calc(100vw - 24px)' }}
        bodyStyle={{ maxHeight: '72vh', overflowY: 'auto' }}
      >
        {approvalTarget?.crm_review?.status === 'pending' && <p>审批中心 · 周星聿或刘帅帅一人同意即可</p>}
        {approvalTarget && !approvalTarget.crm_review && <AutoOaSync enabled={can('quote:manage')} row={approvalRows[0]}
          pendingKeys={[[ 'inquiry-approvals', approvalTarget.id ]]}
          invalidateKeys={[
            ['inquiry-approvals', approvalTarget.id], ['custom-inquiries'], ['inquiry-history', approvalTarget.id],
            ['custom-inquiry-summary'],
          ]} />}
        {approvalsQuery.isError && <div role="alert">审批记录加载失败，请核实审批状态后再提交
          <button type="button" className="crm-text-action" onClick={() => void approvalsQuery.refetch()}>重新加载</button>
        </div>}

        {approvalsQuery.isLoading && <p className="inq-history-empty" role="status">正在读取审批记录…</p>}
        {!approvalsQuery.isLoading && !approvalsQuery.isError && approvalRows.length === 0 &&
          <p className="inq-history-empty">尚未提交审批</p>}
        <ol className="inq-history-rounds">
          {approvalRows.map((row, index) => {
            const multiple = approvalRows.length > 1
            const expanded = !multiple || (expandedApproval === null ? index === 0 : expandedApproval === row.id)
            const actions = renderApprovalActions(row)
            const tone = row.status === 'approved' ? 'green' : row.status === 'rejected' ? 'red'
              : row.status === 'needs_review' ? 'orange' : 'grey'
            return <li key={row.id} className="inq-history-round">
              <div className="inq-round-summary">
                <div className="inq-round-meta">
                  <div className="inq-round-title">
                    <strong>{multiple ? `第 ${row.submit_round ?? 1} 轮` : '审批进度'}</strong>
                    <Tag size="small" color={tone}>{row.status_label}</Tag>
                  </div>
                  {row.resolve_state === 'processing' && <span>核定处理中</span>}
                  {row.synced_at && row.provider !== 'crm' && <span>最近同步 {formatApprovalTime(row.synced_at)}</span>}
                  {!row.instance_id && row.provider !== 'crm' && <span>{row.status === 'needs_review' ? '待核对是否创建审批' : '尚未生成审批单'}</span>}
                  {row.error && <span role="alert">{row.error}</span>}
                  {row.result?.withdraw_snapshot_pending === true && <span>已撤回，最终审批过程同步中</span>}
                </div>
                <div className="inq-round-actions">
                  {actions}
                  {multiple && <button type="button" className="inq-round-toggle" aria-expanded={expanded} aria-controls={`inq-round-${row.id}`}
                    onClick={() => setExpandedApproval(expanded ? -1 : row.id)}>
                    {expanded ? '收起详情' : '查看详情'}
                  </button>}
                </div>
              </div>
              <div id={`inq-round-${row.id}`} hidden={!expanded}>{expanded && renderApprovalDetails(row)}</div>
            </li>
          })}
        </ol>
      </Modal>

      <Modal
        title="认领审批单"
        visible={Boolean(adoptTarget)}
        onCancel={() => setAdoptTarget(null)}
        onOk={() => {
          if (!adoptTarget || !adoptInstanceId.trim()) {
            Toast.error('请填写审批系统已有的审批单号')
            return
          }
          resolveMutation.mutate({
            oaId: adoptTarget.id,
            action: 'adopt',
            instanceId: adoptInstanceId.trim(),
            // 同一个对话框里重试复用同一个键：服务端靠它回放结果，
            // 而不是把"再点一次认领"当成新的一次核定
            requestKey: resolveKeyRef.current ?? undefined,
          })
        }}
        confirmLoading={resolveMutation.isPending}
        okText="认领"
        width={460}
      >
        <div style={{ display: 'grid', gap: 10 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            到审批系统中找到这张审批单，把它的单号填进来——系统会先核实模板、发起人和来源需求，
            对不上就拒绝采纳，然后才接着它回收审批结果
          </div>
          <Input
            placeholder="审批单号"
            value={adoptInstanceId}
            onChange={(value) => setAdoptInstanceId(value)}
          />
        </div>
      </Modal>

      {priceTarget && <FactoryPriceDialog row={priceTarget} onClose={() => setPriceTarget(null)} onSaved={goToQuote => {
        refresh()
        if (goToQuote) navigate('/quotes?inquiry_id=' + priceTarget.id)
      }} />}
    </div>
  )
}
