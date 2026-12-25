import CreateQuoteDialog from '../quote/CreateQuoteDialog'
import { PurchaseTags, useSignals } from '../order/PurchaseSignals'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { formatBeijingTime } from '../../shared/beijing-time'
import { UNRATED_OPTION, customerLevelValue, customerLevelPayload, customerLevelLabel, withCurrentCustomerLevel } from '../../shared/customer-level'
import { displayCustomerSource } from '../../shared/customer-source'
import { Fragment, useEffect, useState, type CSSProperties } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, Checkbox, Dropdown, Input, Modal, Popconfirm, Radio, RadioGroup, Select, SideSheet, Table, Tabs, Tag, TextArea, Toast } from '@douyinfe/semi-ui'
import { IconAIEditLevel1, IconFile, IconHistogram, IconMore, IconRefresh } from '@douyinfe/semi-icons'

import {
  attachCustomerTags,
  claimCustomer,
  createContact,
  deduplicateContacts,
  listCustomers,
  deleteContact,
  deleteCustomer,
  detachCustomerTag,
  getCustomer,
  getCustomerMergePreview,
  getCustomerTransactionPrices,
  listContacts,
  listTags,
  mergeCustomers,
  openDuplicateCases,
  releaseCustomerToPool,
  refreshContactWecom,
  listCustomerWecomRemarks,
  refreshWecomContactDirect,
  setContactWecomRemarkShared,
  transferCustomer,
  addCustomerFollowers,
  removeCustomerFollower,
  updateContact,
  updateCustomer,
  type ContactDuplicateMatch,
  type CustomerPayload,
  type HistoricalTransactionPrice,
  type DocumentTransfer,
} from '../../shared/api/customer'
import { listWeComCompanyContacts, listWeComLinkedContacts, unlinkWeComCustomer, type WeComLinkedContact } from '../../shared/api/wecom'
import { listUsers, type SystemUser } from '../../shared/api/system'
import { ApiError } from '../../shared/api/client'
import { listDictionaries } from '../../shared/api/settings'
import { getCustomerTimeline, listFollowups, type FollowUp } from '../../shared/api/followup'
import CustomerOrders from './CustomerOrders'
import { listShipments, type Shipment } from '../../shared/api/shipment'
import { listQuotes, type Quote } from '../../shared/api/quote'
import UserSearchSelect from '../../shared/components/UserSearchSelect'
import { usePermissions } from '../../shared/hooks/permissions'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useAuthStore } from '../../shared/store/auth'
import type { Contact, ContactWecomRemark } from '../../shared/types'
import MaskedContact, { maskPhone, maskWechat } from '../../shared/components/MaskedContact'
import { useNotePrompt } from '../../shared/components/NotePromptModal'
import DetailHeader from '../../shared/components/DetailHeader'
import HelpTip from '../../shared/components/HelpTip'
import SectionCard from '../../shared/components/SectionCard'
import ContractDocsPanel from '../../shared/components/ContractDocsPanel'
import AgentInsight from '../../shared/components/AgentInsight'
import { agentCustomerSummary, agentFollowupSuggestion } from '../../shared/api/agent'
import FollowUpModal from '../common/FollowUpModal'
import FollowUpAttachmentsButton from '../common/FollowUpAttachmentsButton'
import Timeline from '../common/Timeline'
import AttachmentPanel from '../common/AttachmentPanel'
import DecisionMakerCard from '../common/DecisionMakerCard'
import FormLabel from '../../shared/components/FormLabel'
import BlockedHint from '../../shared/components/BlockedHint'
import GuardedButton from '../../shared/components/GuardedButton'
// 金额一律带**实际币种**（第九批 §9.9）：这几张表原来都写死 `¥`，
// 同一客户同时有 CNY / USD 订单时，旁边那张表显示的就是错的。
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'
import EmptyState from '../../shared/components/EmptyState'
import PageLoading from '../../shared/components/PageLoading'
import './customer-followers.css'
import './customer-quote-history.css'

/** 货值副行：没核价时直说是哪种情况（无/待核/异常），有语义色但不占一整列。 */
const AMOUNT_LABEL_TEXT: Record<string, string> = {
  no_price: '无价',
  pending: '待核',
  anomaly: '异常',
}
const AMOUNT_SUB_COLOR: Record<string, string> = {
  no_price: 'var(--crm-text-3)',
  pending: 'var(--crm-warning, #d97706)',
  anomaly: 'var(--crm-error, #dc2626)',
}

const TABS = [
  { tab: '概览', itemKey: 'overview' },
  { tab: '联系人', itemKey: 'contacts' },
  { tab: '跟进', itemKey: 'followups' },
  { tab: '报价', itemKey: 'quotes' },
  { tab: '订单', itemKey: 'orders' },
  { tab: '文件', itemKey: 'files' },
  { tab: '日志', itemKey: 'logs' },
]

/** 客户档案上的联系方式：后端已脱敏的保持原样，有权限的也默认打码。 */
function maskOwn(value: string | null | undefined, mask: (v?: string | null) => string) {
  if (!value) return '-'
  if (value.includes('*') || value.includes('＊')) return value
  return mask(value)
}

function Field({
  label,
  value,
  hideIfEmpty,
  hint,
  className,
  style,
}: {
  label: string
  value: string
  hideIfEmpty?: boolean
  /** 值下面单独一行的提示，例如“已到约定时间”；不要塞进值里挤换行。 */
  hint?: string
  className?: string
  style?: CSSProperties
}) {
  // 空值不渲染：客户卡片有十几个字段，实测一半都是「-」，
  // 全铺出来既让人以为资料残缺，也把真有内容的字段淹掉了。
  // 只有名称/类型/国家这类**总该有值**的字段才不加这个开关。
  if (hideIfEmpty && (value == null || value === '' || value === '-')) return null
  const isEmpty = value === '未填写' || value === '-'
  return (
    <div className={className ? `customer-field ${className}` : 'customer-field'} style={style}>
      <span className="customer-field__label">{label}</span>
      <span className={isEmpty ? 'customer-field__value is-muted' : 'customer-field__value'}>
        {value}
        {hint && <span className="customer-field__hint">{hint}</span>}
      </span>
    </div>
  )
}

export default function CustomerDetailPage() {
  const params = useParams()
  const customerId = Number(params.id)
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const currentUser = useAuthStore((state) => state.user)
  const tabParam = searchParams.get('tab')
  const requestedTab = tabParam === 'shipments' ? 'orders' : tabParam
  const activeKey = TABS.some((tab) => tab.itemKey === requestedTab) ? requestedTab! : 'overview'
  const orderParam = searchParams.get('jst_order')
  const showShipments = activeKey === 'orders'
  const shipmentOrder = showShipments && orderParam && /^[1-9][0-9]{0,18}$/.test(orderParam)
    ? orderParam : undefined
  const openTab = (key: string) => setSearchParams((previous) => {
    const next = new URLSearchParams(previous)
    next.set('tab', key)
    if (key === 'orders') next.delete('jst_order')
    return next
  })
  // 详情页业务表使用服务端分页：50 条一页，第 51 条在第 2 页、第 101 条在第 3 页。
  // 切换客户必须回到第 1 页，否则会停在上一家客户的页码上，看到空页。
  const [listPageSize, setListPageSize] = useRememberedPageSize(50)
  const [followupPage, setFollowupPage] = useState(1)
  const [quotePage, setQuotePage] = useState(1)
  const [shipmentPage, setShipmentPage] = useState(1)
  useEffect(() => {
    setFollowupPage(1)
    setQuotePage(1)
  }, [customerId])
  useEffect(() => setShipmentPage(1), [customerId, shipmentOrder])
  // 跟进表七列是这套详情页里最宽的一张表：1440 卡内 1130 放得下，1024 卡内 699 放不下，
  // 不做窄屏分档就会在 1024 弹一条横向滚动条、「附件」只剩半个字（2026-11-19 实拍）。
  // 这里只做"读窗口宽度"，不做路由级适配：改宽度时重算列宽即可。
  const [viewportWidth, setViewportWidth] = useState(() => (typeof window === 'undefined' ? 1440 : window.innerWidth))
  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setViewportWidth(window.innerWidth)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  /* 公海「释放」被履约拦住时那次例外释放，原来用 window.prompt 追问原因 */
  const notePrompt = useNotePrompt()
  const narrowScreen = viewportWidth < 1200
  const [contactModal, setContactModal] = useState(false)
  const [contactForm, setContactForm] = useState<Partial<Contact>>({ name: '', wangwang: '', alibaba: '' })
  /** 正在编辑的联系人；null = 新建。标题与提交目标都按它切换。 */
  const [contactEditing, setContactEditing] = useState<Contact | null>(null)
  /* 「查看全部」的企微备注侧栏：一个联系人可能有好几个人各填各的，
     窄列里全平铺会变成一堵墙，所以明细放侧栏，单元格只留摘要。 */
  const [wecomSheet, setWecomSheet] = useState<{
    contactId: number
    name: string
    remarks: ContactWecomRemark[]
  } | null>(null)
  // 新建联系人时的查重结果；null = 还没查过
  const [contactDupes, setContactDupes] = useState<ContactDuplicateMatch[] | null>(null)
  const [ratingModal, setRatingModal] = useState(false)
  const [rating, setRating] = useState<string>(UNRATED_OPTION.value)
  const [editModal, setEditModal] = useState(false)
  const [editForm, setEditForm] = useState<CustomerPayload>({ name: '' })
  // 客户档案上的手机/微信/旺旺/邮箱是否被脱敏；脱敏时不回填、不提交，
  // 避免把星号写回库里（联系人的编辑已经按同一原则处理）。
  const [editContactMasked, setEditContactMasked] = useState(false)
  const [transferCustomerId, setTransferCustomerId] = useState<number | null>(null)
  const [followersVisible, setFollowersVisible] = useState(false)
  const [followerToAdd, setFollowerToAdd] = useState<number | undefined>(undefined)
  const transferModal = transferCustomerId === customerId
  const [transferTo, setTransferTo] = useState<SystemUser | null>(null)
  const [transferFrom, setTransferFrom] = useState<{ user_id: number; name: string } | null>(null)
  const [transferSearch, setTransferSearch] = useState('')
  const [transferKeyword, setTransferKeyword] = useState('')
  const [transferReceipt, setTransferReceipt] = useState<{ customerId: number; ownerName: string; documents?: DocumentTransfer } | null>(null)
  useEffect(() => {
    const timer = setTimeout(() => setTransferKeyword(transferSearch.trim()), 250)
    return () => clearTimeout(timer)
  }, [transferSearch])
  const [followupVisible, setFollowupVisible] = useState(false)
  const [duplicateCaseCount, setDuplicateCaseCount] = useState(0)

  // 标签与合并（03-API §7）
  const [tagPickerOpen, setTagPickerOpen] = useState(false)
  const [pendingTagIds, setPendingTagIds] = useState<number[]>([])
  const [mergeModal, setMergeModal] = useState(false)
  const [mergeTarget, setMergeTarget] = useState<number | null>(null)
  const [mergeKeyword, setMergeKeyword] = useState('')
  const [mergeReason, setMergeReason] = useState('')
  //: 冲突处理口径：`{customer_price: 'keep_target'}`。合并不可逆，
  //: 这种"两边各有一个价"的事必须人先选，不能由代码默默挑一个。
  const [mergeResolutions, setMergeResolutions] = useState<Record<string, string>>({})

  const tagsQuery = useQuery({ queryKey: ['tags'], queryFn: () => listTags(false) })

  // 人工选择合并目标仍可用姓名搜索个人客户。
  const mergeCandidatesQuery = useQuery({
    queryKey: ['merge-candidates', mergeKeyword],
    queryFn: () => listCustomers({ keyword: mergeKeyword.trim(), page: 1, page_size: 20 }),
    enabled: mergeModal && mergeKeyword.trim().length > 0,
  })

  // 选定目标客户后自动拉"会跟着走什么、有什么冲突"——合并前必须让人看到这一页
  const mergePreviewQuery = useQuery({
    queryKey: ['merge-preview', customerId, mergeTarget],
    queryFn: () => getCustomerMergePreview(customerId, mergeTarget!),
    enabled: mergeModal && Boolean(mergeTarget),
  })
  const mergePreview = mergePreviewQuery.data
  /** 还有冲突没给口径 → 不允许提交 */
  const unresolvedConflicts = (mergePreview?.conflicts ?? []).filter(
    (conflict) => mergePreview?.blocking.includes(conflict.key) &&
      !conflict.options.some((option) => option.value === mergeResolutions[conflict.key]),
  )

  const customerQuery = useQuery({
    queryKey: ['customer', customerId],
    queryFn: () => getCustomer(customerId),
    enabled: Number.isFinite(customerId),
  })
  // 页签标题用客户名，而不是所有客户都叫「客户详情」
  useTabLabel(customerQuery.data?.name)
  const customerLevelsQuery = useQuery({
    queryKey: ['dictionaries', 'customer_level'],
    queryFn: () => listDictionaries('customer_level'),
  })

  const contactsQuery = useQuery({
    queryKey: ['contacts', customerId],
    queryFn: () => listContacts(customerId),
    enabled: Number.isFinite(customerId),
  })

  const canUnlinkWeCom = can('customer:update') && can('wecom:view') && can('wecom:manage')
  const wecomLinks = useQuery({
    queryKey: ['wecom-linked-contacts', customerId],
    queryFn: () => listWeComLinkedContacts(customerId),
    enabled: canUnlinkWeCom && Number.isFinite(customerId) && activeKey === 'contacts',
  })
  /* 个人客户没有 CRM 联系人名片：备注挂在企微外部联系人上，联系人表取不到。
     这条按客户取，把「我给这位客户写的企微备注」显示出来（2026-12-08）。 */
  const customerWecomRemarks = useQuery({
    queryKey: ['customer-wecom-remarks', customerId],
    queryFn: () => listCustomerWecomRemarks(customerId),
    enabled: Number.isFinite(customerId) && activeKey === 'contacts',
  })
  const refreshCustomerWecom = useMutation({
    mutationFn: (externalId: number) => refreshWecomContactDirect(externalId),
    onSuccess: (data) => {
      Toast.success(data?.contact_mobiles_filled ? '已刷新，手机号已补齐' : '已刷新企微备注')
      void queryClient.invalidateQueries({ queryKey: ['customer-wecom-remarks', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const companyContacts = useQuery({
    queryKey: ['wecom-company-contacts', customerId],
    queryFn: () => listWeComCompanyContacts(customerId),
    enabled: can('wecom:view') && Number.isFinite(customerId) && activeKey === 'contacts',
  })
  const unlinkWeComMutation = useMutation({
    mutationFn: (contact: WeComLinkedContact) => unlinkWeComCustomer(customerId, contact),
    onSuccess: () => {
      Toast.success('已解除企微关联。这位好友会回到企业微信「待处理好友」，需先生成线索，再在线索中心转客户')
      void queryClient.invalidateQueries({ queryKey: ['wecom-linked-contacts', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['wecom-unbound'] })
      void queryClient.invalidateQueries({ queryKey: ['wecom-candidates'] })
      void queryClient.invalidateQueries({ queryKey: ['wecom-readiness'] })
    },
    onError: (error: Error) => {
      Toast.error(error.message)
      void wecomLinks.refetch()
    },
  })

  // 企微备注是员工私产：自己的始终可见，勾「共享」后同客户的跟进人才看得到。
  const remarkShareMutation = useMutation({
    mutationFn: ({ contactId, shared }: { contactId: number; shared: boolean }) =>
      setContactWecomRemarkShared(contactId, shared),
    onSuccess: () => {
      Toast.success('已更新备注共享设置')
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 只刷这一个联系人的企微备注：全量同步要 80 秒，改完一个备注不该等那么久。
  const refreshWecomMutation = useMutation({
    mutationFn: (contactId: number) => refreshContactWecom(contactId),
    onSuccess: (data) => {
      // 手机号是同步时才会补进「手机」栏的：补了就明说一句，免得以为没生效。
      Toast.success(data?.contact_mobiles_filled ? '已刷新，手机号已补齐' : '已刷新企微备注')
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const contactMutation = useMutation({
    mutationFn: (payload: Partial<Contact>) => createContact(customerId, payload),
    onSuccess: () => {
      Toast.success('联系人已添加')
      setContactModal(false)
      setContactForm({ name: '', wangwang: '' })
      setContactDupes(null)
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['customer', customerId] })
    },
    onError: (error: Error) => {
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['customer', customerId] })
      Toast.error(error.message)
    },
  })

  /**
   * 改联系人。
   *
   * ⚠️ **脱敏字段不提交**：对没有"看完整号码"权限的人，列表里拿到的就是
   * `138****8000` 这种星号形状（响应上的 `contact_masked`）。以前前端根本没有
   * 编辑入口，这条路走不到；现在有了，如果不加判断，"只改个职位"就会把星号存回去，
   * **真实号码永久丢失**。所以这里按 masked 把 mobile/phone/email/wechat 挑掉，
   * 界面上那几个框也是锁住的。后端另有一道兜底（收到星号形状直接 403 并说明）。
   */
  const contactEditMutation = useMutation({
    mutationFn: ({ id, payload }: { id: number; payload: Partial<Contact> }) => updateContact(id, payload),
    onSuccess: () => {
      Toast.success('联系人已保存')
      setContactModal(false)
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['customer', customerId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const contactDeleteMutation = useMutation({
    mutationFn: (contactId: number) => deleteContact(contactId),
    onSuccess: () => {
      Toast.success('联系人已删除')
      void queryClient.invalidateQueries({ queryKey: ['contacts', customerId] })
      void queryClient.invalidateQueries({ queryKey: ['customer', customerId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 联系人查重（API §8 POST /contacts/deduplicate）：按当前弹窗里已填的姓名/手机/邮箱查
  const contactDupMutation = useMutation({
    mutationFn: () =>
      deduplicateContacts({
        name: contactForm.name ?? undefined,
        mobile: contactForm.mobile ?? undefined,
        email: contactForm.email ?? undefined,
      }),
    onSuccess: (data) => setContactDupes(data.matches),
    onError: (error: Error) => Toast.error(error.message),
  })

  const aiMutation = useMutation({
    mutationFn: ({ kind, id }: { kind: 'summary' | 'followup'; id: number }) =>
      kind === 'summary'
        ? agentCustomerSummary({ customer_id: id })
        : agentFollowupSuggestion({ customer_id: id }),
  })
  const aiMatchesCustomer = aiMutation.variables?.id === customerId
  const aiPendingKind = aiMatchesCustomer && aiMutation.isPending ? aiMutation.variables?.kind : null

  const invalidateCustomer = () => {
    void queryClient.invalidateQueries({ queryKey: ['customer', customerId] })
    void queryClient.invalidateQueries({ queryKey: ['customers'] })
    void queryClient.invalidateQueries({ queryKey: ['workbench'] })
  }

  const editMutation = useMutation({
    mutationFn: (payload: CustomerPayload) => updateCustomer(customerId, payload),
    onSuccess: () => {
      Toast.success('客户资料已保存')
      setEditModal(false)
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const ratingMutation = useMutation({
    mutationFn: () => updateCustomer(customerId, { level: customerLevelPayload(rating) }),
    onSuccess: () => {
      Toast.success('客户评级已保存')
      setRatingModal(false)
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const transferMutation = useMutation({
    mutationFn: (owner: SystemUser) => transferCustomer(customerId, {
      owner_id: owner.id,
      from_user_id: transferFrom?.user_id,
    }),
    onSuccess: (result, owner) => {
      setTransferReceipt({ customerId: result.id, ownerName: owner.name, documents: result.document_transfer })
      setTransferCustomerId(null)
      setTransferFrom(null)
      invalidateCustomer()
      for (const key of ['customer-opportunities', 'customer-orders', 'customer-quotes']) {
        void queryClient.invalidateQueries({ queryKey: [key, result.id] })
      }
    },
  })

  const addFollowerMutation = useMutation({
    mutationFn: () => addCustomerFollowers(customerId, [followerToAdd!]),
    onSuccess: () => {
      Toast.success('已添加跟进人')
      setFollowerToAdd(undefined)
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const removeFollowerMutation = useMutation({
    mutationFn: (userId: number) => removeCustomerFollower(customerId, userId),
    onSuccess: () => {
      Toast.success('已移除跟进人')
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const duplicateCaseMutation = useMutation({
    mutationFn: () => openDuplicateCases(customerId),
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: ['duplicate-cases'] })
      if (result.opened > 0) {
        setDuplicateCaseCount(result.opened)
      } else {
        Toast.info('未发现疑似重复客户')
      }
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const poolMutation = useMutation({
    mutationFn: ({ action, reason }: { action: 'release' | 'claim'; reason?: string }) =>
      action === 'release'
        ? releaseCustomerToPool(customerId, reason)
        : claimCustomer(customerId),
    onSuccess: (_data, { action }) => {
      Toast.success(action === 'release' ? '已放入公海' : '领取成功')
      invalidateCustomer()
    },
    onError: async (error: Error, { action }) => {
      // 还在履约中会被后端拦下（返工单 6.3）：提示里已经说清是哪张单拦住的。
      // 这里再加一步引导 —— 主管确需释放就填原因走例外，而不是让人卡住。
      if (action === 'release' && error.message.includes('履约中')) {
        // 先 checkout 后端那句拦截原因，再问"确需例外就写清依据" —— 一句话就够，
        // 不必把整段错误原文再抄进输入框占位
        const reason = await notePrompt.ask({
          title: '例外释放这个客户',
          description: error.message,
          label: '释放原因',
          placeholder: '例如：合同已终止，剩余应收改走线下结算',
          required: true,
          tone: 'warning',
          okText: '确认释放',
        })
        if (reason) {
          poolMutation.mutate({ action: 'release', reason })
          return
        }
        return
      }
      Toast.error(error.message)
    },
  })

  /**
   * 软删客户（03-API §7）：只把客户本人置删，名下联系人/商机/报价/订单/跟进
   * 都保留、不改挂；删完可在回收站恢复。
   *
   * 谁能看到这个按钮：`customer:delete`（主管/管理员，按数据范围）或
   * `customer:delete_own` 且负责人是本人（业务员）。真正的拦截在后端，
   * 前端只负责别把"点了必 403"的按钮摆出来。
   */
  const deleteMutation = useMutation({
    mutationFn: () => deleteCustomer(customerId),
    onSuccess: () => {
      Toast.success('客户已删除')
      // 列表 / 阶段分布 / 工作台都按"未删除"过滤：删完立刻刷掉缓存，
      // 否则退回列表还会看到刚删掉的客户。
      void queryClient.invalidateQueries({ queryKey: ['customers'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-stage-distribution'] })
      void queryClient.invalidateQueries({ queryKey: ['workbench'] })
      navigate('/customers')
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const attachTagsMutation = useMutation({
    mutationFn: (tagIds: number[]) => attachCustomerTags(customerId, tagIds),
    onSuccess: (result) => {
      Toast.success(result.added > 0 ? `已添加 ${result.added} 个标签` : '标签已存在，未重复添加')
      setTagPickerOpen(false)
      setPendingTagIds([])
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const detachTagMutation = useMutation({
    mutationFn: (tagId: number) => detachCustomerTag(customerId, tagId),
    onSuccess: () => {
      Toast.success('标签已移除')
      invalidateCustomer()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const mergeMutation = useMutation({
    mutationFn: () =>
      mergeCustomers({
        source_customer_id: customerId,
        target_customer_id: mergeTarget!,
        reason: mergeReason.trim() || undefined,
        // 冲突口径原样带上；没有冲突时是空对象（后端也不要求）
        resolutions: Object.keys(mergeResolutions).length ? mergeResolutions : undefined,
      }),
    onSuccess: (result) => {
      const moved = Object.entries(result.moved).filter(([, count]) => count > 0)
      const movedText = moved
        .slice(0, 6)
        .map(([label, count]) => `${label} ${count}`)
        .join('、')
      const more = moved.length > 6 ? ` 等 ${moved.length} 类` : ''
      Toast.success(`已合并，迁移：${movedText ? movedText + more : '无关联资料'}`)
      setMergeModal(false)
      setMergeResolutions({})
      // 来源客户已被软删，跳去目标客户继续操作
      navigate(`/customers/${result.target_customer_id}`)
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const usersQuery = useQuery({
    queryKey: ['assignable-users', 'customer-transfer', transferKeyword],
    queryFn: () => listUsers({ status: 'active', keyword: transferKeyword, page: 1, page_size: 100 }),
    enabled: transferModal && can('customer:assign'),
  })

  const followupsQuery = useQuery({
    queryKey: ['followups', { customer_id: customerId, page: followupPage }],
    queryFn: () => listFollowups({ customer_id: customerId, page: followupPage, page_size: listPageSize }),
    enabled: Number.isFinite(customerId) && activeKey === 'followups' && can('followup:view'),
  })
  const timelineQuery = useQuery({
    queryKey: ['timeline', 'customer', customerId],
    queryFn: () => getCustomerTimeline(customerId),
    enabled: Number.isFinite(customerId) && activeKey === 'logs',
  })

  const [quoteChannel, setQuoteChannel] = useState<'ordinary' | 'distribution'>('ordinary')
  const [quoteDialog, setQuoteDialog] = useState<{
    token: number
    lines: Array<{ sku_id: number; unit_price: string }>
  } | null>(null)
  const [historySelection, setHistorySelection] = useState<string[]>([])
  const [historyOrders, setHistoryOrders] = useState<HistoricalTransactionPrice | null>(null)
  const customerChannels = customerQuery.data?.channels
  const channels = {
    ordinary: Boolean(customerChannels?.ordinary),
    distribution: Boolean(customerChannels?.distribution),
  }
  const activeQuoteChannel: 'ordinary' | 'distribution' =
    channels.distribution && !channels.ordinary ? 'distribution'
      : channels.ordinary && channels.distribution && quoteChannel === 'distribution' ? 'distribution'
        : 'ordinary'
  useEffect(() => {
    setQuotePage(1)
    setQuoteChannel('ordinary')
    setHistorySelection([])
    setHistoryOrders(null)
    setQuoteDialog(null)
  }, [customerId])
  useEffect(() => {
    setQuotePage(1)
    setHistorySelection([])
  }, [activeQuoteChannel])
  const quotesQuery = useQuery({
    queryKey: ['customer-quotes', customerId, activeQuoteChannel, quotePage, listPageSize],
    queryFn: () => listQuotes({
      customer_id: customerId, quote_type: activeQuoteChannel, page: quotePage, page_size: listPageSize,
    }),
    enabled: Number.isFinite(customerId) && activeKey === 'quotes',
  })
  const quotesSummaryQuery = useQuery({
    queryKey: ['customer-quotes', customerId, 'summary'],
    queryFn: () => listQuotes({ customer_id: customerId, page: 1, page_size: 1 }),
    // 概览页签读取全部报价的 total（业务全景四个数字之一）
    enabled: Number.isFinite(customerId) && activeKey === 'overview',
  })
  const transactionPricesQuery = useQuery({
    queryKey: ['customer-transaction-prices', customerId],
    queryFn: () => getCustomerTransactionPrices(customerId),
    enabled: Number.isFinite(customerId) && activeKey === 'quotes'
      && activeQuoteChannel === 'distribution' && channels.distribution && can('order:view'),
    staleTime: 60000,
    retry: false,
  })
  // 订单明细按聚水潭出库批次显示，一笔订单可以对应多个批次。
  const [batchView, setBatchView] = useState(false)
  const showBatches = showShipments && (batchView || !!shipmentOrder)
  useEffect(() => setBatchView(false), [customerId, shipmentOrder])
  const shipmentsQuery = useQuery({
    queryKey: ['customer-shipments', customerId, shipmentPage, listPageSize, shipmentOrder],
    queryFn: () => listShipments({
      customer_id: customerId, jst_o_id: shipmentOrder, page: shipmentPage, page_size: listPageSize,
    }),
    enabled: Number.isFinite(customerId) && showBatches && can('order:view'),
  })

  const signals = useSignals(showBatches && can('order:view') ? (shipmentsQuery.data?.items ?? [])
    .filter(row => row.status === 'Confirmed' && row.o_id != null)
    .map(row => String(row.original_order_id ?? row.o_id)) : [])
  const customerError = customerQuery.error
  const customerUnavailable = customerError instanceof ApiError && (customerError.status === 403 || customerError.status === 404)
  const customer = customerUnavailable ? undefined : customerQuery.data
  const transferUsers = (usersQuery.data?.items ?? []).filter((row) => row.id !== transferFrom?.user_id)
  if (transferTo && transferTo.id !== transferFrom?.user_id && !transferUsers.some((row) => row.id === transferTo.id)) {
    transferUsers.unshift(transferTo)
  }
  const receipt = transferReceipt?.customerId === customerId ? transferReceipt : null
  const handoverNotice = receipt && (
    <Banner fullMode={false} type={receipt.documents?.skipped_total ? 'warning' : 'success'}
      onClose={() => setTransferReceipt(null)}
      description={<div>
        <strong>已转交给{receipt.ownerName}</strong>
        {receipt.documents && <div>
          {receipt.documents.moved_total > 0
            ? `已交接 ${receipt.documents.moved_total} 项单据或生成文件`
            : '本次没有需要转交的单据或生成文件'}
          {receipt.documents.skipped_total > 0 && `另有 ${receipt.documents.skipped_total} 项（${receipt.documents.skipped_labels.join('、')}）已由其他同事接手，保留其归属`}
        </div>}
      </div>} />
  )

  // 第九批 §9.1：板块权限改由服务端**逐块**判（没权限就不返回、不查）。
  // 这里把"请求失败（多半是没有该模块权限）"与"确实没有数据"分开显示——
  // 否则用户会看到"该客户还没有订单"，把"无权查看"误读成"真的没有"。
  const emptyHint = (failed: boolean, normal: string, error?: unknown) =>
    failed
      ? ((error as Error | undefined)?.message || '无权查看该板块（也可能是加载失败），请确认账号权限')
      : normal

  if (customerQuery.isLoading) {
    return <PageLoading />
  }
  if (!customer) {
    /* 原来是一行裸字挂在整页白底（2026-11-20 巡检）：链接错了或没权限时像页面崩了。 */
    return (
      <div className="page-container">
        {handoverNotice}
        <EmptyState
          title={receipt ? '这位客户已离开你的查看范围' : '客户不存在或无权查看'}
          hint="客户编号有误或无查看权限，请在客户中心重新选择"
        />
        <div style={{ display: 'flex', justifyContent: 'center', paddingBottom: 24 }}>
          <Button type="primary" theme="solid" onClick={() => navigate('/customers')}>返回客户中心</Button>
        </div>
      </div>
    )
  }

  const historyRowKey = (row: HistoricalTransactionPrice) =>
    `${row.sku_code}|${row.unit_price}|${row.freight_basis}|${row.extra_freight ?? ''}`
  const historyItems = transactionPricesQuery.data?.items ?? []
  const selectedHistory = historyItems.filter(row => historySelection.includes(historyRowKey(row)))
  const historyFreightLabel = (row: HistoricalTransactionPrice) =>
    row.freight_basis === 'included' ? '含基础运费'
      : row.freight_basis === 'extra' ? `另收运费 ${formatMoney(row.extra_freight, 'CNY')}`
        : '待核实'
  const canEditContact = can('customer:update')
  // 删除入口：主管/管理员按数据范围；业务员只能删**只有自己一位跟进人**的客户。
  const followerIds = (customer.followers ?? []).map((item) => item.user_id)
  const canDeleteCustomer =
    can('customer:delete') ||
    (can('customer:delete_own') &&
      followerIds.length === 1 &&
      followerIds[0] === currentUser?.id)
  /* 联系人表在「左表 + 右决策人卡」的窄容器里（1440 时左栏约 830），
     2026-11-19 实拍底部多出一条横向滚动条：列宽是写的，但 auto 布局下
     联系方式那列按内容自然宽度撑开、外加单元格边距，几列合起来超了容器。
     改成 fixed 布局（按写的宽度分配，不再让内容反推），并把手机列从 150
     收到 132 —— 打码后 `138****3633` 只需要 88，展开的 11 位也只要 88。
     1024 再隐掉「职位」：职位在右边决策人卡里本来就写着，不必占一列位置。 */
  /* 2026-12-08 主人截图：这家客户 20 个联系人一个都没绑企微，结果「企微备注」「共享」
     两列整列都是「—」，白白吃掉 416px，把姓名和操作挤到两头。整表没有任何企微信息时
     直接把这两列拿掉，姓名列改成自适应，表格就只剩「联系人 | 操作」两条清晰的轴。 */
  const hasWecomRemarkData = (contactsQuery.data ?? []).some(
    (c) => Boolean(c.wecom_bound) || (c.wecom_remarks?.length ?? 0) > 0,
  )

  const contactColumns = [
    {
      title: '联系人',
      dataIndex: 'name',
      /* 2026-12-04 主人截图：客户详情左栏只有 560 左右，原来六列并排把联系方式
         压成一条缝，表头和内容都不在一个视觉位置上。
         改成三列：姓名一行、职位/手机/旺旺收进第二行灰字，列宽就不再打架。
         同日再改：整张表原来是「姓名居中、备注左贴、操作居中」三套对齐，
         右边还空一大块。现在四列全部按内容左对齐（金额类才右对齐），
         操作列贴右收口，列宽按 6:8:3 分配，不再让 264 的死宽度把表顶歪。 */
      width: hasWecomRemarkData ? (narrowScreen ? 150 : 200) : undefined,
      align: 'left' as const,
      render: (v: string, row: Contact) => {
        const meta = [
          !narrowScreen && row.title ? <span key="title">{row.title}</span> : null,
          row.mobile ? <MaskedContact key="mobile" value={row.mobile} masked={row.contact_masked} /> : null,
          row.alibaba ? (
            <span key="alibaba">
              阿里巴巴：
              <MaskedContact value={row.alibaba} kind="wechat" masked={row.contact_masked} />
            </span>
          ) : null,
          row.wangwang ? (
            <span key="wangwang">
              旺旺：
              <MaskedContact value={row.wangwang} kind="wechat" masked={row.contact_masked} />
            </span>
          ) : null,
        ].filter(Boolean)
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 2, minWidth: 0 }}>
            <div style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>
              {v}
            </div>
            {/* 职位/手机/旺旺全空时不画第二行：单留一个「-」挂在名字下面像个错位 */}
            {meta.length > 0 && (
              <div
                style={{
                  fontSize: 12,
                  color: 'var(--crm-text-3)',
                  display: 'flex',
                  gap: 6,
                  justifyContent: 'flex-start',
                  flexWrap: 'wrap',
                  lineHeight: 1.4,
                }}
              >
                {meta}
              </div>
            )}
          </div>
        )
      },
    },
    {
      /* 联系人表只有 264 左右，一个联系人又可能被好几个跟进人各填一份
         备注（备注名/手机/企业/描述）。原来的做法是把所有人的字段全平铺进
         单元格，四五个人就变成一堵灰墙。现在的分工：
           · 单元格只放「主备注」（我的优先）两行摘要 + 人数，稳住行高；
           · 全部明细进右侧侧栏，一张正经的小表，宽度足够排开；
           · 侧栏和单元格都有「刷新」，刷的就是这个联系人的全部跟进人。 */
      title: '企微备注',
      dataIndex: 'wecom_remarks',
      /* 264 → 312：备注名、手机·企业、描述是三段信息，264 只能压成三行小字；
         加宽后前两段一行排得下，描述单占一行并截断，行高反而更稳。 */
      width: narrowScreen ? 196 : 240,
      align: 'left' as const,
      render: (_: unknown, row: Contact) => {
        const remarks = [...(row.wecom_remarks ?? [])].sort(
          (a, b) => Number(b.mine) - Number(a.mine),
        )
        // 绑定过企微的联系人才给「刷新」：没绑定的刷新也拉不到东西。
        // 用 variables 判断而不是全局 isPending，避免所有行一起变灰。
        const refreshing = refreshWecomMutation.isPending && refreshWecomMutation.variables === row.id
        const refreshLink = row.wecom_bound ? (
          <button
            type="button"
            className="wecom-refresh"
            title="重新拉取这个联系人的企微备注（备注名 / 手机 / 企业 / 描述）"
            aria-label="刷新企微备注"
            disabled={refreshing}
            onClick={() => refreshWecomMutation.mutate(row.id)}
          >
            <IconRefresh size="small" />
          </button>
        ) : null
        if (!remarks.length) {
          /* 2026-12-08 主人截图：20 行全是「— + 刷新图标」，像坏了。
             没绑定的留空；绑定了但没备注内容的写「无备注」。 */
          if (!row.wecom_bound) {
            return null
          }
          return (
            <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center', color: 'var(--crm-text-3)' }}>
              <span>无备注</span>{refreshLink}
            </span>
          )
        }
        const primary = remarks[0]
        const meta = [
          primary.remark_mobile ? { label: '手机', value: primary.remark_mobile } : null,
          primary.remark_corp_name ? { label: '企业', value: primary.remark_corp_name } : null,
        ].filter(Boolean) as { label: string; value: string }[]
        return (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 3, textAlign: 'left', minWidth: 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
              <span
                title={primary.remark}
                style={{
                  minWidth: 0,
                  maxWidth: '100%',
                  fontSize: 13,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                {primary.remark || <span style={{ color: 'var(--crm-text-3)' }}>未填备注名</span>}
              </span>
              {remarks.length > 1 && (
                <button
                  type="button"
                  className="crm-text-action"
                  style={{ fontSize: 12, flexShrink: 0, padding: 0 }}
                  onClick={() => setWecomSheet({ contactId: row.id, name: row.name, remarks })}
                >
                  共 {remarks.length} 位 ›
                </button>
              )}
              {refreshLink}
            </div>
            {meta.length > 0 && (
              <div
                style={{
                  fontSize: 12,
                  color: 'var(--crm-text-2)',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
                title={meta.map((item) => `${item.label} ${item.value}`).join(' · ')}
              >
                {meta.map((item, index) => (
                  <Fragment key={item.label}>
                    {index > 0 && <span style={{ color: '#c9ccd6', margin: '0 6px' }}>·</span>}
                    <span style={{ color: 'var(--crm-text-3)' }}>{item.label} </span>
                    {item.value}
                  </Fragment>
                ))}
              </div>
            )}
            {primary.description && (
              <div
                title={primary.description}
                style={{
                  fontSize: 12,
                  color: 'var(--crm-text-3)',
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                  whiteSpace: 'nowrap',
                }}
              >
                <span style={{ color: 'var(--crm-text-3)' }}>描述 </span>
                {primary.description}
              </div>
            )}
          </div>
        )
      },
    },
    {
      /* 共享的语义是「我填的企微备注给不给同事看」。
         2026-12-08 主人改成默认共享后，开关默认是开的，
         20 个联系人排下来就是 20 个蓝开关，比备注本身还显眼。
         换成文字按钮：共享 = 灰字，仅自己 = 橙色字，一眼看得出谁锁了。 */
      title: '共享',
      dataIndex: 'wecom_remarks',
      width: narrowScreen ? 56 : 64,
      align: 'center' as const,
      render: (_: unknown, row: Contact) => {
        const remarks = row.wecom_remarks ?? []
        const mineRemark = remarks.find((item) => item.mine)
        /* 2026-12-08 主人：「没看见有共享按钮啊」——原来没有自己的备注就整格留空，
           管理员看别人填的备注时整列什么都没有，以为功能没了。
           现在别人的备注也显示共享状态（只读）：全部共享=灰字，有人锁了=橙字；
           只有填写人本人那格才是可点的按钮（别人的备注不归我改）。 */
        if (!mineRemark) {
          if (remarks.length === 0) return null
          const allShared = remarks.every((item) => item.shared)
          return (
            <span
              style={{
                fontSize: 12,
                color: allShared ? 'var(--crm-text-3)' : 'var(--crm-warning, #d97706)',
              }}
              title={allShared
                ? '填写人已共享，同事可见；如需改仅自己，由填写人本人操作'
                : '有填写人锁了仅自己可见；如需共享，由填写人本人操作'}
            >
              {allShared ? '共享' : '仅自己'}
            </span>
          )
        }
        const shared = Boolean(mineRemark.shared)
        return (
          <button
            type="button"
            className="crm-text-action"
            style={{
              fontSize: 12,
              padding: 0,
              color: shared ? 'var(--crm-text-3)' : 'var(--crm-warning, #d97706)',
            }}
            title={shared ? '同事可见，点击改为仅自己可见' : '仅自己可见，点击改为同事可见'}
            disabled={remarkShareMutation.isPending}
            onClick={() => remarkShareMutation.mutate({ contactId: row.id, shared: !shared })}
          >
            {shared ? '共享' : '仅自己'}
          </button>
        )
      },
    },
    {
      title: '操作',
      /* 操作列只放「编辑 / 删除」；宽度按这两个动作收口。 */
      width: narrowScreen ? 112 : 132,
      align: 'right' as const,
      render: (_: unknown, row: Contact) =>
        canEditContact ? (
          <span style={{ display: 'inline-flex', gap: 10, alignItems: 'center', justifyContent: 'flex-end', width: '100%' }}>
            <button type="button" className="crm-text-action"
              onClick={() => {
                setContactEditing(row)
                // 脱敏时不把星号塞进输入框：那几个框会显示"（无权限查看）"并锁住
                setContactForm({
                  name: row.name,
                  title: row.title ?? '',
                  department: row.department ?? '',
                  mobile: row.contact_masked ? '' : (row.mobile ?? ''),
                  email: row.contact_masked ? '' : (row.email ?? ''),
                  wechat: row.contact_masked ? '' : (row.wechat ?? ''),
                  wangwang: row.contact_masked ? '' : (row.wangwang ?? ''),
                  alibaba: row.contact_masked ? '' : (row.alibaba ?? ''),
                  remark: row.remark ?? '',
                })
                setContactDupes(null)
                setContactModal(true)
              }}
            >
              编辑
            </button>
            <Popconfirm
              title="删除这个联系人？"
              content="删除后不再出现在列表与决策人卡片里；历史跟进记录会保留"
              onConfirm={() => contactDeleteMutation.mutate(row.id)}
            >
              <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>删除</button>
            </Popconfirm>
          </span>
        ) : null,
    },
  ]

  const visibleContactColumns = hasWecomRemarkData
    ? contactColumns
    : contactColumns.filter((col) => col.title !== '企微备注' && col.title !== '共享')

  return (
    <div className="page-container">
      {notePrompt.node}
      {/* 头部按设计稿排：标题 + 状态标签一行，关键信息行在标题下方左对齐，按钮贴右 */}
      <DetailHeader
        title={customer.display_name || customer.name}
        tags={
          <>
            {/* 未分级（level 为空）用描边，和列表页一致：它是「还没评」，
                不是一种等级，实心灰既和 C 级撞脸、又让头部一片脏灰 */}
            <Tag
              color={customer.level === 'A' ? 'green' : customer.level === 'B' ? 'blue' : 'grey'}
              type={customer.level ? 'light' : 'ghost'}
            >
              {customerLevelLabel(customer.level)}
            </Tag>
            <Tag color={customer.pool_status === 'public' ? 'orange' : 'blue'}>
              {customer.pool_status === 'public' ? '公海' : '私海'}
            </Tag>
            {/* 国籍只在「不是中国」时才有信息量：国内客户是绝大多数，
                默认值挂在这儿既是噪音，又和下面「国家 / 地区」字段重复 */}
            {customer.country && customer.country !== '中国' && <Tag>{customer.country}</Tag>}
          </>
        }
        meta={
          <>
            <span>
              跟进人：
              {customer.pool_status === 'public'
                ? '公海'
                : (customer.followers ?? []).map((item) => item.name).join('、') || '-'}
            </span>
            <span>地区：{customer.region ?? '-'}</span>
            <span>来源：{displayCustomerSource(customer.source) || '-'}</span>
            <span>联系人：{customer.contact_count}</span>
          </>
        }
        extra={
          <>
            {/* 台面只留日常最高频的三个动作 */}
            {can('customer:update') && (
              <Button
                type="tertiary"
                onClick={() => {
                  const masked = [customer.phone, customer.wechat, customer.wangwang, customer.email]
                    .some((value) => Boolean(value && value.includes('*')))
                  setEditContactMasked(masked)
                  setEditForm({
                    name: customer.name,
                    customer_type: customer.customer_type === '企业' || customer.customer_type === '个人'
                      ? customer.customer_type
                      : undefined,
                    short_name: customer.short_name ?? '',
                    region: customer.region ?? '',
                    address: customer.address ?? '',
                    tax_no: customer.tax_no ?? '',
                    legal_person: customer.legal_person ?? '',
                    phone: masked ? '' : (customer.phone ?? ''),
                    wechat: masked ? '' : (customer.wechat ?? ''),
                    wangwang: masked ? '' : (customer.wangwang ?? ''),
                    email: masked ? '' : (customer.email ?? ''),
                    source: displayCustomerSource(customer.source),
                    alibaba_shop: customer.alibaba_shop ?? '',
                    level: customer.level ?? null,
                    remark: customer.remark ?? '',
                  })
                  setEditModal(true)
                }}
              >
                编辑客户
              </Button>
            )}
            {can('customer:assign') && (
              <Button type="tertiary" onClick={() => setFollowersVisible(true)}>
                跟进人（{customer.follower_count ?? 0}）
              </Button>
            )}
            {can('followup:create') && (
              // 「记录跟进」是日常最高频的动作，给它实心主色；
              // 公海客户时「领取」才是主动作，这里让位成次要样式。
              <Button
                theme={customer.pool_status === 'public' ? 'light' : 'solid'}
                onClick={() => setFollowupVisible(true)}
              >
                记录跟进
              </Button>
            )}
            {/* 页头原来并着三个白底描边按钮（记录跟进 / 问 Agent / 更多 ▾），
                主次分不出来。问 Agent 是"顺带一问"的次要入口，降成纯文字（2026-11-20）。 */}
            {can('agent:use') && (
              <Button type="tertiary" theme="borderless" onClick={() => navigate(`/agent?context=customer&id=${customerId}`)}>
                问 Agent
              </Button>
            )}
            {/* 公海客户的主动作就是「领取」，不能藏进菜单 */}
            {customer.pool_status === 'public' && (
              <Button type="primary"
                theme="solid"
                loading={poolMutation.isPending}
                onClick={() =>
                  Modal.confirm({
                    title: `确认领取客户「${customer.name}」？`,
                    content: '领取后客户将归到你名下，由你负责跟进',
                    onOk: () => poolMutation.mutate({ action: 'claim' }),
                  })
                }
              >
                领取到我名下
              </Button>
            )}
            {/* 其余低频 / 危险动作收进「更多」：台面从 9 个降到 4 个。
                危险项仍走确认弹窗 —— 藏进菜单不等于少了二次确认。 */}
            <Dropdown
              trigger="click"
              position="bottomRight"
              render={
                <Dropdown.Menu>
                  {can('customer:update') && (
                    <Dropdown.Item
                      onClick={() => {
                        setRating(customerLevelValue(customer.level))
                        setRatingModal(true)
                      }}
                    >
                      {customer.level ? '重新评级' : '评定等级'}
                    </Dropdown.Item>
                  )}
                  {can('customer:assign') && (
                    <Dropdown.Item
                      disabled={duplicateCaseMutation.isPending}
                      onClick={() => duplicateCaseMutation.mutate()}
                    >
                      撞单检查
                    </Dropdown.Item>
                  )}
                  {can('customer:update') && (
                    <Dropdown.Item
                      onClick={() => {
                        setMergeTarget(null)
                        setMergeKeyword('')
                        setMergeReason('')
                        setMergeModal(true)
                      }}
                    >
                      合并到其他客户
                    </Dropdown.Item>
                  )}
                  {(can('customer:assign') || canDeleteCustomer) && <Dropdown.Divider />}
                  {can('customer:assign') && customer.pool_status !== 'public' && (
                    <Dropdown.Item
                      type="danger"
                      onClick={() =>
                        Modal.confirm({
                          title: '放入公海后跟进人会全部清空，确认？',
                          onOk: () => poolMutation.mutate({ action: 'release' }),
                        })
                      }
                    >
                      放入公海
                    </Dropdown.Item>
                  )}
                  {canDeleteCustomer && (
                    <Dropdown.Item
                      type="danger"
                      onClick={() =>
                        Modal.confirm({
                          title: `删除客户「${customer.name}」？`,
                          content:
                            '删除后客户从列表和详情中消失，名下的联系人、报价、订单等资料会保留；可在回收站恢复',
                          okText: '删除',
                          okButtonProps: { type: 'danger' },
                          onOk: () => deleteMutation.mutate(),
                        })
                      }
                    >
                      删除客户
                    </Dropdown.Item>
                  )}
                </Dropdown.Menu>
              }
            >
              {/* 更多 ▾：低频动作的收纳盒，同样不该与主动作抢描边 */}
              <Button icon={<IconMore />} type="tertiary" theme="borderless" style={{ color: 'var(--crm-primary)' }}>
                更多
              </Button>
            </Dropdown>
          </>
        }
      />

      {handoverNotice}
      <Modal
        width={520}
        title="撞单检查结果"
        visible={duplicateCaseCount > 0}
        okText="查看撞单裁定"
        cancelText="关闭"
        onCancel={() => setDuplicateCaseCount(0)}
        onOk={() => {
          setDuplicateCaseCount(0)
          navigate(`/duplicate-cases?customer_id=${customerId}`)
        }}
      >
        <p>该客户有 {duplicateCaseCount} 条疑似撞单待裁定。重复检查会复用已有的待裁定记录</p>
        <p>客户归属保持原样，由有权限的人员核对证据后裁定</p>
      </Modal>

      <div className="customer-detail-body">
      <SectionCard>
        <Tabs
          type="line"
          activeKey={activeKey}
          onChange={openTab}
          tabList={TABS}
        />

        <div style={{ marginTop: 16 }}>
          {activeKey === 'overview' && (
            <div className="customer-overview-grid">
              <Field label="客户名称" value={customer.name} />
              {/* 可空字段一律 hideIfEmpty：空值不占格子，有内容的字段才显眼。
                  客户名称 / 客户类型 / 国家地区是「总该有值」的，不加这个开关。 */}
              <Field label="客户简称" value={customer.short_name ?? '-'} hideIfEmpty />
              <Field label="客户类型" value={customer.customer_type ?? '-'} />
              {/* 来源原来只在头部信息行里，概览字段看不到；新建/编辑填了来源后
                  用户找不到落点，所以在概览里补一个固定字段。 */}
              <Field label="客户来源" value={displayCustomerSource(customer.source) || '-'} />
              <Field label="阿里巴巴店铺" value={customer.alibaba_shop ?? '-'} hideIfEmpty />
              <Field
                label="国家 / 地区"
                value={
                  [customer.country, customer.region]
                    .map((part) => (part ?? '').trim())
                    .filter((part) => part && part !== '-')
                    .join(' / ') || '-'
                }
              />
              <Field label="统一社会信用代码" value={customer.tax_no ?? '-'} hideIfEmpty />
              <Field label="法定代表人" value={customer.legal_person ?? '-'} hideIfEmpty />
              {/* 个人客户就是本人：联系方式在客户档案上，不在联系人里（2026-12-05）。
                  后端已按联系人同一套权限脱敏；这里是"有权限的人也不一眼摊开"。 */}
              {customer.customer_type === '个人' && (
                <>
                  <Field label="手机号" value={maskOwn(customer.phone, maskPhone)} hideIfEmpty />
                  <Field label="微信号" value={maskOwn(customer.wechat, maskWechat)} hideIfEmpty />
                  <Field label="旺旺名称" value={maskOwn(customer.wangwang, maskWechat)} hideIfEmpty />
                </>
              )}
              <Field label="官网域名" value={customer.domain ?? '-'} hideIfEmpty />
              <Field
                className="customer-field-full"
                label="详细地址"
                value={customer.address ?? '-'}
                hideIfEmpty
              />
              {/* 三个时钟分开显示（文档 §2.3）：联系过 ≠ 业务有进展 ≠ 约好了下次。
                  合成一个时间字段就回答不了"到底哪一样断了" */}
              <Field
                label="最近跟进"
                hideIfEmpty
                value={
                  customer.last_followup_at
                    ? formatBeijingTime(customer.last_followup_at)
                    : '-'
                }
              />
              <Field
                label="最近业务进展"
                hideIfEmpty
                value={
                  customer.last_progress_at
                    ? formatBeijingTime(customer.last_progress_at)
                    : '-'
                }
              />
              <Field
                label="约定下次跟进"
                hideIfEmpty
                value={
                  customer.next_followup_at
                    ? formatBeijingTime(customer.next_followup_at)
                    : '-'
                }
                hint={
                  customer.next_followup_at &&
                  new Date(customer.next_followup_at).getTime() < Date.now()
                    ? '已到约定时间'
                    : undefined
                }
              />
              {/* 备注常显（2026-12-08 主人截图）：个人客户详情里找不到备注，
                  以为是个人客户没有这个字段。实际字段一直在编辑弹窗里，
                  只是空值被 hideIfEmpty 藏了。备注空着也是信息（说明没记），
                  所以固定占一行，空时写明「未填写」。 */}
              <Field
                className="customer-field-full"
                label="备注"
                value={customer.remark?.trim() || '未填写'}
              />
              <div style={{ gridColumn: '1 / -1' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 12, minHeight: 22 }}>
                  <span className="customer-field__label">客户标签</span>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center', flex: 1, minWidth: 0 }}>
                  {(customer.tags ?? []).length === 0 && (
                    <span style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>暂无标签</span>
                  )}
                  {(customer.tags ?? []).map((tag) => (
                    <Tag
                      key={tag.id}
                      // 灰底色块一多，整块区域就糊成一片（主人反复反馈过色块泛滥）。
                      // 用描边款：只留一圈细线，文字退到正文色，靠形状而不是底色区分。
                      className="tag-plain"
                      closable={can('customer:update')}
                      onClose={() => detachTagMutation.mutate(tag.id)}
                    >
                      {tag.name}
                    </Tag>
                  ))}
                  {can('customer:update') && (
                    <Button
                      size="small"
                      type="tertiary"
                      theme="borderless"
                      onClick={() => {
                        setPendingTagIds([])
                        setTagPickerOpen(true)
                      }}
                    >
                      + 添加标签
                    </Button>
                  )}
                  </div>
                </div>
              </div>

              {/* 业务全景：原来概览里只有七八条静态字段，而这家客户其实有 5 个商机、
                  3 份报价、2 张订单 —— 全藏在别的页签里，一进详情看不出它走到哪一步，
                  卡片又矮，页面下半截空着一大片（2026-11-17 主人选了"把空白换成信息"）。
                  四个数字各自可点，点一下直接跳到对应页签。 */}
              <div style={{ gridColumn: '1 / -1', borderTop: '1px solid var(--crm-border)', paddingTop: 16, marginTop: 2 }}>
                <div className="customer-info-head">
                  <span className="customer-info-icon" style={{ background: '#e8efff', color: '#1c55dc' }}>
                    <IconHistogram size="small" />
                  </span>
                  业务全景
                  <span style={{ marginLeft: 8, fontSize: 12, fontWeight: 400, color: 'var(--crm-text-3)' }}>
                    点数字直接跳到对应页签
                  </span>
                </div>
                <div className="pano-strip">
                  {/* 2026-12-24 v3：三格各自铺一层语义浅底（蓝=联系人 / 橙=报价 / 绿=订单），
                      只做小块淡彩，标签同色加粗，数字深色；不再全白一片。 */}
                  {([
                    { key: 'contacts', label: '联系人', value: contactsQuery.data?.length, tone: 'tone-primary' },
                    { key: 'quotes', label: '报价', value: quotesSummaryQuery.data?.total, tone: 'tone-caution' },
                    { key: 'orders', label: '订单', value: can('order:view') ? customer.historical_order_count : undefined, tone: 'tone-success' },
                  ] as const).map((tile) => {
                    const jump = () => openTab(tile.key)
                    return (
                      <button
                        key={tile.key}
                        type="button"
                        className={`cust-pano-tile ${tile.tone}`}
                        onClick={jump}
                        title={`跳到「${tile.label}」页签`}
                      >
                        <span className="cust-pano-label">{tile.label}</span>
                        <span className="cust-pano-value">
                          {/* 查不到就是查不到：没权限时接口会 403，这里显示「—」
                              而不是 0 —— 0 会被读成"这家客户没有订单"。 */}
                          {tile.value === undefined || tile.value === null ? '-' : tile.value}
                          {tile.value !== undefined && tile.value !== null && (
                            <span className="cust-pano-unit">条</span>
                          )}
                        </span>
                      </button>
                    )
                  })}
                </div>
              </div>

              {/* 合同文档：和上面那些字段同属「这家客户的基础事实」，所以并进同一张卡，
                  用一条分隔线隔开。原来是独立一张卡，空态只有一句话却占 100px 高。 */}
              <div style={{ gridColumn: '1 / -1', borderTop: '1px solid var(--crm-border)', paddingTop: 16, marginTop: 2 }}>
                <div className="customer-info-head">
                  <span className="customer-info-icon" style={{ background: '#dff6e9', color: '#0e8a56' }}>
                    <IconFile size="small" />
                  </span>
                  合同文档
                </div>
                <ContractDocsPanel
                  customerId={customerId}
                  boxed={false}
                  empty="暂无合同，可在合同台账上传"
                />
              </div>
            </div>
          )}

          {activeKey === 'contacts' && (
            <div className="detail-split">
              <div className="split-main">
                {/* 客户本人（个人客户）在企微里被员工写的备注：没有 CRM 联系人名片，
                    上面那张联系人表是空的，备注必须单独列出来，否则「我给千漪写的
                    备注」在系统里根本找不到（2026-12-08 主人反馈）。 */}
                {Boolean(customerWecomRemarks.data?.length) && (
                  <section style={{ marginBottom: 16 }}>
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginBottom: 10 }}>
                      <span style={{ fontWeight: 600 }}>企微备注</span>
                      <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                        员工在企业微信里给这位客户填的内容
                      </span>
                    </div>
                    <div style={{ display: 'grid', gap: 10 }}>
                      {(customerWecomRemarks.data ?? []).map((item) => {
                        const remarks = [...item.remarks].sort(
                          (a, b) => Number(b.mine) - Number(a.mine),
                        )
                        const refreshing = refreshCustomerWecom.isPending
                          && refreshCustomerWecom.variables === item.external_contact_id
                        return (
                          <div
                            key={item.external_contact_id}
                            style={{
                              border: '1px solid var(--crm-border)',
                              borderRadius: 8,
                              padding: '10px 12px',
                              display: 'grid',
                              gap: 8,
                            }}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
                              <span style={{ fontWeight: 600, fontSize: 13, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {item.name || '未命名企微联系人'}
                              </span>
                              <button
                                type="button"
                                className="crm-text-action"
                                style={{ fontSize: 12, flexShrink: 0, padding: 0 }}
                                disabled={refreshing}
                                onClick={() => refreshCustomerWecom.mutate(item.external_contact_id)}
                              >
                                {refreshing ? '刷新中…' : '刷新备注'}
                              </button>
                            </div>
                            {remarks.length === 0 ? (
                              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>暂无备注</div>
                            ) : (
                              <Table<ContactWecomRemark>
                                size="small"
                                rowKey="wecom_userid"
                                pagination={false}
                                dataSource={remarks}
                                columns={[
                                  {
                                    title: '跟进人',
                                    dataIndex: 'owner_name',
                                    width: 110,
                                    render: (_: unknown, row: ContactWecomRemark) => (
                                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                        {row.owner_name || '同事'}
                                        {row.mine && <Tag size="small" color="green">我</Tag>}
                                      </span>
                                    ),
                                  },
                                  { title: '备注名', dataIndex: 'remark', render: (v: string) => v || '-' },
                                  { title: '手机', dataIndex: 'remark_mobile', width: 130, render: (v: string | null) => v || '-' },
                                  { title: '企业', dataIndex: 'remark_corp_name', width: 140, render: (v: string | null) => v || '-' },
                                  { title: '描述', dataIndex: 'description', render: (v: string | null) => v || '-' },
                                ]}
                              />
                            )}
                          </div>
                        )
                      })}
                    </div>
                  </section>
                )}
                <div className="toolbar">
                  {/* 说清"这是谁的联系人"（主人 2026-10-13：「我都不知道是填自己公司的
                      联系人还是填客户那边的联系人」）。
                      事实依据：`contacts.customer_id → customers` 是外键，
                      这里记的是**客户单位的人**。
                      自己公司的人在这套系统里是账号（users），不走这张表。 */}
                  <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginRight: 12 }}>
                    这里记的是「客户单位」的联系人（对方公司的采购、技术、老板等），不是你同事
                  </div>
                  <div style={{ flex: 1 }} />
                  {/* ⚠️ 与后端同码（2026-10-14 审查修）：创建联系人是
                      `require_permission("customer:update")`（customer/router.py），
                      而同文件的行内「编辑 / 删除」本来就判了 `canEditContact`，
                      **只有"新建"漏了** —— 财务这类只有 `customer:view` 的账号
                      填完一屏才吃 403。
                      另外这也把「按已填内容查重」那个入口关在了权限内
                      （查重会回显数据范围内联系人的信息）。 */}
                  {canEditContact && (
                    <Button
                      theme="outline"
                      type="primary"
                      onClick={() => {
                        setContactEditing(null)
                        setContactForm({ name: '', wangwang: '' })
                        setContactDupes(null)
                        setContactModal(true)
                      }}
                    >
                      新建联系人
                    </Button>
                  )}
                </div>
                <Table<Contact>
                  /* 这张表是「左对齐文本 + 居中开关 + 右对齐操作」的混合列：
                     全站默认是对所有单元格强制居中，Semi 的 column.align 又会被
                     后面加载的全局规则盖掉（实测表头居中、备注贴左）。
                     这里挂一个专用类，在 index.css 里按列给对齐，表头与内容同侧。 */
                  className="contact-table"
                  columns={visibleContactColumns}
                  dataSource={contactsQuery.data ?? []}
                  loading={contactsQuery.isLoading}
                  rowKey="id"
                  pagination={false}
                  /* fixed + 上面那组写死的列宽：列不会再被长内容撑开 */
                  tableLayout="fixed"
                  /* 备注列没有固定宽 —— fixed 布局下它拿剩下的空间，长内容这里截断。 */

                  empty={contactsQuery.isError ? (
                    <div role="alert">
                      联系人加载失败
                      <Button size="small" theme="borderless" loading={contactsQuery.isFetching} onClick={() => void contactsQuery.refetch()}>
                        重试
                      </Button>
                    </div>
                  ) : customer.customer_type === '个人'
                    ? '个人客户就是本人，联系方式记在客户档案上，这里不需要再建联系人'
                    : '暂无客户联系人'}
                  // 行上带出联系人 id：UI 取证脚本要能**精确定位某一行**去点
                  // 编辑/删除（按"第一条"或按姓名找会误伤别人的数据，实测踩过）
                  onRow={(row) => ({ 'data-contact-id': String((row as Contact).id) })}
                />
                {canUnlinkWeCom && wecomLinks.isError && (
                  <Button size="small" theme="borderless" onClick={() => void wecomLinks.refetch()}>
                    企微关联加载失败，点击重试
                  </Button>
                )}
                {canUnlinkWeCom && Boolean(wecomLinks.data?.length) && (
                  <section style={{ marginTop: 16, paddingTop: 12, borderTop: '1px solid var(--crm-border)' }}>
                    {/* 2026-12-08 主人截图：原来一行一个「名字 + 按钮」竖着堆，二十个就是
                        一堵参差的墙，名字长短不一、按钮左边缘跟着乱跳，右边大半空着。
                        改成等高网格：名字统一左对齐并截断，操作统一贴右收口。 */}
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginBottom: 10 }}>
                      <span style={{ fontWeight: 600 }}>关联的企微联系人</span>
                      <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{wecomLinks.data?.length ?? 0} 位</span>
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(232px, 1fr))', gap: '2px 24px' }}>
                      {(wecomLinks.data ?? []).map((contact) => (
                        <div
                          key={contact.id}
                          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, minWidth: 0, height: 30 }}
                        >
                          <span
                            title={contact.name || '未命名企微联系人'}
                            style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontSize: 13 }}
                          >
                            {contact.name || '未命名企微联系人'}
                          </span>
                          <Popconfirm
                            title="解除这个企微联系人的关联？"
                            content="解除关联后，企微好友将返回「待处理好友」，可生成线索后转为客户，原客户的联系人及历史记录将保留"
                            okText="解除关联"
                            onConfirm={() => unlinkWeComMutation.mutate(contact)}
                          >
                            <button
                              type="button"
                              className="crm-text-action"
                              style={{ fontSize: 12, flexShrink: 0, padding: 0 }}
                              disabled={unlinkWeComMutation.isPending}
                            >
                              解除关联
                            </button>
                          </Popconfirm>
                        </div>
                      ))}
                    </div>
                  </section>
                )}
                {can('wecom:view') && companyContacts.isError && (
                  <Button size="small" theme="borderless" onClick={() => void companyContacts.refetch()}>
                    同公司联系人加载失败，点击重试
                  </Button>
                )}
                {can('wecom:view') && Boolean(companyContacts.data?.length) && (
                  <section style={{ marginTop: 16, paddingTop: 12, borderTop: '1px solid var(--crm-border)' }}>
                    <div style={{ fontWeight: 600, marginBottom: 8 }}>
                      同公司的其他联系人{companyContacts.data?.[0]?.company ? `（${companyContacts.data[0].company}）` : ''}
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))', gap: '2px 24px' }}>
                      {(companyContacts.data ?? []).map((contact) => (
                        <div
                          key={contact.id}
                          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, minWidth: 0, height: 30 }}
                        >
                          <span
                            title={contact.name || '未命名企微联系人'}
                            style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontSize: 13 }}
                          >
                            {contact.name || '未命名企微联系人'}
                          </span>
                          <Link
                            to={`/customers/${contact.customer_id}`}
                            style={{ color: 'var(--crm-primary)', flexShrink: 0, fontSize: 12 }}
                          >
                            {contact.customer_name}
                          </Link>
                        </div>
                      ))}
                    </div>
                    <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--crm-text-3)' }}>
                      按企微资料里的公司简称相同匹配，仅供参考；确认是同一家公司时，可把这些客户合并
                    </div>
                  </section>
                )}
              </div>
              {/* 联系人卡片：所有联系人平铺，窄屏时整块落到下方 */}
              <div className="split-side">
                <DecisionMakerCard customerId={customerId} boxed={false} />
              </div>
            </div>
          )}

          {activeKey === 'followups' && (
            <>
              <div className="toolbar">
                <div style={{ flex: 1 }} />
                <GuardedButton
                  disabled={!can('followup:create')}
                  blockedReasons={['需要「记录跟进」权限']}
                  onClick={() => setFollowupVisible(true)}
                >记录跟进</GuardedButton>
              </div>
              <Table<FollowUp>
                /* 这张表列多、每列内容又长，Semi 默认 table-layout:auto 会按内容把
                   列撑开（1024 实测 714 > 卡内 699，多出一条横向滚动条）。
                   用 .followup-table 强制 fixed，列宽才真的按我们写的值走。 */
                className="followup-table"
                columns={[
                  {
                    title: '跟进时间',
                    dataIndex: 'created_at',
                    /* 1024：时间列内容本身就是 149 宽（nowrap 才不截断），其余列收窄，
                       并隐藏「记录时约定」—— 七列硬塞进 699 只会全变省略号。
                       列宽之和压到 149+56+130+130+94+60 = 630；实测单元格边距会给每列再
                       加 6~28px，所以按 690 而不是 699 收（714 时仍会多出 15px 横向滚动条）。 */
                    width: narrowScreen ? 149 : 146,
                    render: (v: string) => formatBeijingTime(v),
                  },
                  {
                    title: '方式',
                    dataIndex: 'followup_type',
                    width: 80,
                    /* 窄屏整列隐藏：六列实测仍需 714（单元格边距让每列比设定宽 6~28），
                       699 装不下；「方式」「记录时约定」是附加元信息，先让位。 */
                    className: 'followup-col-minor',
                    onHeaderCell: () => ({ className: 'followup-col-minor' }),
                    /* 方式给底色（电话蓝 / 微信绿 / 拜访紫 / 邮件橙）：整列原本都是黑字，
                       一排跟进记录看起来"灰扑扑"，分类信息用颜色标出来才好扫。 */
                    render: (v: string | null) => {
                      if (!v) return '-'
                      const tone = /电话|call/i.test(v)
                        ? 'blue'
                        : /微信|wechat|企微/i.test(v)
                          ? 'green'
                          : /拜访|上门|见面|visit/i.test(v)
                            ? 'purple'
                            : /邮件|mail/i.test(v)
                              ? 'orange'
                              : 'grey'
                      return <Tag size="small" color={tone} type="light">{v}</Tag>
                    },
                  },
                  /* 七列全部定宽：原来内容/客户反馈/下一步都不给宽度，按长文本撑开，
                     表宽 1221 > 卡内 1130，底部多出一条横向滚动条、「附件」只剩半个字。
                     现在 146+80+300+190+150+150+80 = 1096，表格 width:100% 会自己撑满剩余空间。
                     （内容列写 width:'100%' 反而会被 Semi 当成额外整宽 + 固定列，仍会溢出。） */
                  /* 只写 width 不够：表格是 table-layout:auto，长文本会把 300 撑到 370，
                     表宽 1171 仍超卡内 1130。单元格显式允许折行，列宽才真的守住。 */
                  {
                    title: '内容',
                    dataIndex: 'content',
                    width: narrowScreen ? 130 : 300,
                    onCell: () => ({ style: { whiteSpace: 'normal' as const, overflowWrap: 'anywhere' as const } }),
                  },
                  {
                    title: '客户反馈',
                    dataIndex: 'customer_feedback',
                    width: narrowScreen ? 130 : 190,
                    onCell: () => ({ style: narrowScreen ? { whiteSpace: 'normal' as const, overflowWrap: 'anywhere' as const } : { whiteSpace: 'nowrap' as const } }),
                    render: (v: string | null) => v ?? '-',
                  },
                  {
                    title: '下一步',
                    dataIndex: 'next_action',
                    width: narrowScreen ? 94 : 150,
                    onCell: () => ({ style: narrowScreen ? { whiteSpace: 'normal' as const, overflowWrap: 'anywhere' as const } : { whiteSpace: 'nowrap' as const } }),
                    render: (v: string | null, row: FollowUp) => v ?? (({ customer_declined: '客户明确拒绝', business_closed: '业务已关闭', waiting_external: '等待外部固定节点' } as Record<string, string>)[row.exemption_reason ?? ''] ?? '-'),
                  },
                  {
                    title: '记录时约定',
                    dataIndex: 'task_due_at',
                    width: 150,
                    /* 窄屏整列隐藏（.followup-col-due 见 index.css）：七列塞进 699 只会全部变省略号 */
                    className: 'followup-col-due',
                    onHeaderCell: () => ({ className: 'followup-col-due' }),
                    render: (v: string | null) => v ? formatBeijingTime(v) : '-',
                  },
                  {
                    title: '附件',
                    width: narrowScreen ? 60 : 80,
                    render: (_: unknown, record: FollowUp) => (
                      <FollowUpAttachmentsButton followupId={record.id} />
                    ),
                  },
                ]}
                dataSource={can('followup:view') ? followupsQuery.data?.items ?? [] : []}
                loading={followupsQuery.isLoading}
                rowKey="id"
                pagination={can('followup:view') ? {
                  currentPage: followupPage,
                  pageSize: listPageSize,
                  total: followupsQuery.data?.total ?? 0,
                  showSizeChanger: true,
                  pageSizeOpts: [10, 20, 50, 100],
                  onPageChange: (nextPage: number) => setFollowupPage(nextPage),
                  onPageSizeChange: (size: number) => { setListPageSize(size); setFollowupPage(1) },
                } : false}
                empty={can('followup:view')
                  ? emptyHint(followupsQuery.isError, '暂无跟进记录', followupsQuery.error)
                  : '需要「查看跟进」权限才能查看已有记录'}
              />
            </>
          )}

          {activeKey === 'logs' && (
            <Timeline
              events={timelineQuery.data ?? []}
              loading={timelineQuery.isLoading}
              currentType="customer"
              currentId={customerId}
            />
          )}

          {activeKey === 'quotes' && (
            <>
            {channels.ordinary && channels.distribution && (
              <div className="customer-quote-channel">
                <RadioGroup type="button" buttonSize="small" value={activeQuoteChannel}
                  onChange={e => setQuoteChannel(e.target.value as 'ordinary' | 'distribution')}>
                  <Radio value="ordinary">线下报价</Radio>
                  <Radio value="distribution">分销报价</Radio>
                </RadioGroup>
              </div>
            )}
            {can('quote:manage') && (
              <div className="toolbar">
                {activeQuoteChannel === 'ordinary' ? <>
                  <Button theme="solid" type="primary" onClick={() => navigate(`/quotes?customer_id=${customerId}`)}>新建线下报价</Button>
                  <Button onClick={() => navigate(`/inquiries?new=1&customer_id=${customerId}`)}>登记定制需求</Button>
                </> : (
                  <Button theme="solid" type="primary"
                    onClick={() => setQuoteDialog({ token: Date.now(), lines: [] })}>新建分销报价</Button>
                )}
                {quoteDialog && customer.id === customerId && (
                  <CreateQuoteDialog key={quoteDialog.token} fixedCustomer={{ value: customerId, label: customer.name }}
                    initialLines={quoteDialog.lines} onClose={() => setQuoteDialog(null)} />
                )}
              </div>
            )}
            <div className={`customer-quote-stack${activeQuoteChannel === 'distribution' && !quotesQuery.data?.items.length ? ' history-first' : ''}`}>
            <Table<Quote>
              columns={[
                {
                  title: '报价单号',
                  dataIndex: 'quote_no',
                  width: 170,
                  render: (text: string, record: Quote) => (
                    <Link to={`/quotes/${record.id}`} style={{ color: 'var(--crm-primary)' }}>
                      {text}
                    </Link>
                  ),
                },
                { title: '版本', dataIndex: 'current_version_no', width: 80, render: (v: number | null) => (v ? `V${v}` : '-') },
                {
                  title: '金额',
                  dataIndex: 'current_version_amount',
                  width: 140,
                  className: 'cell-right',
                  render: (v: number | null, record: Quote) => formatMoney(record.current_version_amount_exact ?? v, record.currency),
                },
                { title: '状态', dataIndex: 'status_label', width: 110 },
                { title: '有效期', dataIndex: 'valid_until', width: 120, render: (v: string | null) => v ?? '-' },
              ]}
              dataSource={quotesQuery.data?.items ?? []}
              loading={quotesQuery.isLoading}
              rowKey="id"
              pagination={{
                currentPage: quotePage,
                pageSize: listPageSize,
                total: quotesQuery.data?.total ?? 0,
                showSizeChanger: true,
                pageSizeOpts: [10, 20, 50, 100],
                onPageChange: (nextPage: number) => setQuotePage(nextPage),
                onPageSizeChange: (size: number) => { setListPageSize(size); setQuotePage(1) },
              }}
              empty={emptyHint(quotesQuery.isError,
                activeQuoteChannel === 'distribution' ? '暂无正式分销报价' : '暂无正式线下报价', quotesQuery.error)}
            />
            {activeQuoteChannel === 'distribution' && (
              <section className="customer-history">
                <div className="customer-history-head">
                  <div>
                    <strong>分销报价 · 历史成交价</strong>
                    <small>已确认分销出库 · 卖的哪些产品、卖多少钱，按商品、单价、运费口径去重 · 勾选可带入正式分销报价草稿</small>
                  </div>
                  {can('quote:manage') && selectedHistory.length > 0 && (
                    <Button theme="solid" type="primary" size="small"
                      onClick={() => setQuoteDialog({
                        token: Date.now(),
                        lines: selectedHistory.filter(row => row.sku_id != null)
                          .map(row => ({ sku_id: row.sku_id!, unit_price: row.unit_price })),
                      })}>
                      按所选历史价新建分销报价{selectedHistory.length > 1 ? `（${selectedHistory.length} 款）` : ''}
                    </Button>
                  )}
                </div>
                {!can('order:view') ? <p role="status">没有查看订单的权限，无法读取历史成交价</p>
                  : transactionPricesQuery.isLoading ? <p role="status">正在整理历史成交价</p>
                  : transactionPricesQuery.isError ? (
                    <Button onClick={() => void transactionPricesQuery.refetch()}>历史成交价加载失败，重试</Button>
                  ) : !historyItems.length ? <p role="status">暂无已确认的分销出库成交记录</p> : (
                    <>
                      <Table<HistoricalTransactionPrice>
                        size="small"
                        scroll={{ x: 760 }}
                        rowKey={row => row ? historyRowKey(row) : ''}
                        dataSource={historyItems}
                        pagination={historyItems.length > 10 ? { pageSize: 10 } : false}
                        rowSelection={can('quote:manage') ? {
                          selectedRowKeys: historySelection,
                          getCheckboxProps: row => ({ disabled: row.sku_id == null }),
                          onChange: keys => {
                            const next = new Set((keys ?? []).map(String))
                            const added = [...next].filter(key => !historySelection.includes(key))
                            for (const key of added) {
                              const row = historyItems.find(item => historyRowKey(item) === key)
                              if (!row) continue
                              if (!row.sku_id) {
                                next.delete(key)
                                Toast.warning('该商品未匹配商品档案，不能带入报价')
                                continue
                              }
                              for (const otherKey of [...next]) {
                                if (otherKey === key) continue
                                const other = historyItems.find(item => historyRowKey(item) === otherKey)
                                if (other?.sku_id === row.sku_id) next.delete(otherKey)
                              }
                            }
                            setHistorySelection([...next])
                          },
                        } : undefined}
                        columns={[
                          {
                            title: '商品',
                            render: (_: unknown, row: HistoricalTransactionPrice) => (
                              <span>{row.sku_name}<small>{row.sku_code}{row.sku_id == null ? ' · 未匹配商品档案' : ''}</small></span>
                            ),
                          },
                          {
                            title: '历史成交价',
                            dataIndex: 'unit_price',
                            align: 'right',
                            render: (value: string) => <strong>{formatUnitPrice(value, 'CNY')}</strong>,
                          },
                          {
                            title: '运费口径',
                            render: (_: unknown, row: HistoricalTransactionPrice) => historyFreightLabel(row),
                          },
                          { title: '成交次数', dataIndex: 'count', width: 90 },
                          { title: '最近成交', dataIndex: 'last_date', width: 110 },
                          {
                            title: '最近订单',
                            width: 150,
                            render: (_: unknown, row: HistoricalTransactionPrice) => (
                              <span>
                                <Link to={`/orders/jst/${row.last_order_id}`}>{row.last_order_id}</Link>
                                {row.count > 1 && <>
                                  {' '}<button type="button" className="co-link"
                                    onClick={() => setHistoryOrders(row)}>全部 {row.count} 单</button>
                                </>}
                              </span>
                            ),
                          },
                        ]}
                      />
                      <small className="customer-history-note">
                        共 {historyItems.length} 个价格档，来自 {transactionPricesQuery.data?.order_count ?? 0} 笔已确认分销出库订单；仅人民币，按订单明示单价展示
                      </small>
                    </>
                  )}
              </section>
            )}
            {historyOrders && (
              <Modal visible width={520} title={`${historyOrders.sku_name} · 历史成交订单`} footer={null}
                onCancel={() => setHistoryOrders(null)}>
                <Table rowKey="id" size="small" pagination={false} dataSource={historyOrders.orders}
                  columns={[
                    { title: '成交日期', dataIndex: 'date' },
                    {
                      title: '原订单号',
                      render: (_: unknown, row: { id: string }) => (
                        <Link to={`/orders/jst/${row.id}`} onClick={() => setHistoryOrders(null)}>{row.id}</Link>
                      ),
                    },
                  ]} />
              </Modal>
            )}
            </div>
            </>
          )}

          {showShipments && !can('order:view') && <div role="status">没有查看订单的权限</div>}
          {showShipments && can('order:view') && !showBatches && (
            <CustomerOrders key={customerId} customerId={customerId} batches={() => setBatchView(true)} channels={customer.channels} />
          )}
          {showBatches && can('order:view') && (
            <>
              <div className="customer-shipments-hint">
                {!shipmentOrder && <Button theme="borderless" onClick={() => setBatchView(false)}>返回订单概览</Button>}
                {shipmentOrder && (
                  <>
                    聚水潭订单 {shipmentOrder} ·{' '}
                    <Link to={`/customers/${customerId}?tab=orders`} onClick={() => setShipmentPage(1)}>查看全部订单</Link>
                    {' · '}
                  </>
                )}
                {shipmentsQuery.data && !shipmentsQuery.isError && (
                  <>
                    {shipmentsQuery.data.total} 批出库 · 已核货值{' '}
                    {formatMoney(toTwoDecimals(shipmentsQuery.data.goods_amount_total), 'CNY')}
                  </>
                )}
              </div>
              <div className="customer-shipments-table">
                <Table<Shipment>
                  rowKey="id"
                  size="small"
                  pagination={false}
                  dataSource={shipmentsQuery.data?.items ?? []}
                  loading={shipmentsQuery.isLoading}
                  empty={emptyHint(shipmentsQuery.isError, '该客户暂无出货记录', shipmentsQuery.error)}
                  columns={[
                    {
                      title: '聚水潭订单号',
                      dataIndex: 'o_id',
                      className: 'customer-shipments-number',
                      width: '15%',
                      render: (value: number | null, row: Shipment) => {
                        const orderId = row.original_order_id ?? value
                        if (orderId == null) return '—'
                        return (
                          <>
                            {row.status === 'Confirmed' ? <Link to={`/orders/jst/${orderId}`}>{orderId}</Link> : orderId}
                            {row.status === 'Confirmed' && <PurchaseTags detail info={signals.data?.[String(orderId)]} />}
                            {row.original_order_id && value !== orderId && (
                              <span className="customer-shipments-sub">子单 {value}</span>
                            )}
                          </>
                        )
                      },
                    },
                    {
                      title: '出库日期',
                      dataIndex: 'io_date',
                      width: '16%',
                      render: (v: string | null) => {
                        if (!v) return '-'
                        const text = formatBeijingTime(v)
                        // 「2026-12-09 15:40」在窄列会折成两行且断在空格处很难看，
                        // 干脆拆成 日期 / 时间 两行：日期在上、时间灰字在下。
                        const [day, time] = text.split(' ')
                        return (
                          <span style={{ display: 'block', fontVariantNumeric: 'tabular-nums' }}>
                            <span>{day}</span>
                            {time && <span className="customer-shipments-sub">{time}</span>}
                          </span>
                        )
                      },
                    },
                    {
                      title: '出库单号',
                      dataIndex: 'io_id',
                      className: 'customer-shipments-number',
                      width: '15%',
                      render: (v: number) => (
                        <span style={{ display: 'block' }}>
                          <span style={{ fontVariantNumeric: 'tabular-nums' }}>{v}</span>
                        </span>
                      ),
                    },
                    {
                      title: '出货商品',
                      dataIndex: 'items_brief',
                      className: 'customer-shipments-items-cell',
                      width: '29%',
                      render: (v: string | null) => (v
                        ? <span className="customer-shipment-items" title={v}>{v}</span>
                        : <span style={{ color: 'var(--crm-text-3)' }}>-</span>),
                    },
                    {
                      title: '件数',
                      dataIndex: 'qty_total',
                      className: 'customer-shipments-amount',
                      width: '8%',
                      align: 'right' as const,
                      render: (v: string | null) => (
                        <span style={{ fontVariantNumeric: 'tabular-nums' }}>{v ?? '-'}</span>
                      ),
                    },
                    {
                      title: (
                        <span className="crm-help-label">
                          货值
                          <HelpTip forLabel="货值" text="货值为出库商品金额合计，下方显示聚水潭源单应付金额" />
                        </span>
                      ),
                      dataIndex: 'goods_amount',
                      className: 'customer-shipments-amount',
                      width: '17%',
                      align: 'right' as const,
                      render: (_: unknown, record: Shipment) => {
                        const counted = record.amount_status === 'verified'
                        return (
                          <span style={{ display: 'block', textAlign: 'right' }}>
                            <span style={{
                              fontVariantNumeric: 'tabular-nums',
                              color: counted ? 'var(--crm-text-1)' : 'var(--crm-text-3)',
                            }}>
                              {record.goods_amount ? formatMoney(toTwoDecimals(record.goods_amount), 'CNY') : '—'}
                            </span>
                            <span
                              className="customer-shipments-sub customer-shipments-amount-note"
                              style={{ color: counted ? undefined : AMOUNT_SUB_COLOR[record.amount_status] }}
                            >
                              {counted
                                ? (record.pay_amount
                                  ? <>应付 <span>{formatMoney(toTwoDecimals(record.pay_amount), 'CNY')}</span></>
                                  : '')
                                : (AMOUNT_LABEL_TEXT[record.amount_status] ?? '未计入')}
                            </span>
                          </span>
                        )
                      },
                    },
                  ]}
                />
              </div>
              {/* 只有超过一页才出现表脚：张数上面那行已经说了，不重复报一遍。 */}
              {((shipmentsQuery.data?.total ?? 0) > listPageSize || shipmentPage > 1) && (
                <div className="customer-shipments-foot">
                  <AppPagination
                    page={shipmentPage}
                    pageSize={listPageSize}
                    total={shipmentsQuery.data?.total ?? 0}
                    onPageChange={(nextPage) => setShipmentPage(nextPage)}
                    onPageSizeChange={(size) => { setListPageSize(size); setShipmentPage(1) }}
                  />
                </div>
              )}
            </>
          )}

          {activeKey === 'files' && (
            <AttachmentPanel businessType="customer" businessId={customerId} />
          )}
        </div>
      </SectionCard>

      {activeKey === 'overview' && can('agent:use') && (
        <SectionCard
          title={
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
              <span className="customer-info-icon" style={{ background: '#efe9fd', color: '#6c51d8' }}>
                <IconAIEditLevel1 size="small" />
              </span>
              AI 分析
            </span>
          }
          // 去掉原来的紫色斜向渐变 + 紫色左边条（2026-11-17）：
          // 全站主色是蓝，一块淡紫铺在灰白页面里像另一个系统的模块；
          // 而且这张卡多数时候只有一行空态文案，不值得用"特殊皮肤"强调。
          // 现在与普通卡片同底色，靠标题前那个小图标做识别。
          style={{ marginTop: 16 }}
          extra={
            <>
              {/* 2026-11-20 二稿：一稿把「客户总结」做成白底描边、把「跟进建议」降成文字，
                  结果变成"一个带框、一个光着"（主人贴图问"为什么单独给客户总结加个框"）。
                  根子是我照搬了「一行只留一个主按钮」那条规则 —— 但这两个动作是**平级**的：
                  都是"点一下看一眼 AI 分析"，没有谁更主要。硬分主次，等于给界面编了个
                  不存在的层级。现在两个都是文字按钮，和商机详情那三个「运行」一致。 */}
              <Button
                size="small"
                type="tertiary"
                theme="borderless"
                loading={aiPendingKind === 'summary'}
                disabled={Boolean(aiPendingKind && aiPendingKind !== 'summary')}
                onClick={() => aiMutation.mutate({ kind: 'summary', id: customerId })}
              >
                客户总结
              </Button>
              {/* ⚠ 只写 theme="borderless" 不够：Semi 的 Button 不写 type 时默认
                  type="primary"，borderless + primary 仍然是浅蓝底药丸 —— 这就是
                  截图里两个按钮"一个白底一个浅蓝"的原因。必须显式 tertiary。 */}
              <Button
                size="small"
                type="tertiary"
                theme="borderless"
                loading={aiPendingKind === 'followup'}
                disabled={Boolean(aiPendingKind && aiPendingKind !== 'followup')}
                onClick={() => aiMutation.mutate({ kind: 'followup', id: customerId })}
              >
                跟进建议
              </Button>
            </>
          }
        >
          <AgentInsight
            envelope={aiMatchesCustomer ? aiMutation.data ?? null : null}
            empty={aiPendingKind ? '正在分析…' : aiMatchesCustomer && aiMutation.isError
              ? '加载失败，请再次点击按钮重试'
              : '「客户总结」汇总可见的订单、报价和跟进记录，「跟进建议」提供下一步操作建议'}
          />
        </SectionCard>
      )}
      </div>

      {/* 新建 / 编辑共用一个弹窗：字段完全一样，分成两个弹窗只会让两边慢慢走散 */}
      <Modal
        title={
          contactEditing
            ? `编辑联系人${contactEditing.name ? `：${contactEditing.name}` : ''}`
            : '新建联系人（客户单位的人）'
        }
        visible={contactModal}
        onCancel={() => {
          if (contactMutation.isPending) return
          setContactModal(false)
          setContactEditing(null)
        }}
        onOk={() => {
          if (contactMutation.isPending) return
          if (!contactForm.name?.trim()) {
            Toast.warning('联系人姓名必填')
            return
          }
          const parentHasChannel = Boolean(customer?.alibaba_shop?.trim())
            || [customer?.phone, customer?.wechat, customer?.wangwang]
              .some((value) => (value ?? '').trim() && !(value ?? '').includes('*'))
          if (!Boolean(contactEditing?.contact_masked)
            && ![contactForm.mobile, contactForm.wechat, contactForm.alibaba, contactForm.wangwang]
              .some((value) => (value ?? '').trim())
            && !parentHasChannel) {
            Toast.warning('手机号、微信号、阿里巴巴、旺旺名称至少填一项')
            return
          }
          // 脱敏字段（星号）绝不提交：提交了会把真实号码覆盖成星号串。
          // 编辑时按 masked 挑掉这几个键；新建时本来就没有脱敏一说。
          const masked = Boolean(contactEditing?.contact_masked)
          const payload: Partial<Contact> = masked
            ? {
                name: contactForm.name,
                title: contactForm.title ?? null,
                department: contactForm.department ?? null,
                remark: contactForm.remark ?? null,
              }
            : contactForm
          if (contactEditing) contactEditMutation.mutate({ id: contactEditing.id, payload })
          else contactMutation.mutate(payload)
        }}
        confirmLoading={contactMutation.isPending || contactEditMutation.isPending}
        okText="保存"
        width={680}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div>
            <FormLabel required>姓名</FormLabel>
            <Input
              value={contactForm.name ?? ''}
              onChange={(value) => setContactForm({ ...contactForm, name: value })}
            />
          </div>
          <div style={{ display: 'flex', gap: 12 }}>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>职位</div>
              <Input
                value={contactForm.title ?? ''}
                onChange={(value) => setContactForm({ ...contactForm, title: value })}
                placeholder="客户那边的职位，例如：采购经理"
              />
            </div>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>部门</div>
              <Input
                value={contactForm.department ?? ''}
                onChange={(value) => setContactForm({ ...contactForm, department: value })}
                placeholder="采购部"
              />
            </div>
          </div>
          {/* 联系方式整块：脱敏时**锁住并说明**，而不是显示星号让人以为库里就是星号 */}
          {contactEditing?.contact_masked && (
            <BlockedHint reasons={[
              '当前账号无完整查看权限，已脱敏的手机号、微信号、阿里巴巴及旺旺名称不可编辑',
              '请由客户跟进人修改，或联系管理员开通「客户联系方式完整查看」权限',
            ]} action="修改联系方式" />
          )}
          <div style={{ display: 'flex', gap: 12 }}>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>手机号</div>
              <Input
                value={contactForm.mobile ?? ''}
                disabled={Boolean(contactEditing?.contact_masked)}
                placeholder={contactEditing?.contact_masked ? '（无权限查看，不可修改）' : '手机号'}
                onChange={(value) => setContactForm({ ...contactForm, mobile: value })}
              />
            </div>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>微信号</div>
              <Input
                value={contactForm.wechat ?? ''}
                disabled={Boolean(contactEditing?.contact_masked)}
                placeholder={contactEditing?.contact_masked ? '（无权限查看，不可修改）' : undefined}
                onChange={(value) => setContactForm({ ...contactForm, wechat: value })}
              />
            </div>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>阿里巴巴</div>
              <Input
                value={contactForm.alibaba ?? ''}
                disabled={Boolean(contactEditing?.contact_masked)}
                placeholder={contactEditing?.contact_masked ? '（无权限查看，不可修改）' : '阿里店铺账号'}
                onChange={(value) => setContactForm({ ...contactForm, alibaba: value })}
              />
            </div>
            <div style={{ flex: 1 }}>
              <div style={{ marginBottom: 4 }}>旺旺名称</div>
              <Input
                value={contactForm.wangwang ?? ''}
                disabled={Boolean(contactEditing?.contact_masked)}
                placeholder={contactEditing?.contact_masked ? '（无权限查看，不可修改）' : '例如：宏远包装'}
                onChange={(value) => setContactForm({ ...contactForm, wangwang: value })}
              />
            </div>
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>备注</div>
            <TextArea
              rows={2}
              value={contactForm.remark ?? ''}
              onChange={(value) => setContactForm({ ...contactForm, remark: value })}
              placeholder="例如：只有上午在、只认邮件沟通…"
            />
          </div>
          {/* 查重只在**新建**时有意义：编辑自己时查重会把这条本身查出来。
              所以整块（标题行 + 结果）都跟着 `!contactEditing` 走。 */}
          {!contactEditing && (
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}>
              <span style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>疑似重复检查</span>
              <Button
                size="small"
                loading={contactDupMutation.isPending}
                onClick={() => contactDupMutation.mutate()}
              >
                按已填内容查重
              </Button>
            </div>
            {contactDupes !== null &&
              (contactDupes.length === 0 ? (
                <div style={{ color: 'var(--crm-success)', fontSize: 13 }}>没有发现疑似重复的联系人</div>
              ) : (
                <div style={{ display: 'grid', gap: 6 }}>
                  {contactDupes.map((match) => (
                    <div
                      key={match.id}
                      style={{
                        fontSize: 13,
                        padding: '6px 10px',
                        border: '1px solid var(--crm-warning-soft)',
                        borderRadius: 'var(--crm-radius-sm)',
                        background: 'var(--crm-surface-low)',
                      }}
                    >
                      相似度 {match.score}%：{match.name}
                      {/* 脱敏时不回显号码：只保留「手机号一致」这类证据。
                          知道"为什么判它疑似"是有用的，看到号码本身不是
                          （2026-10-14 审查修）。 */}
                      {match.mobile && !match.contact_masked ? (
                        <>
                          {' · '}
                          <MaskedContact value={match.mobile} />
                        </>
                      ) : (
                        ''
                      )}
                      {match.reasons.length ? `（${match.reasons.join('、')}）` : ''}
                    </div>
                  ))}
                  <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                    如确认是同一人，建议取消后到已有客户下补录；确实不同再继续保存
                  </div>
                </div>
              ))}
          </div>
          )}
        </div>
      </Modal>

      {/* 企微备注明细：一个联系人可能被多位跟进人各填一份，窄单元格放不下，
          全部挪进这个侧栏，用一张小表把「跟进人 / 备注 / 手机 / 企业 / 描述 / 共享」
          排开；刷新一次刷这个联系人的全部跟进人。 */}
      <SideSheet
        visible={Boolean(wecomSheet)}
        onCancel={() => setWecomSheet(null)}
        title={wecomSheet ? `企微备注 · ${wecomSheet.name}` : '企微备注'}
        width={900}
        footer={null}
      >
        {wecomSheet && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
              <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                共 {wecomSheet.remarks.length} 位跟进人填写。备注按人展示，未共享的只有本人可见
              </span>
              <button
                type="button"
                className="crm-text-action"
                style={{ fontSize: 12, flexShrink: 0 }}
                disabled={refreshWecomMutation.isPending}
                onClick={() => refreshWecomMutation.mutate(wecomSheet.contactId)}
              >
                {refreshWecomMutation.isPending ? '刷新中…' : '刷新全部'}
              </button>
            </div>
            <Table<ContactWecomRemark>
              size="small"
              rowKey="wecom_userid"
              pagination={false}
              dataSource={wecomSheet.remarks}
              columns={[
                {
                  title: '跟进人',
                  dataIndex: 'owner_name',
                  width: 110,
                  render: (_: unknown, item: ContactWecomRemark) => (
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                      {item.owner_name || '同事'}
                      {item.mine && <Tag size="small" color="green">我</Tag>}
                    </span>
                  ),
                },
                {
                  title: '备注',
                  dataIndex: 'remark',
                  width: 200,
                  render: (v: string) => (
                    <span title={v} style={{ display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {v || '-'}
                    </span>
                  ),
                },
                {
                  title: '手机',
                  dataIndex: 'remark_mobile',
                  width: 130,
                  render: (v: string | null) => v || '-',
                },
                {
                  title: '企业',
                  dataIndex: 'remark_corp_name',
                  width: 140,
                  render: (v: string | null) => (
                    <span style={{ whiteSpace: 'normal', wordBreak: 'break-all' }}>{v || '-'}</span>
                  ),
                },
                {
                  title: '描述',
                  dataIndex: 'description',
                  render: (v: string | null) => (
                    <span style={{ whiteSpace: 'normal', wordBreak: 'break-all' }}>{v || '-'}</span>
                  ),
                },
                {
                  title: '共享',
                  dataIndex: 'shared',
                  width: 90,
                  render: (_: unknown, item: ContactWecomRemark) =>
                    item.mine ? (
                      <Checkbox
                        checked={item.shared}
                        onChange={(e) => {
                          setContactWecomRemarkShared(wecomSheet.contactId, Boolean(e.target.checked))
                          setWecomSheet({
                            ...wecomSheet,
                            remarks: wecomSheet.remarks.map((row) =>
                              row.wecom_userid === item.wecom_userid
                                ? { ...row, shared: Boolean(e.target.checked) }
                                : row,
                            ),
                          })
                        }}
                      >
                        <span style={{ fontSize: 12 }}>共享</span>
                      </Checkbox>
                    ) : (
                      <Tag size="small" color="blue">已共享</Tag>
                    ),
                },
              ]}
            />
          </div>
        )}
      </SideSheet>

      <Modal
        width={520} title="客户评级" visible={ratingModal} onCancel={() => setRatingModal(false)}
        onOk={() => ratingMutation.mutate()} confirmLoading={ratingMutation.isPending}>
        <div style={{ marginBottom: 12 }}>了解客户后再评级；也可以恢复为未分级。评级会影响后续等级定价和管理规则</div>
        <Select value={rating} onChange={(value) => setRating(String(value))} style={{ width: '100%' }}
          optionList={[UNRATED_OPTION, ...withCurrentCustomerLevel(customerLevelsQuery.data, rating)]} />
      </Modal>

      <Modal
        width="min(920px, calc(100vw - 32px))"
        title="编辑客户"
        visible={editModal}
        onCancel={() => setEditModal(false)}
        onOk={() => {
          if (!editForm.name.trim()) {
            Toast.warning('客户名称必填')
            return
          }
          const payload = { ...editForm }
          if (editContactMasked) {
            // 脱敏值不回写：这几个字段整块不提交，保持库里原值。
            delete payload.phone
            delete payload.wechat
            delete payload.wangwang
            delete payload.email
          }
          if (editForm.customer_type === '企业') {
            // 企业客户本身不存联系人方式：手机/微信/旺旺都在联系人上。
            // 表单里可能残留从个人客户切过来的值，不提交，避免又写回公司档案。
            delete payload.phone
            delete payload.wechat
            delete payload.wangwang
          }
          if (editForm.customer_type === '个人' && !editContactMasked) {
            const alibabaShop = editForm.source === '阿里巴巴店铺' ? payload.alibaba_shop : ''
            const hasChannel = [payload.phone, payload.wechat, payload.wangwang, alibabaShop]
              .some((value) => (value ?? '').trim())
            if (!hasChannel) {
              Toast.warning('联系方式、微信号、旺旺名称至少填一项')
              return
            }
          }
          editMutation.mutate(payload)
        }}
        confirmLoading={editMutation.isPending}
        okText="保存"
      >
        {/* 2026-12-08：弹窗原来固定 520 宽、所有字段竖着排，页面被拉成一条窄长卷。
            这里把可用宽度让出来，两列排布；窄屏自动落成一列，不写死列数。 */}
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(auto-fit, minmax(min(320px, 100%), 1fr))',
            gap: '12px 16px',
            alignItems: 'start',
          }}
        >
          <div
            style={{
              gridColumn: '1 / -1',
              display: 'grid',
              gridTemplateColumns: 'minmax(180px, 0.7fr) minmax(0, 1.3fr)',
              gap: 16,
            }}
          >
            <div style={{ minWidth: 0 }}>
              <FormLabel>客户类型</FormLabel>
              <Select
                aria-label="客户类型"
                value={editForm.customer_type}
                placeholder="选择客户类型"
                optionList={[{ value: '企业', label: '企业客户' }, { value: '个人', label: '个人客户' }]}
                onChange={(value) => {
                  if (value === '企业' || value === '个人') {
                    setEditForm((current) => ({ ...current, customer_type: value }))
                  }
                }}
                style={{ width: '100%' }}
              />
            </div>
            <div style={{ minWidth: 0 }}>
              <FormLabel required>{editForm.customer_type === '个人' ? '客户姓名' : editForm.customer_type === '企业' ? '企业名称' : '客户名称'}</FormLabel>
              <Input value={editForm.name} onChange={(v) => setEditForm({ ...editForm, name: v })} />
            </div>
          </div>

          <div style={{ minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>客户简称</div>
            <Input
              value={editForm.short_name ?? ''}
              onChange={(v) => setEditForm({ ...editForm, short_name: v })}
            />
          </div>
          <div style={{ minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>客户等级</div>
            <Select
              value={customerLevelValue(editForm.level)}
              onChange={(v) => setEditForm({ ...editForm, level: customerLevelPayload(v) })}
              optionList={[UNRATED_OPTION, ...withCurrentCustomerLevel(customerLevelsQuery.data, editForm.level)]}
              style={{ width: '100%' }}
            />
          </div>

          <div style={{ minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>省份 / 地区</div>
            <Input
              value={editForm.region ?? ''}
              onChange={(v) => setEditForm({ ...editForm, region: v })}
            />
          </div>
          <div style={{ minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>客户来源</div>
            <Input
              value={editForm.source ?? ''}
              placeholder="例如：企业微信、阿里巴巴店铺"
              onChange={(v) => setEditForm({ ...editForm, source: v })}
            />
          </div>

          {(editForm.source === '阿里巴巴店铺' || Boolean((editForm.alibaba_shop ?? '').trim())) && (
            <div style={{ minWidth: 0 }}>
              <div style={{ marginBottom: 4 }}>阿里巴巴店铺名称</div>
              <Input
                value={editForm.alibaba_shop ?? ''}
                placeholder="来源为阿里巴巴店铺时填写具体店铺"
                onChange={(v) => setEditForm({ ...editForm, alibaba_shop: v })}
              />
            </div>
          )}
          {editForm.customer_type === '个人' && (
            <div style={{ minWidth: 0 }}>
              <div style={{ marginBottom: 4 }}>阿里旺旺名称</div>
              <Input
                value={editForm.wangwang ?? ''}
                disabled={editContactMasked}
                placeholder={editContactMasked ? '（无权限查看，不可修改）' : '例如：宏远包装'}
                onChange={(v) => setEditForm({ ...editForm, wangwang: v })}
              />
              <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-text-3)' }}>
                联系方式（手机）、微信号、旺旺名称至少填一项
              </div>
            </div>
          )}

          {editForm.customer_type === '个人' && (
            <>
              <div style={{ minWidth: 0 }}>
                <div style={{ marginBottom: 4 }}>联系方式</div>
                <Input
                  value={editForm.phone ?? ''}
                  disabled={editContactMasked}
                  placeholder={editContactMasked ? '（无权限查看，不可修改）' : '手机号'}
                  onChange={(v) => setEditForm({ ...editForm, phone: v })}
                />
              </div>
              <div style={{ minWidth: 0 }}>
                <div style={{ marginBottom: 4 }}>微信号</div>
                <Input
                  value={editForm.wechat ?? ''}
                  disabled={editContactMasked}
                  placeholder={editContactMasked ? '（无权限查看，不可修改）' : undefined}
                  onChange={(v) => setEditForm({ ...editForm, wechat: v })}
                />
              </div>
            </>
          )}

          <div style={{ gridColumn: '1 / -1', minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>详细地址</div>
            <Input
              value={editForm.address ?? ''}
              onChange={(v) => setEditForm({ ...editForm, address: v })}
            />
          </div>

          <div style={{ minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>统一社会信用代码</div>
            <Input
              value={editForm.tax_no ?? ''}
              placeholder="例：91440300708461136T"
              onChange={(v) => setEditForm({ ...editForm, tax_no: v })}
            />
            <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-text-3)', lineHeight: 1.5 }}>
              18 位统一社会信用代码（营业执照右上角，最后一位是校验码）；个人、境外客户可留空
            </div>
          </div>
          <div style={{ minWidth: 0 }}>
            {/* 2026-12-07 新加：合同甲方段和开票资料都要法定代表人 */}
            <div style={{ marginBottom: 4 }}>法定代表人</div>
            <Input
              value={editForm.legal_person ?? ''}
              placeholder="姓名，如：张三"
              onChange={(v) => setEditForm({ ...editForm, legal_person: v })}
            />
          </div>

          <div style={{ gridColumn: '1 / -1', minWidth: 0 }}>
            <div style={{ marginBottom: 4 }}>备注</div>
            <Input
              value={editForm.remark ?? ''}
              onChange={(v) => setEditForm({ ...editForm, remark: v })}
            />
          </div>
        </div>
      </Modal>

      <Modal
        title="转交跟进人"
        className="workflow-scroll-modal"
        width="min(480px, calc(100vw - 24px))"
        visible={transferModal}
        onCancel={() => { if (!transferMutation.isPending) { setTransferCustomerId(null); setTransferFrom(null) } }}
        onOk={() => {
          if (transferTo && !transferMutation.isPending) {
            transferMutation.mutate(transferTo)
          }
        }}
        okButtonProps={{ disabled: !transferTo }}
        confirmLoading={transferMutation.isPending}
        okText="确认转交"
      >
        <div className="customer-handover">
          <div className="customer-handover-context">
            <strong>{customer.name}</strong>
            <div>转交 {transferFrom?.name ?? '我'} 的跟进</div>
          </div>
          <div>
            <FormLabel required>接手人</FormLabel>
            <Select
              aria-label="接手人"
              placeholder="输入姓名或登录名查找在职员工"
              value={transferTo?.id}
              onChange={(value) => setTransferTo(transferUsers.find((row) => row.id === value) ?? null)}
              disabled={transferMutation.isPending}
              filter
              remote
              onSearch={setTransferSearch}
              optionList={transferUsers.map((row) => ({
                value: row.id,
                label: `${row.name}（${row.username}） · ${row.department ?? '未分配部门'}`,
              }))}
              loading={usersQuery.isFetching}
              style={{ width: '100%' }}
            />
            {usersQuery.isError && <div role="alert">
              暂时无法读取员工<Button size="small" theme="borderless" onClick={() => void usersQuery.refetch()}>重新读取</Button>
            </div>}
            {usersQuery.isSuccess && transferUsers.length === 0 && <div>没有符合条件的在职员工</div>}
          </div>
          <div className="customer-handover-context">
            <strong>随客户交接</strong>
            <div>{transferFrom?.name ?? '你'} 名下未完成的待办、报价、打样、订单和生成文件会跟着交给接手人</div>
            <div>其他同事负责的单据、已完成的待办和历史业绩归属保留</div>
          </div>
          {transferMutation.isError && <Banner type="warning" fullMode={false} closeIcon={null} description={transferMutation.error.message} />}
        </div>
      </Modal>

      {/* 添加标签 */}
      <Modal
        width={520}
        title="添加客户标签"
        visible={tagPickerOpen}
        onCancel={() => setTagPickerOpen(false)}
        onOk={() => attachTagsMutation.mutate(pendingTagIds)}
        confirmLoading={attachTagsMutation.isPending}
        okText="添加"
        okButtonProps={{ disabled: pendingTagIds.length === 0 }}
      >
        <div style={{ marginBottom: 8, color: 'var(--crm-text-3)', fontSize: 12 }}>
          标签是受控字典，可在<Link className="crm-text-action customer-tag-settings-link" to="/settings?tab=tags" style={{ margin: '0 4px' }}>「系统设置 › 客户标签」</Link>里维护
        </div>
        <Select
          multiple
          placeholder="选择一个或多个标签"
          value={pendingTagIds}
          onChange={(value) => setPendingTagIds((value as number[]) ?? [])}
          loading={tagsQuery.isLoading}
          style={{ width: '100%' }}
          optionList={(tagsQuery.data ?? [])
            // 已经打过的就不列出来，避免重复选择
            .filter((tag) => !(customer.tags ?? []).some((own) => own.id === tag.id))
            .map((tag) => ({ value: tag.id, label: `${tag.name}（${tag.type}）` }))}
        />
        {(tagsQuery.data ?? []).length === 0 && !tagsQuery.isLoading && (
          <div style={{ marginTop: 8, color: 'var(--crm-text-3)', fontSize: 12 }}>
            暂无标签，请先创建
          </div>
        )}
      </Modal>

      {/* 合并客户 */}
      <Modal
        title="合并到其他客户"
        visible={mergeModal}
        onCancel={() => {
          setMergeModal(false)
          setMergeResolutions({})
        }}
        onOk={() => mergeMutation.mutate()}
        confirmLoading={mergeMutation.isPending}
        okText="确认合并"
        okButtonProps={{ disabled: !mergeTarget || !mergePreviewQuery.isSuccess || unresolvedConflicts.length > 0 }}
        width={680}
      >
        <div
          style={{
            background: 'var(--crm-warning-soft)',
            color: 'var(--crm-warning)',
            padding: 10,
            borderRadius: 4,
            fontSize: 13,
            marginBottom: 12,
          }}
        >
          合并不可逆：「{customer.name}」的联系人、报价、订单、跟进、任务、标签、
          定制需求、打样单、订单草稿、合同、案例、物流报价、专属价格、企微映射与附件
          会全部转移到目标客户，然后本客户被删除
          <br />
          历史报价、合同签署文件、打样图纸与确认记录的<b>内容</b>不会改写，只换档案归属
        </div>

        <Input
          placeholder="搜索要保留的客户（按名称）"
          value={mergeKeyword}
          onChange={setMergeKeyword}
        />

        {mergeKeyword.trim() && (
          <div style={{ marginTop: 8 }}>
            {mergeCandidatesQuery.isLoading && (
              <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>查询中…</div>
            )}
            {!mergeCandidatesQuery.isLoading &&
              (mergeCandidatesQuery.data?.items ?? []).filter((m) => m.id !== customerId)
                .length === 0 && (
                <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                  没有找到匹配的客户，换个关键词试试
                </div>
              )}
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {(mergeCandidatesQuery.data?.items ?? [])
                .filter((m) => m.id !== customerId)
                .map((match) => (
                  <div
                    key={match.id}
                    onClick={() => {
                      setMergeTarget(match.id)
                      // 换了目标客户，之前选的口径就不作数了
                      setMergeResolutions({})
                    }}
                    style={{
                      padding: '8px 10px',
                      border: `1px solid ${
                        mergeTarget === match.id ? 'var(--crm-primary)' : 'var(--crm-outline)'
                      }`,
                      borderRadius: 4,
                      cursor: 'pointer',
                      background:
                        mergeTarget === match.id ? 'var(--crm-primary-soft)' : 'var(--crm-surface)',
                    }}
                  >
                    <div style={{ fontWeight: 600 }}>{match.name}</div>
                    <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                      {[match.customer_type, match.region, match.address].filter(Boolean).join(' · ')}
                    </div>
                  </div>
                ))}
            </div>
          </div>
        )}

        {/* 影响清单：选中目标客户后自动展开 */}
        {mergeTarget && (
          <div style={{ marginTop: 14 }}>
            {mergePreviewQuery.isLoading && (
              <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>正在统计影响…</div>
            )}
            {mergePreview && (
              <>
                <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>
                  这次会跟着走 {mergePreview.total_links} 条资料
                </div>
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: 6,
                    marginBottom: 10,
                  }}
                >
                  {mergePreview.targets
                    .filter((item) => item.count > 0)
                    .map((item) => (
                      <Tag key={item.key} size="small">
                        {item.label} {item.count}
                      </Tag>
                    ))}
                  {mergePreview.total_links === 0 && (
                    <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                      没有关联资料需要迁移
                    </span>
                  )}
                </div>

                {mergePreview.conflicts.length > 0 && (
                  <div
                    style={{
                      border: '1px solid var(--crm-warning)',
                      borderRadius: 4,
                      padding: '10px 12px',
                      marginBottom: 10,
                      display: 'grid',
                      gap: 10,
                    }}
                  >
                    <div style={{ fontWeight: 600, fontSize: 13, color: 'var(--crm-warning)' }}>
                      合并前要先拿定主意（{mergePreview.conflicts.length} 处）
                    </div>
                    {mergePreview.conflicts.map((conflict) => (
                      <div key={conflict.key}>
                        <div style={{ fontSize: 13 }}>{conflict.label}</div>
                        <div
                          style={{
                            fontSize: 12,
                            color: 'var(--crm-text-3)',
                            margin: '2px 0 6px',
                          }}
                        >
                          {conflict.detail}
                        </div>
                        {conflict.key === 'customer_price' && conflict.items.length > 0 && (
                          <div style={{ display: 'grid', gap: 6, marginBottom: 8 }}>
                            {conflict.items.map((item) => (
                              <div key={`${item.source_rule_id}:${item.target_rule_id}`} style={{ padding: '8px 10px', borderRadius: 6, background: 'var(--crm-bg-2)', fontSize: 12 }}>
                                <strong>{String(item.sku_label ?? '商品资料缺失')}</strong>
                                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: '4px 12px', marginTop: 4 }}>
                                  <span>来源档案 · {String(item.source_range)} · {formatUnitPrice(String(item.source_price))}</span>
                                  <span>保留档案 · {String(item.target_range)} · {formatUnitPrice(String(item.target_price))}</span>
                                </div>
                              </div>
                            ))}
                            {conflict.items.length < conflict.count && (
                              <span>已列出前 {conflict.items.length} 对，共 {conflict.count} 对。所选处理方式适用于全部冲突</span>
                            )}
                          </div>
                        )}
                        {conflict.options.length > 0 && <Select
                          value={mergeResolutions[conflict.key]}
                          placeholder="请选择处理方式"
                          onChange={(value) =>
                            setMergeResolutions({
                              ...mergeResolutions,
                              [conflict.key]: value as string,
                            })
                          }
                          optionList={conflict.options.map((option) => ({
                            value: option.value,
                            label: option.label,
                          }))}
                          style={{ width: '100%' }}
                        />}
                      </div>
                    ))}
                  </div>
                )}

                <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{mergePreview.note}</div>
              </>
            )}
          </div>
        )}

        <div style={{ marginTop: 12 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 4 }}>
            合并原因（可选，会记入合并日志）
          </div>
          <Input value={mergeReason} onChange={setMergeReason} placeholder="如：重复录入" />
        </div>
      </Modal>

      <Modal
        title="跟进人"
        visible={followersVisible}
        onCancel={() => setFollowersVisible(false)}
        footer={<Button type="tertiary" onClick={() => setFollowersVisible(false)}>关闭</Button>}
        width={520}
        style={{ maxWidth: 'calc(100vw - 24px)' }}
      >
        <div className="customer-followers">
          <p className="customer-followers-note">跟进人均可查看客户和记录跟进，客户不设默认负责人</p>
          <ul className="customer-followers-list" aria-label="当前跟进人">
            {(customer.followers ?? []).map((follower) => (
              <li key={follower.user_id} className="customer-followers-row">
                <span className="customer-followers-name">{follower.name}</span>
                {can('customer:assign') && (
                  <div className="customer-followers-actions">
                    <Button size="small" theme="borderless"
                      onClick={() => {
                        setTransferFrom({ user_id: follower.user_id, name: follower.name })
                        setTransferTo(null)
                        setTransferSearch('')
                        setTransferKeyword('')
                        transferMutation.reset()
                        setTransferCustomerId(customerId)
                      }}
                    >转交</Button>
                    {customer.followers?.length === 1 ? (
                      <GuardedButton size="small" theme="borderless" type="danger" disabled
                        blockedReasons={['最后一位跟进人需先转交，或将客户放入公海']}
                      >移除</GuardedButton>
                    ) : (
                      <Popconfirm
                        title={`移除「${follower.name}」？`}
                        content="该同事将从此客户的跟进人名单移除，已有跟进记录会保留"
                        okText="确认移除"
                        cancelText="取消"
                        okButtonProps={{ type: 'danger', disabled: removeFollowerMutation.isPending }}
                        onConfirm={() => {
                          if (!removeFollowerMutation.isPending) removeFollowerMutation.mutate(follower.user_id)
                        }}
                      >
                        <Button size="small" theme="borderless" type="danger"
                          disabled={removeFollowerMutation.isPending}
                          loading={removeFollowerMutation.isPending && removeFollowerMutation.variables === follower.user_id}
                        >移除</Button>
                      </Popconfirm>
                    )}
                  </div>
                )}
              </li>
            ))}
            {!customer.followers?.length && (
              <li className="customer-followers-empty">暂无跟进人</li>
            )}
          </ul>
          {can('customer:assign') && (
            <div className="customer-followers-add">
              <FormLabel>添加跟进人</FormLabel>
              <div className="customer-followers-add-controls">
                <UserSearchSelect
                  queryScope="customer-follower"
                  enabled={followersVisible}
                  placeholder="按姓名或账号搜索同事"
                  value={followerToAdd}
                  onChange={(value) => setFollowerToAdd(value)}
                  style={{ width: '100%' }}
                />
                <GuardedButton theme="solid"
                  disabled={!followerToAdd}
                  blockedReasons={followerToAdd ? [] : ['请先选择同事']}
                  loading={addFollowerMutation.isPending}
                  onClick={() => addFollowerMutation.mutate()}
                >添加</GuardedButton>
              </div>
            </div>
          )}
        </div>
      </Modal>

      <FollowUpModal
        key={customerId}
        visible={followupVisible}
        onClose={() => setFollowupVisible(false)}
        target={{ customerId }}
        onCreated={invalidateCustomer}
      />
    </div>
  )
}
