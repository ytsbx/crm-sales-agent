/**
 * 生成合同（2026-12-06）。
 *
 * 流程：选客户 → 选我方主体 → 带报价明细 → 填必填项 → 保存草稿 → 核对 → 导出 Word。
 *
 * 三条不能破的口径：
 * 1) **客户开票信息不自动带**：87 家客户税号全空，带个空值进来等于告诉业务员
 *    "已经填好了"，比让他从头打更危险。信用代码 / 法人 / 地址一律手动填写。
 * 2) **能带的一定标来源**：我方主体五项、客户名称、金额是系统给的；
 *    导出前那张核对表要让业务员一眼看出"哪些是我该负责的"。
 * 3) **缺一项就不出文件**：后端会一次性列出缺哪几项，前端只负责把话原样说出来，
 *    不自己再判一遍（两处判断早晚会不一致）。
 */

import { contractTotals } from './contract-totals'
import { useRef, useEffect, useMemo, useState, type CSSProperties, type ReactNode } from 'react'
import { IconFile } from '@douyinfe/semi-icons'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Checkbox,
  DatePicker,
  Input,
  Modal,
  Select,
  SideSheet,
  Table,
  Toast,
} from '@douyinfe/semi-ui'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import HelpTip from '../../shared/components/HelpTip'
import StatusDot from '../../shared/components/StatusDot'
import type { Customer, TagTone } from '../../shared/types'
import { ApiError } from '../../shared/api/client'
import { listCustomers, getCustomer } from '../../shared/api/customer'
import { getQuoteVersion, listQuoteVersions, listQuotes } from '../../shared/api/quote'
import { listCompanySubjects } from '../../shared/api/company'
import {
  createContractDraft,
  downloadContractExport,
  exportContractDocx,
  listContractDrafts, getContractDraft,
  listContractExports,
  previewContractDocx,
  updateContractDraft,
  type ContractDocxItem,
  type ContractDraft,
  type ContractDocxDraftPayload,
  type ContractDocxPreview,
  type ContractExport,
} from '../../shared/api/contract'

/** 编辑中的明细行：单价/数量用字符串存，否则输入 "12." 这种中间态会被 number 吃掉。 */
type ItemDraft = {
  产品名称: string
  产品编码: string
  规格型号: string
  单价: string
  数量: string
  产品备注: string
}

const EMPTY_ITEM: ItemDraft = {
  产品名称: '',
  产品编码: '',
  规格型号: '',
  单价: '',
  数量: '',
  产品备注: '',
}

/**
 * 报价版本的审批状态 → 人话。
 *
 * 2026-12-07 主人拍板：草稿报价允许选（业务上要能"先出合同后补审批"），
 * 但必须在版本上写清状态、导出前再拦一道。
 * 原来 V1 / V2 两个选项长得一模一样，业务员顺手选最新的那版，
 * 就会把没批过的价格签进合同——这类错不能靠人自觉。
 */
const VERSION_STATUS_LABEL: Record<string, string> = {
  not_submitted: '草稿·未提交',
  pending: '审批中',
  approved: '已审批',
  rejected: '已驳回',
}

/** 能直接拿来签合同的版本：审批通过，或者已经发给客户（客户手里那版）。 */
function isVersionSafe(version: { approval_status: string; sent_at?: string | null }) {
  return version.approval_status === 'approved' || Boolean(version.sent_at)
}

/**
 * 报价单本身的状态（跟版本的审批状态是两层）。
 * 2026-12-07 主人："你不是说这个是草稿吗，这也没标呀"——
 * 下单里只甩一个单号，业务员根本不知道这张单定没定。
 */
const QUOTE_STATUS_LABEL: Record<string, string> = {
  draft: '草稿',
  pending_approval: '待审批',
  approved: '已通过',
  sent: '已发送',
  accepted: '已接受',
  declined: '客户拒绝',
  approval_rejected: '审批未通过',
  voided: '已作废',
}

/**
 * 乙方三项：签约主体档案里可能没有（31 家里只有天初齐全）。
 * 缺的就在本页现填，填完可存回档案——不拦人先去设置页补 93 个格子（2026-12-07）。
 */
const SUBJECT_INFO_FIELDS: Array<{
  key: string
  column: 'legal_person' | 'phone' | 'address'
  label: string
  placeholder: string
}> = [
  {
    key: '乙方法定代表人',
    column: 'legal_person',
    label: '乙方法定代表人',
    placeholder: '姓名',
  },
  { key: '乙方电话', column: 'phone', label: '乙方联系电话', placeholder: '填手机号，用于司法送达' },
  { key: '乙方地址', column: 'address', label: '乙方联系地址', placeholder: '注册地址或办公地址' },
]

/**
 * 系统只收一个税率。
 *
 * 2026-12-07 主人定 A 方案：其余五项（生产天数、溢短装比例、包装要求、
 * 模具及打样费、仓储立方数）在模板里本来就是红色【必填：…】，属于业务员
 * 导出后在 Word 里补的内容，不再进表单。税率必须留：蓝色变量
 * {{税费金额}} = 不含税合计 × 税率 ÷ 100，没有它这一格算不出来。
 */
const RISK_FIELDS: Array<{ key: string; label: string; placeholder: string; hint?: string }> = [
  { key: '税点', label: '税费（%）', placeholder: '如 8 或 0', hint: '不开票填 0%，专票填 8%，普票填 __%' },
]

/** 甲方开票信息：一律手填，见文件头第 1 条。 */
const CUSTOMER_FIELDS: Array<{ key: string; label: string; placeholder: string }> = [
  { key: '甲方信用代码', label: '客户统一社会信用代码', placeholder: '18 位，按开票资料填' },
  { key: '甲方法定代表人', label: '客户法定代表人', placeholder: '姓名' },
  { key: '甲方联系地址', label: '客户联系地址', placeholder: '合同送达地址' },
]

/** 客户档案里这三项的值；没有就返回空串，页面显示占位提示。 */
function customerArchiveValue(customer: Customer | undefined, key: string): string {
  if (!customer) return ''
  if (key === '甲方信用代码') return (customer.tax_no ?? '').trim()
  if (key === '甲方法定代表人') return (customer.legal_person ?? '').trim()
  if (key === '甲方联系地址') return (customer.address ?? '').trim()
  return ''
}

/**
 * 核对页的分组（2026-12-07，用户要"系统都自动代入了哪些"的一览）。
 *
 * 为什么不按后端返回顺序平铺：后端返回的是"模板要哪些格"的字典序，
 * 30 多项混在一起，业务员看不出哪几项是系统替他填的、填错了会影响什么。
 * 分组的原则是**按责任归属**：系统带的 / 系统算的 / 业务员填的，
 * 其中「我方主体」单独成组且置顶警告——主体选错，整份合同签的就不是这家公司。
 */
const CHECK_GROUPS: Array<{
  title: string
  keys: string[]
  hint?: string
  danger?: boolean
}> = [
  {
    title: '甲方（客户抬头）',
    keys: ['甲方名称'],
    hint: '自动填入名称，税号、法人及地址请按开票资料填写',
  },
  {
    title: '乙方（我方签约主体）',
    keys: ['乙方名称', '乙方信用代码', '乙方法定代表人', '乙方电话', '乙方地址'],
    hint: '导出前请对照营业执照核实签约主体信息',
    danger: true,
  },
  {
    title: '金额（系统按明细核算）',
    keys: [
      '合计数量',
      '不含税总金额',
      '税费金额',
      '合同总价',
      '定金金额',
      '定金大写',
      '保证金金额',
      '保证金大写',
      '预付款合计',
      '预付款大写',
      '尾款金额',
      '尾款大写',
    ],
    hint: '定金 = 含税总价 × 20%，保证金 = × 10%，预付款 = 两者之和（30%），尾款 = 含税总价 − 预付款；金额四舍五入到分',
  },
  {
    title: '签订日期',
    keys: ['签订年份', '签订月份', '签订日期'],
  },
  {
    title: '你自己填的',
    keys: [
      '合同编号',
      '甲方信用代码',
      '甲方法定代表人',
      '甲方联系地址',
      '税点',
    ],
  },
]

const CHECK_KNOWN_KEYS = new Set(CHECK_GROUPS.flatMap((group) => group.keys))

function money(value: number|string): string {
  if(typeof value==='string') {const [whole,frac='00']=value.split('.');return whole.replace(/\B(?=(\d{3})+(?!\d))/g,',')+'.'+frac}
  return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

function toNumber(text: string): number {
  const value = Number(text)
  return Number.isFinite(value) ? value : 0
}

/** 合同里的金额带千分位（"13,500.00"），直接 Number() 会得到 NaN。 */
function moneyToNumber(text: string | undefined): number {
  const value = Number((text ?? '').replace(/,/g, ''))
  return Number.isFinite(value) ? value : 0
}

function fmtDate(value: Date | Date[] | string | undefined): string {
  if (!value || Array.isArray(value) || typeof value === 'string') {
    return typeof value === 'string' ? value : ''
  }
  const y = value.getFullYear()
  const m = String(value.getMonth() + 1).padStart(2, '0')
  const d = String(value.getDate()).padStart(2, '0')
  return `${y}-${m}-${d}`
}

/* 生成合同的四个步骤：彩色圆角数字块 + 加粗标题，和全站详情分区同一套组件语言 */
function StepHead({ step, tone, title }: { step: number; tone: string; title: string }) {
  return (
    <span className="ds-head">
      <span className={`ds-icon tone-${tone}`} style={{ fontSize: 13, fontWeight: 700 }}>{step}</span>
      <span className="ds-head-title">{title}</span>
    </span>
  )
}

export default function ContractBuilderPage() {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const requestedId = Number(params.get('draft'))
  const opened = useRef<number | null>(null)
  const queryClient = useQueryClient()
  const requestedDraft = useQuery({
    queryKey: ['contract-builder-open', requestedId],
    queryFn: () => getContractDraft(requestedId),
    enabled: Number.isSafeInteger(requestedId) && requestedId > 0,
    gcTime: 0,
  })

  const [customerId, setCustomerId] = useState<number | null>(null)
  const [customerKeyword, setCustomerKeyword] = useState('')
  const [subjectId, setSubjectId] = useState<number | null>(null)
  const [quoteId, setQuoteId] = useState<number | null>(null)
  const [versionId, setVersionId] = useState<number | null>(null)
  const [docNo, setDocNo] = useState('')
  const [signDate, setSignDate] = useState(fmtDate(new Date()))
  const [fields, setFields] = useState<Record<string, string>>({})
  // 现填的乙方三项要不要存回主体档案：默认勾上，因为只补空、不覆盖，没有覆盖风险
  const [saveSubjectInfo, setSaveSubjectInfo] = useState(true)
  // 客户开票三项要不要存回客户档案：同上，默认勾上（2026-12-07）
  const [saveCustomerInfo, setSaveCustomerInfo] = useState(true)
  const [items, setItems] = useState<ItemDraft[]>([])
  const [draftId, setDraftId] = useState<number | null>(null)
  const [preview, setPreview] = useState<ContractDocxPreview | null>(null)
  // 核对结果改成从右侧抽屉弹出：放在页面最底下隔两屏，等于点了没反应（2026-12-07 主人）。
  const [checkOpen, setCheckOpen] = useState(false)
  const [busy, setBusy] = useState<'save' | 'preview' | 'export' | null>(null)

  // —— 客户：远程搜索。一次拉全量不现实，按关键字查更稳 ——
  const customersQuery = useQuery({
    queryKey: ['contract-builder-customers', customerKeyword],
    queryFn: () => listCustomers({ keyword: customerKeyword.trim() || undefined, page: 1, page_size: 20 }),
    staleTime: 30_000,
  })

  // 客户详情：开票三项在档案里有值就直接显示（2026-12-07）。
  // 注意**不写进 fields**：fields 是"业务员改过的值"，写进去核对页会标成「手填」，
  // 看不出这项其实是系统从档案带的。这里只做展示回填，他一改才进 fields。
  const customerDetailQuery = useQuery({
    queryKey: ['contract-builder-customer-detail', customerId],
    queryFn: () => getCustomer(customerId as number),
    enabled: Boolean(customerId),
  })

  const subjectsQuery = useQuery({
    queryKey: ['contract-builder-subjects'],
    // 用全量而不是 brief：要判断这家主体缺不缺法人/电话/地址，
    // 缺了就在本页现填（31 家里只有 1 家齐全，2026-12-07）。
    queryFn: () => listCompanySubjects(),
  })

  // 默认主体：打开页面就选上，省一次点击（没有默认就不选，让业务员自己挑）
  useEffect(() => {
    if (subjectId || !subjectsQuery.data?.length) return
    const preferred = subjectsQuery.data.find((row) => row.is_default) ?? null
    if (preferred) setSubjectId(preferred.id)
  }, [subjectId, subjectsQuery.data])

  // 选中的这家主体缺哪几项乙方信息；缺了就在抬头区多出几个输入框
  const currentSubject = useMemo(
    () => subjectsQuery.data?.find((row) => row.id === subjectId) ?? null,
    [subjectsQuery.data, subjectId],
  )
  const missingSubjectInfo = useMemo(
    () =>
      currentSubject
        ? SUBJECT_INFO_FIELDS.filter((row) => !String(currentSubject[row.column] ?? '').trim())
        : [],
    [currentSubject],
  )

  const quotesQuery = useQuery({
    queryKey: ['contract-builder-quotes', customerId],
    queryFn: () =>
      listQuotes({ customer_id: customerId ?? undefined, page: 1, page_size: 50, scope: 'active' }),
    enabled: Boolean(customerId),
  })

  const versionsQuery = useQuery({
    queryKey: ['contract-builder-versions', quoteId],
    queryFn: () => listQuoteVersions(quoteId as number),
    enabled: Boolean(quoteId),
  })

  // 选了版本就把它那一版的明细整份带过来（快照，不是"现在的最新价"）
  const versionQuery = useQuery({
    queryKey: ['contract-builder-version-detail', versionId],
    queryFn: () => getQuoteVersion(versionId as number),
    enabled: Boolean(versionId),
  })

  // 当前选中的那个版本（用来在页面上标审批状态、导出前拦一道）
  const selectedVersion = useMemo(
    () => (versionsQuery.data ?? []).find((row) => row.id === versionId) ?? null,
    [versionsQuery.data, versionId],
  )
  const selectedVersionUnsafe = Boolean(selectedVersion && !isVersionSafe(selectedVersion))

  // 这张报价单的"当前版本"指针。多版并存时靠它区分「当前」和「历史版」——
  // 2026-12-07 主人拍板 B：历史版不删不藏，但要说清自己不是最新的那版。
  const currentVersionId = useMemo(
    () =>
      (quotesQuery.data?.items ?? []).find((row) => row.id === quoteId)?.current_version_id ?? null,
    [quotesQuery.data, quoteId],
  )

  // 报价单说自己是「草稿」，但可见版本里找不到那个当前版本 —— 说明最新一版被
  // 私密草稿规则挡住了（没提交审批的版本只有创建人可见）。
  // 不解释的话就是主人看到的那一幕：单是草稿、可选版本却是「已审批」，像自相矛盾。
  const hiddenLatestVersion = useMemo(() => {
    const list = versionsQuery.data ?? []
    if (!currentVersionId || list.length === 0) return false
    return !list.some((row) => row.id === currentVersionId)
  }, [versionsQuery.data, currentVersionId])

  // 报价版本明细到达后灌进可编辑表格。
  // 这里确实要在 effect 里 setState：数据是异步回来的，而 items 之后还要被业务员改，
  // 不能改成 useMemo 派生（那样一改就被覆盖）。
  useEffect(() => {
    const detail = versionQuery.data as unknown as
      | { items?: Array<Record<string, unknown>> }
      | undefined
    if (!detail?.items) return
    if (versionQuery.data?.version.quote_id) setQuoteId(versionQuery.data.version.quote_id)
    setItems(
      detail.items.map((row) => ({
        产品名称: String(row.sku_name ?? '定制件'),
        产品编码: String(row.sku_code ?? ''),
        规格型号: String(row.specification ?? ''),
        单价: String(row.net_unit_price_exact ?? row.quoted_price_exact ?? row.quoted_price ?? ''),
        数量: row.quantity_exact ? String(row.quantity_exact) : String(row.quantity ?? ''),
        // 报价明细本来就有 remark（quote_items.remark），这里原来写死空串，
        // 等于把模板蓝色变量 {{产品备注}} 的唯一来源掐断了（2026-12-07 主人指出）。
        产品备注: String(row.remark ?? ''),
      })),
    )
  }, [versionQuery.data])

  const draftsQuery = useQuery({
    queryKey: ['contract-builder-drafts', customerId],
    queryFn: () => listContractDrafts({ customer_id: customerId ?? undefined, page: 1, page_size: 20 }),
  })

  // 这个客户导出过哪些 Word：文件一下到本机就脱离系统，
  // 没有这块，"上个月给这家出的那份"就再也找不回来。
  const exportsQuery = useQuery({
    queryKey: ['contract-builder-exports', customerId],
    queryFn: () => listContractExports({ customer_id: customerId ?? undefined, page: 1, page_size: 10 }),
    enabled: Boolean(customerId),
  })

  const totals = useMemo(() => {
    const rate = versionQuery.data?.version?.invoice_type ? versionQuery.data.version.invoice_tax_rate ?? '0' : fields['税点'] ?? '0'
    return contractTotals(items,rate)
  }, [items, fields, versionQuery.data])

  // 模板里还有分组没覆盖到的变量时，兜底单列一块——宁可多显示，
  // 也不能让某个会被写进合同的变量在核对页上凭空消失。
  const otherKeys = useMemo(() => {
    if (!preview) return []
    return Object.keys(preview.values).filter(
      (key) => !key.startsWith('【') && !CHECK_KNOWN_KEYS.has(key),
    )
  }, [preview])

  const payload = (): ContractDocxDraftPayload | null => {
    if (!customerId) {
      Toast.warning('先选客户：合同抬头是哪一家得先定')
      return null
    }
    if (!subjectId) {
      Toast.warning('先选我方签约主体：这次用哪家公司签')
      return null
    }
    const itemRows: ContractDocxItem[] = items
      .filter((row) => row.产品名称.trim())
      .map((row) => ({
        产品名称: row.产品名称.trim(),
        产品编码: row.产品编码.trim() || null,
        规格型号: row.规格型号.trim() || null,
        不含税单价: row.单价,
        数量: row.数量,
        产品备注: row.产品备注.trim() || null,
      }))
    return {
      draft_id: draftId,
      customer_id: customerId,
      subject_id: subjectId,
      // 编号由后端取（2026-12-07）：前端不再传，避免"页面上的号"和库里不一致
      doc_no: null,
      sign_date: signDate || null,
      quote_version_id: versionId,
      // 明细只要被改过就得整份传：后端分不清"没传"和"传了空"
      items: itemRows.length ? itemRows : null,
      fields: {...fields,...(versionQuery.data?.version?.invoice_type ? {'税点':versionQuery.data.version.invoice_tax_rate??'0'} : {})},
      save_subject_info: saveSubjectInfo,
      save_customer_info: saveCustomerInfo,
    }
  }

  const saveDraft = async () => {
    const body = payload()
    if (!body) return
    setBusy('save')
    try {
      const saved = draftId
        ? await updateContractDraft(draftId, body)
        : await createContractDraft(body)
      void queryClient.invalidateQueries({ queryKey: ['contract-documents'] })
      setDraftId(saved.id)
      setDocNo(saved.doc_no ?? '')
      Toast.success(saved.doc_no ? `草稿已保存，合同编号 ${saved.doc_no}` : '草稿已保存，下次打开可以接着填')
      draftsQuery.refetch()
    } catch (error) {
      Toast.error(error instanceof ApiError ? error.message : '保存草稿失败')
    } finally {
      setBusy(null)
    }
  }

  const runPreview = async () => {
    const body = payload()
    if (!body) return
    setBusy('preview')
    try {
      const result = await previewContractDocx(body)
      setPreview(result)
      setCheckOpen(true)
      if (result.missing.length) {
        Toast.warning(`核对完成，还缺 ${result.missing.length} 项`)
      } else {
        Toast.success('核对完成，未发现缺项')
      }
    } catch (error) {
      Toast.error(error instanceof ApiError ? error.message : '核对失败')
    } finally {
      setBusy(null)
    }
  }

  const exportWord = async () => {
    const body = payload()
    if (!body) return
    // 草稿报价允许选（2026-12-07 主人定：业务上要能先出合同后补审批），
    // 但导出等于把这份价签字画押，所以最后停一下，不静默放过去。
    if (selectedVersionUnsafe && selectedVersion) {
      const statusText =
        VERSION_STATUS_LABEL[selectedVersion.approval_status] ?? selectedVersion.approval_status
      const goOn = await new Promise<boolean>((resolve) => {
        let settled = false
        const finish = (value: boolean) => {
          if (!settled) {
            settled = true
            resolve(value)
          }
        }
        Modal.confirm({
          title: '当前报价版本尚未获批',
          content: `V${selectedVersion.version_no} 审批状态为「${statusText}」，合同将采用该版本的单价和金额。确认使用该版本？`,
          okText: '确认使用该版本',
          cancelText: '回去换一版',
          onOk: () => finish(true),
          onCancel: () => finish(false),
          afterClose: () => finish(false),
        })
      })
      if (!goOn) return
    }
    setBusy('export')
    try {
      const customerName =
        customersQuery.data?.items.find((row) => row.id === customerId)?.name ?? '客户'
      const response = await exportContractDocx(
        body,
        `${docNo.trim() || '待编号'}-${customerName}.docx`,
      )
      // 后端用响应头回报两件事：顺手补了几项客户档案、还有几处红字要人工确认。
      // 读不到就当 0（老接口没这俩头时页面不该报错）。
      const backfilled = Number(response?.headers?.['x-backfilled'] ?? 0)
      const subjectBackfilled = Number(response?.headers?.['x-subject-backfilled'] ?? 0)
      const hints = Number(response?.headers?.['x-contract-hints'] ?? 0)
      const notices = ['合同已生成']
      if (backfilled > 0) notices.push(`顺手把 ${backfilled} 项开票信息补进客户档案（只补空）`)
      if (subjectBackfilled > 0) {
        notices.push(`把 ${subjectBackfilled} 项乙方信息存回主体档案（只补空）`)
      }
      if (hints > 0) notices.push(`还有 ${hints} 处红字要在 Word 里确认`)
      void queryClient.invalidateQueries({ queryKey: ['contract-documents'] })
      Toast.success(notices.join('，'))
      draftsQuery.refetch()
      exportsQuery.refetch()
    } catch (error) {
      Toast.error(error instanceof ApiError ? error.message : '导出失败')
    } finally {
      setBusy(null)
    }
  }

  const loadDraft = (draft: ContractDraft) => {
    setDraftId(draft.id)
    setCustomerId(draft.customer_id)
    setQuoteId(null)
    setSubjectId(draft.subject_id)
    setDocNo(draft.doc_no ?? '')
    setSignDate(draft.sign_date ?? '')
    setFields(draft.fields ?? {})
    setVersionId(draft.quote_version_id)
    setItems(
      (draft.items ?? []).map((row) => ({
        产品名称: row.产品名称 ?? '',
        产品编码: row.产品编码 ?? '',
        规格型号: row.规格型号 ?? '',
        单价: String(row.不含税单价 ?? ''),
        数量: String(row.数量 ?? ''),
        产品备注: row.产品备注 ?? '',
      })),
    )
    setPreview(null)
    Toast.success('已打开草稿')
  }

  useEffect(() => {
    if (!requestedDraft.data || opened.current === requestedId || requestedDraft.isFetching) return
    opened.current = requestedId
    loadDraft(requestedDraft.data)
  }, [requestedId, requestedDraft.data, requestedDraft.isFetching])

  // 明细一旦来自报价版本，就按审批快照锁死：改价改量等于绕过审批（2026-12-07 主人）。
  // 没选报价时（手工起草）才允许手写。
  const itemsLocked = Boolean(versionId)
  if (requestedId > 0 && opened.current !== requestedId) {
    return <div className="page-container">
      {requestedDraft.isError ? '无法打开这份草稿，请核对访问权限' : '正在打开合同草稿…'}
      <Button onClick={() => navigate('/documents')}>返回合同管理</Button>
    </div>
  }

  const patchItem = (index: number, patch: Partial<ItemDraft>) => {
    setItems((rows) => rows.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  }

  const setField = (key: string, value: string) => {
    setFields((prev) => ({ ...prev, [key]: value }))
  }

  return (
    // 2026-12-08 主人：这页是独立路由（新开页），不是侧栏弹窗，铺满整幅。
    // 原来收窄到 1200 是怕宽屏下明细表 8 列被拉太开；真要管列宽应该在表格
    // 列上定 width，而不是把整页挤窄、两侧留一大片灰底。
    <div className="page-container">
      <PageHeader
        title="生成合同"
        accentKey="documents"
        subtitle="蓝色字段自动填入，灰色字段需手动填写，保存并核对后可导出 Word"
        extra={
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
            <Button theme="borderless" onClick={() => navigate('/documents')}>返回合同管理</Button>
            <Button theme="borderless" loading={busy === 'save'} onClick={saveDraft}>
              {draftId ? '保存草稿' : '存为草稿'}
            </Button>
            <Button theme="borderless" loading={busy === 'preview'} onClick={runPreview}>
              核对
            </Button>
            <Button theme="outline" type="primary" loading={busy === 'export'} onClick={exportWord}>
              导出 Word
            </Button>
          </div>
        }
      />

      {/* 草稿入口：只有真的存过才显示，避免新单子上来一堆空控件 */}
      {(draftsQuery.data?.items.length ?? 0) > 0 && (
        <div className="card-block" style={{ marginBottom: 12, padding: '10px 16px' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 13, color: 'var(--crm-text-2)' }}>已有草稿</span>
            <Select
              placeholder="选一份接着填"
              style={{ width: 320 }}
              optionList={(draftsQuery.data?.items ?? []).map((row) => ({
                value: row.id,
                label: `${row.doc_no ?? '待编号'} · ${row.customer_name ?? ''}${
                  row.last_exported_at ? ' · 已导出' : ''
                }`,
              }))}
              onChange={(value) => {
                const draft = draftsQuery.data?.items.find((row) => row.id === Number(value))
                if (draft) loadDraft(draft)
              }}
            />
            {draftId && (
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                当前编辑的草稿 #{draftId}
              </span>
            )}
          </div>
        </div>
      )}

      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <SectionCard title={<StepHead step={1} tone="blue" title="合同抬头" />}>
          <div style={GRID_2}>
            <Field label="客户" required>
              <Select
                filter
                remote
                showClear
                placeholder="搜客户名称"
                style={{ width: '100%' }}
                loading={customersQuery.isLoading}
                // 2026-12-07：客户按数据范围过滤（业务员只看到自己负责的），
                // 搜不到时得说清是"没这个客户"还是"这个客户不归你"。
                emptyContent={
                  customersQuery.isLoading
                    ? '正在取客户…'
                    : '没有匹配的客户（这里只列出你负责的客户）'
                }
                value={customerId ?? undefined}
                optionList={(customersQuery.data?.items ?? []).map((row) => ({
                  value: row.id,
                  label: row.name,
                }))}
                onSearch={(text) => setCustomerKeyword(text)}
                onChange={(value) => {
                  // 换客户必须把下游清掉：否则会出现"客户是 A、报价是 B 的"串台。
                  // 放在事件里而不是 effect 里，是为了不触发一轮多余渲染。
                  setCustomerId(value ? Number(value) : null)
                  setQuoteId(null)
                  setVersionId(null)
                  setItems([])
                  setPreview(null)
                  // 上一家手填的开票信息也要清：否则 A 家的税号会留在 B 家的合同上
                  setFields((prev) => {
                    const next = { ...prev }
                    CUSTOMER_FIELDS.forEach((row) => delete next[row.key])
                    return next
                  })
                }}
              />
            </Field>
            <Field label="我方签约主体" required>
              <Select
                filter
                placeholder={
                  subjectsQuery.data?.length ? '选择签约主体' : '请先在设置中添加签约主体'
                }
                style={{ width: '100%' }}
                loading={subjectsQuery.isLoading}
                value={subjectId ?? undefined}
                optionList={(subjectsQuery.data ?? []).map((row) => ({
                  value: row.id,
                  label: row.short_name ? `${row.short_name}（${row.name}）` : row.name,
                }))}
                onChange={(value) => {
                  setSubjectId(Number(value))
                  // 换主体时清掉上一家现填的三项，否则会把 A 家的地址带到 B 家合同上
                  setFields((prev) => {
                    const next = { ...prev }
                    SUBJECT_INFO_FIELDS.forEach((row) => delete next[row.key])
                    return next
                  })
                }}
              />
            </Field>
            {currentSubject && missingSubjectInfo.length > 0 && (
              <div
                style={{
                  gridColumn: '1 / -1',
                  padding: '12px 14px',
                  borderRadius: 8,
                  background: 'var(--crm-warning-soft, #fffbe6)',
                  border: '1px solid var(--crm-warning-line, #ffe58f)',
                }}
              >
                <div style={{ fontSize: 13, marginBottom: 10, lineHeight: 1.6 }}>
                  「{currentSubject.name}」的档案里缺{' '}
                  <b>{missingSubjectInfo.map((row) => row.label).join('、')}</b>
                  ，请补齐后再导出合同
                </div>
                <div style={GRID_2}>
                  {missingSubjectInfo.map((row) => (
                    <Field key={row.key} label={row.label} required>
                      <Input
                        value={fields[row.key] ?? ''}
                        placeholder={row.placeholder}
                        onChange={(value) => setField(row.key, value)}
                      />
                    </Field>
                  ))}
                </div>
                <Checkbox
                  checked={saveSubjectInfo}
                  onChange={(e) => setSaveSubjectInfo(Boolean(e.target.checked))}
                  style={{ marginTop: 10 }}
                >
                  <span style={{ fontSize: 13 }}>
                    补充至主体档案（仅填写空白字段）
                  </span>
                </Checkbox>
              </div>
            )}
            <Field label="合同编号" hint="系统自动生成，不会重号">
              <div
                style={{
                  height: 32,
                  display: 'flex',
                  alignItems: 'center',
                  padding: '0 12px',
                  borderRadius: 6,
                  background: 'var(--crm-fill-quiet, #f7f8fa)',
                  border: '1px solid var(--crm-border, #eef0f4)',
                  fontSize: 13,
                  fontVariantNumeric: 'tabular-nums',
                  color: docNo ? 'var(--crm-text-1)' : 'var(--crm-text-3)',
                }}
              >
                {docNo || '保存草稿后自动生成'}
              </div>
            </Field>
            <Field label="签订日期">
              <DatePicker
                type="date"
                style={{ width: '100%' }}
                value={signDate}
                onChange={(value) => setSignDate(fmtDate(value as Date | Date[]))}
              />
            </Field>
          </div>
        </SectionCard>

        <SectionCard
          title={<StepHead step={2} tone="purple" title="客户开票信息" />}
          extra={
            <HelpTip
              forLabel="客户开票信息"
              text="请根据客户开票资料填写以下信息"
            />
          }
        >
          <div style={GRID_2}>
            {CUSTOMER_FIELDS.map((row, index) => {
              const archive = customerArchiveValue(customerDetailQuery.data, row.key)
              return (
                <div
                  key={row.key}
                  // 三项放两列会剩一个空格，最后一项占满整行，右侧不留半截空白
                  style={
                    index === CUSTOMER_FIELDS.length - 1 ? { gridColumn: '1 / -1' } : undefined
                  }
                >
                  <Field
                    label={row.label}
                    required
                    hint={archive ? '客户档案已带出，可直接改' : '客户档案未登记，请手动填写'}
                  >
                    <Input
                      value={fields[row.key] ?? archive}
                      placeholder={row.placeholder}
                      onChange={(value) => setField(row.key, value)}
                    />
                  </Field>
                </div>
              )
            })}
          </div>
          <Checkbox
            checked={saveCustomerInfo}
            onChange={(e) => setSaveCustomerInfo(Boolean(e.target.checked))}
            style={{ marginTop: 12 }}
          >
            <span style={{ fontSize: 13 }}>
              补充至客户档案（仅填写空白字段）
            </span>
          </Checkbox>
        </SectionCard>

        <SectionCard
          title={<StepHead step={3} tone="orange" title="产品明细" />}
          extra={
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              已导入该报价版本的审批快照，单价和数量已锁定
            </span>
          }
        >
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 12 }}>
            <Select
              placeholder={customerId ? '选报价单' : '先选客户'}
              disabled={!customerId}
              style={{ width: 260 }}
              loading={quotesQuery.isLoading}
              // 2026-12-07：空态要分清「真没有」和「有但你看不到」。
              // 草稿报价是私密的（只有创建人可见），一律说「没有报价单」会把人带偏——
              // 主人就是拿着刘涛账号找张海涛的草稿，以为数据丢了。
              emptyContent={
                quotesQuery.isError ? (
                  '报价没取到，刷新一下再试'
                ) : quotesQuery.isLoading ? (
                  '正在加载客户报价…'
                ) : (
                  <div style={{ padding: '4px 2px', fontSize: 12, lineHeight: 1.7 }}>
                    该客户暂无可查看的报价
                    <br />
                    （草稿状态的报价，只有创建人自己看得到）
                  </div>
                )
              }
              value={quoteId ?? undefined}
              // 单号后面挂单据状态：草稿单不能默认当成能签的价
              optionList={(quotesQuery.data?.items ?? []).map((row) => ({
                value: row.id,
                label: `${row.quote_no ?? `报价编号 ${row.id}`} · ${QUOTE_STATUS_LABEL[row.status] ?? row.status}`,
              }))}
              onChange={(value) => {
                setQuoteId(Number(value))
                setVersionId(null)
                setPreview(null)
              }}
            />
            <Select
              placeholder={quoteId ? '选版本' : '先选报价单'}
              disabled={!quoteId}
              style={{ width: 200 }}
              loading={versionsQuery.isLoading}
              value={versionId ?? undefined}
              // 2026-12-07 主人：只有一版就别造「V1」这个概念，直接写状态。
              // 多版时带版本号 + 当前/历史标记——历史版不藏，但得让人一眼看出它不是最新的。
              optionList={(versionsQuery.data ?? []).map((row) => {
                const status =
                  VERSION_STATUS_LABEL[row.approval_status] ?? row.approval_status
                const list = versionsQuery.data ?? []
                if (list.length <= 1) return { value: row.id, label: status }
                const role = row.id === currentVersionId ? '当前' : '历史版'
                return { value: row.id, label: `V${row.version_no} · ${status}（${role}）` }
              })}
              onChange={(value) => setVersionId(Number(value))}
            />
            <span style={{ flex: 1 }} />
            <Button
              disabled={itemsLocked}
              onClick={() => setItems((rows) => [...rows, { ...EMPTY_ITEM }])}
            >
              加一行
            </Button>
          </div>

          {hiddenLatestVersion && (
            <div
              style={{
                marginBottom: 12,
                padding: '10px 14px',
                borderRadius: 8,
                fontSize: 13,
                lineHeight: 1.6,
                background: 'var(--crm-fill-quiet, #f7f8fa)',
                border: '1px solid var(--crm-border, #eef0f4)',
                color: 'var(--crm-text-2)',
              }}
            >
              该报价有更新的草稿版本，提交审批前仅创建人可见
              {selectedVersion && isVersionSafe(selectedVersion) && (
                <> 该版本已获批并发送给客户，可用于生成合同</>
              )}
            </div>
          )}

          {selectedVersionUnsafe && selectedVersion && (
            <div
              style={{
                marginBottom: 12,
                padding: '10px 14px',
                borderRadius: 8,
                fontSize: 13,
                lineHeight: 1.6,
                background: 'var(--crm-warning-soft, #fffbe6)',
                border: '1px solid var(--crm-warning-line, #ffe58f)',
                color: 'var(--crm-text-1)',
              }}
            >
              当前版本 <b>V{selectedVersion.version_no}</b>，审批状态为
              <b>「{VERSION_STATUS_LABEL[selectedVersion.approval_status] ?? selectedVersion.approval_status}」</b>
              。合同将采用该版本价格，请核实或选择已获批版本
            </div>
          )}

          <div style={ITEM_HEAD}>
            <span>产品名称</span>
            <span>产品编码</span>
            <span>规格型号</span>
            <span>单价（不含税）</span>
            <span>数量</span>
            <span style={{ textAlign: 'right' }}>金额</span>
            <span>备注</span>
            <span />
          </div>
          {items.length === 0 && (
            <div style={{ padding: '18px 0', fontSize: 13, color: 'var(--crm-text-3)' }}>
              暂无明细，请选择报价版本导入或手动添加
            </div>
          )}
          {items.map((row, index) => (
            <div style={ITEM_ROW} key={index}>
              <Input
                size="small"
                style={ITEM_INPUT}
                disabled={itemsLocked}
                value={row.产品名称}
                onChange={(value) => patchItem(index, { 产品名称: value })}
              />
              <Input
                size="small"
                style={ITEM_INPUT}
                disabled={itemsLocked}
                value={row.产品编码}
                onChange={(value) => patchItem(index, { 产品编码: value })}
              />
              <Input
                size="small"
                style={ITEM_INPUT}
                disabled={itemsLocked}
                value={row.规格型号}
                onChange={(value) => patchItem(index, { 规格型号: value })}
              />
              <Input
                size="small"
                style={ITEM_INPUT}
                disabled={itemsLocked}
                value={row.单价}
                onChange={(value) => patchItem(index, { 单价: value })}
              />
              <Input
                size="small"
                style={ITEM_INPUT}
                disabled={itemsLocked}
                value={row.数量}
                onChange={(value) => patchItem(index, { 数量: value })}
              />
              <span style={{ fontSize: 13, textAlign: 'right' }}>
                {money(toNumber(row.单价) * toNumber(row.数量))}
              </span>
              {itemsLocked ? (
                <span style={{ fontSize: 13, color: 'var(--crm-text-2)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {row.产品备注 || '—'}
                </span>
              ) : (
                <Input
                  size="small"
                  style={ITEM_INPUT}
                  value={row.产品备注}
                  onChange={(value) => patchItem(index, { 产品备注: value })}
                />
              )}
              {itemsLocked ? (
                <span />
              ) : (
                <Button
                  theme="borderless"
                  size="small"
                  type="danger"
                  onClick={() => setItems((rows) => rows.filter((_, i) => i !== index))}
                >
                  删
                </Button>
              )}
            </div>
          ))}

          <div style={TOTAL_ROW}>
            <span>
              合计数量 <strong>{totals.qty}</strong>
            </span>
            <span>
              不含税 <strong>{money(totals.subtotal)}</strong>
            </span>
            <span>
              税费 <strong>{money(totals.tax)}</strong>
            </span>
            <span>
              含税总价 <strong>{money(totals.total)}</strong>
            </span>
          </div>
        </SectionCard>

        <SectionCard
          title={<StepHead step={4} tone="green" title="开票税率" />}
          extra={
            <HelpTip
              forLabel="开票税率"
              text="税费按不含税合计乘以税率计算，仅影响明细表税费栏，生产天数、包装、公差等红字内容请在导出后补充"
            />
          }
        >
          {versionQuery.data?.version?.invoice_type && <p>已继承报价：{versionQuery.data.version.invoice_type_label}，税点 {versionQuery.data.version.invoice_tax_rate}%。税费按原不含税明细计算一次；修改请回报价新建版本</p>}
          <div style={GRID_2}>
            {RISK_FIELDS.map((row) => (
              <Field key={row.key} label={row.label} required hint={row.hint}>
                <Input
                  style={{ width: '100%' }}
                  value={versionQuery.data?.version?.invoice_type ? versionQuery.data.version.invoice_tax_rate ?? '0' : fields[row.key] ?? ''}
                  disabled={Boolean(versionQuery.data?.version?.invoice_type)}
                  placeholder={row.placeholder}
                  onChange={(value) => setField(row.key, value)}
                />
              </Field>
            ))}
          </div>
        </SectionCard>

        <SideSheet
          title="导出前核对"
          visible={checkOpen && preview !== null}
          onCancel={() => setCheckOpen(false)}
          width={860}
          footer={
            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <Button onClick={() => setCheckOpen(false)}>返回修改</Button>
              <Button
                theme="solid"
                type="primary"
                loading={busy === 'export'}
                onClick={() => {
                  setCheckOpen(false)
                  void exportWord()
                }}
              >
                导出 Word
              </Button>
            </div>
          }
        >
          {preview && (
            <>
              {preview.missing.length > 0 && (
                <div
                  style={{
                    marginBottom: 14,
                    padding: '10px 12px',
                    border: '1px solid rgba(212, 56, 13, 0.35)',
                    borderRadius: 8,
                    background: 'rgba(212, 56, 13, 0.04)',
                    fontSize: 13,
                  }}
                >
                  还缺 {preview.missing.length} 项：「{preview.missing.join('、')}」，可在表单中补充，或导出后在 Word 中补充红字内容
                </div>
              )}
              <CheckOverview preview={preview} itemCount={items.length} />

              {CHECK_GROUPS.map((group) => (
                <CheckGroup
                  key={group.title}
                  title={group.title}
                  keys={group.keys}
                  hint={group.hint}
                  danger={group.danger}
                  preview={preview}
                />
              ))}

              {otherKeys.length > 0 && (
                <CheckGroup
                  title="其他（模板里的其余变量）"
                  keys={otherKeys}
                  preview={preview}
                />
              )}
            </>
          )}
        </SideSheet>

        {/* 历史导出：文件下到本机就脱离系统了，这里按客户留一份可再下载的底。 */}
        {(exportsQuery.data?.items.length ?? 0) > 0 && (
          <SectionCard title={<span className="ds-head"><span className="ds-icon tone-teal"><IconFile size="small" /></span><span className="ds-head-title">客户合同导出记录</span></span>}>
            <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 8 }}>
              每次导出均保留原件，后续修改不影响已导出的文件
            </div>
            <Table
              rowKey="id"
              size="small"
              pagination={false}
              dataSource={exportsQuery.data?.items ?? []}
              columns={[
                {
                  title: '导出时间',
                  dataIndex: 'created_at',
                  width: 160,
                  render: (value: string | null) =>
                    value ? new Date(value).toLocaleString('zh-CN') : '—',
                },
                { title: '合同编号', dataIndex: 'doc_no', width: 150 },
                {
                  title: '含税总价',
                  dataIndex: 'total_with_tax',
                  width: 120,
                  align: 'right',
                  render: (value: string | null) => (value ? `¥${value}` : '—'),
                },
                { title: '明细行', dataIndex: 'item_count', width: 80, align: 'right' },
                {
                  title: '导出时红字',
                  dataIndex: 'pending_red_hints',
                  width: 110,
                  align: 'right',
                  render: (value: number) =>
                    value > 0 ? (
                      <span style={{ color: 'var(--crm-danger, #d4380d)' }}>{value} 处待确认</span>
                    ) : (
                      <span style={{ color: 'var(--crm-success, #237804)' }}>已填满</span>
                    ),
                },
                { title: '经办人', dataIndex: 'creator_name', width: 100, render: (v: string | null) => v ?? '—' },
                {
                  title: '操作',
                  width: 90,
                  render: (_: unknown, row: ContractExport) => (
                    <Button
                      size="small"
                      onClick={() =>
                        downloadContractExport(row).catch((error: unknown) =>
                          Toast.error(error instanceof ApiError ? error.message : '下载失败'),
                        )
                      }
                    >
                      下载
                    </Button>
                  ),
                },
              ]}
            />
          </SectionCard>
        )}
      </div>
    </div>
  )
}

const GRID_2: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(2, minmax(260px, 1fr))',
  gap: 14,
}

//: 明细表列宽：名称和备注给宽，数字列收窄，删除按钮固定 44px。
//: 表头和每一行共用这一套，输入框才会和表头逐列对齐（2026-12-07 主人截图指出）。
const ITEM_COLUMNS = '1.7fr 0.9fr 1fr 0.92fr 0.72fr 1.15fr 1.2fr 44px'

const ITEM_HEAD: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: ITEM_COLUMNS,
  gap: 8,
  alignItems: 'center',
  // 与其他表格表头统一：近黑 700 13.5px、纯白底、只留一条底线（2026-12-24）
  fontSize: 13.5,
  fontWeight: 700,
  color: '#0b1017',
  padding: '11px 10px',
  whiteSpace: 'nowrap',
  background: 'var(--crm-surface, #fff)',
  borderBottom: '1px solid #d5dbe4',
  borderRadius: 0,
}

const ITEM_ROW: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: ITEM_COLUMNS,
  gap: 8,
  alignItems: 'center',
  fontSize: 13,
  padding: '5px 10px',
  borderBottom: '1px solid var(--crm-border, #eef0f4)',
}

//: 行内输入框：不吃 grid 的最小宽度，老老实实按列宽撑满。
const ITEM_INPUT: CSSProperties = { width: '100%', minWidth: 0 }

const TOTAL_ROW: CSSProperties = {
  display: 'flex',
  justifyContent: 'flex-end',
  alignItems: 'center',
  gap: 28,
  flexWrap: 'wrap',
  fontSize: 13,
  marginTop: 4,
  padding: '10px 10px 2px',
  borderTop: '1px solid var(--crm-border, #eef0f4)',
}

/** 来源标记：蓝=系统带的，灰=自己填的，红=还空着。 */
function SourceTag({ source }: { source: string }) {
  const tone: TagTone =
    source === '客户档案' || source === '主体档案' || source === '计算'
      ? 'blue'
      : source === '待填'
        ? 'red'
        : 'grey'
  const label =
    source === '客户档案'
      ? '客户档案'
      : source === '主体档案'
        ? '主体档案'
        : source === '计算'
          ? '公式算出'
          : source === '待填'
            ? '待填'
            : '手填'
  return <StatusDot tone={tone} label={label} />
}

function Field({
  label,
  required,
  hint,
  children,
}: {
  label: string
  required?: boolean
  hint?: string
  children: ReactNode
}) {
  return (
    <label style={{ display: 'block' }}>
      <span style={{ display: 'block', fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 4 }}>
        {label}
        {required && <span style={{ color: 'var(--crm-danger, #d4380d)', marginLeft: 2 }}>*</span>}
      </span>
      {children}
      {hint && (
        <span style={{ display: 'block', fontSize: 12, color: 'var(--crm-text-3)', marginTop: 3 }}>
          {hint}
        </span>
      )}
    </label>
  )
}

/**
 * 核对页顶部汇总（2026-12-07，用户要"系统都自动代入了哪些"的一览）。
 *
 * 三件事必须一眼能看到，否则业务员还是得逐行扫表：
 * 1. 系统替他填了几项、他自己填了几项、还缺几项；
 * 2. 明细几行；
 * 3. 金额自洽不自洽——不含税 + 税费 必须等于含税总价，差一分都标红。
 *    这条是纯前端重算，**故意不复用后端的数**：两边算出来一样才说明没算错，
 *    复用同一份结果等于自己证明自己。
 */
function CheckOverview({
  preview,
  itemCount,
}: {
  preview: ContractDocxPreview
  itemCount: number
}) {
  let auto = 0
  let calc = 0
  let manual = 0
  for (const [key, value] of Object.entries(preview.values)) {
    if (key.startsWith('【') || !value) continue
    const source = preview.sources[key]
    if (source === '客户档案' || source === '主体档案') auto += 1
    else if (source === '计算') calc += 1
    else manual += 1
  }

  const subtotal = moneyToNumber(preview.values['不含税总金额'])
  const tax = moneyToNumber(preview.values['税费金额'])
  const total = moneyToNumber(preview.values['合同总价'])
  const amountOk = Math.abs(subtotal + tax - total) < 0.005

  return (
    <div
      style={{
        background: 'rgba(0, 0, 0, 0.03)',
        borderRadius: 8,
        padding: '10px 14px',
        marginBottom: 16,
      }}
    >
      <div style={{ display: 'flex', gap: 18, flexWrap: 'wrap', fontSize: 13 }}>
        <span>
          系统自动带入 <b>{auto + calc}</b> 项（档案 {auto} · 公式 {calc}）
        </span>
        <span>
          已填写 <b>{manual}</b> 项
        </span>
        <span>
          明细 <b>{itemCount}</b> 行
        </span>
        <span
          style={{
            color: preview.missing.length
              ? 'var(--crm-danger, #d4380d)'
              : 'var(--crm-success, #237804)',
          }}
        >
          还缺 <b>{preview.missing.length}</b> 项
        </span>
      </div>
      <div
        style={{
          marginTop: 6,
          fontSize: 12,
          color: amountOk ? 'var(--crm-text-3)' : 'var(--crm-danger, #d4380d)',
        }}
      >
        金额自查：不含税 {money(subtotal)} + 税费 {money(tax)} = {money(total)}
        {amountOk ? '　✓ 对得上' : '　✗ 对不上，先别导出'}
      </div>
    </div>
  )
}

/** 一组核对项：小标题 + 说明 + 三列表格（项目 / 来源 / 将写入的值）。 */
function CheckGroup({
  title,
  keys,
  hint,
  danger,
  preview,
}: {
  title: string
  keys: string[]
  hint?: string
  danger?: boolean
  preview: ContractDocxPreview
}) {
  const rows = keys
    .filter((key) => key in preview.values)
    .map((key) => ({
      key,
      name: key,
      value: preview.values[key] ?? '',
      source: preview.sources[key] ?? '计算',
    }))
  if (!rows.length) return null

  return (
    <div
      style={{
        marginBottom: 16,
        padding: danger ? '10px 12px' : undefined,
        border: danger ? '1px solid rgba(212, 56, 13, 0.35)' : undefined,
        borderRadius: danger ? 8 : undefined,
        background: danger ? 'rgba(212, 56, 13, 0.04)' : undefined,
      }}
    >
      <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 4 }}>{title}</div>
      {hint && (
        <div
          style={{
            fontSize: 12,
            color: danger ? 'var(--crm-danger, #d4380d)' : 'var(--crm-text-3)',
            marginBottom: 6,
          }}
        >
          {hint}
        </div>
      )}
      <Table
        rowKey="key"
        size="small"
        pagination={false}
        dataSource={rows}
        columns={[
          { title: '项目', dataIndex: 'name', width: 170 },
          {
            title: '来源',
            dataIndex: 'source',
            width: 110,
            render: (source: string) => <SourceTag source={source} />,
          },
          {
            title: '将写入合同的值',
            dataIndex: 'value',
            render: (value: string) =>
              value ? value : <span style={{ color: 'var(--crm-danger, #d4380d)' }}>（空）</span>,
          },
        ]}
      />
    </div>
  )
}
