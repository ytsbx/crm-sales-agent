import { useSkuOptions } from '../../shared/components/useSkuOptions'
import FactoryPriceSelect from './FactoryPriceSelect'
import { factoryPrices, type FactoryPrice } from '../../shared/api/inquiry'
import { OrderNumber } from '../../shared/components/OrderNumber'
import { CodeButton } from '../product/ProductCode'
import JstCancelOrderButton from '../order/JstCancelOrderButton'
import QuoteOrderButton from './QuoteOrderButton'
import SandboxOrderButton from './SandboxOrderButton'
import { costingTrial, CostingTrialLink } from './CostingTrialLink'
import QuoteInvoiceEditor from './QuoteInvoiceEditor'
import ExpressFreightPanel, { type FreightSelection } from '../logistics/ExpressFreightPanel'
import { customerLevelLabel } from '../../shared/customer-level'
import { displayName } from '../../shared/display-name'
import { showDownloadResult } from '../../shared/download-feedback'
import { requiredQuantityText } from '../../shared/number-input'
import { IconEditStroked, IconHistogram, IconInfoCircle, IconLink, IconList, IconPriceTag, IconRefresh, IconSend } from '@douyinfe/semi-icons'
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'
import QuoteItemPrices from './QuoteItemPrices'
import { formatBeijingDate, formatBeijingTime } from '../../shared/beijing-time'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { cloneElement, useEffect, useRef, useState, type ReactElement } from 'react'
import SampleFromSourceModal from '../sample/SampleFromSourceModal'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import FormLabel from '../../shared/components/FormLabel'
import HelpTip from '../../shared/components/HelpTip'
import { ConfirmRequiredModal, isConfirmRequired, confirmMessageOf } from '../../shared/components/ConfirmRequiredModal'
import BlockedHint from '../../shared/components/BlockedHint'
import StatusDot from '../../shared/components/StatusDot'
import GuardedButton from '../../shared/components/GuardedButton'
import {
  SECONDARY_ACTIONS,
  quoteGuide,
  quoteOrderMode,
  currentStage,
  quoteActions,
  quoteTodos,
} from '../../shared/quote-todo'
import { Button, Dropdown, Input, Modal, Popconfirm, Select, SideSheet, Table, Tabs, Tag, TextArea, Toast } from '@douyinfe/semi-ui'

import {
  linkMasterData,
  getQuoteMasterRefreshPreview,
  acceptQuote,
  addQuoteCharge,
  createQuoteVersion,
  declineQuote,
  deleteQuote,
  voidQuote,
  deleteQuoteCharge,
  downloadQuotePdf,
  getPriceDrift,
  getQuoteVersion,
  listQuoteVersions,
  markSent,
  refreshPrices,
  refreshQuoteCosts,
  setQuoteVersionItems,
  submitApproval,
  updateQuoteCharge,
  updateQuoteItem,
  updateQuoteVersion,
  withdrawApproval,
  type ApprovalRecordRow,
  type QuoteChargeRow,
  type QuoteVersion,
  type QuoteItemRow,
} from '../../shared/api/quote'
import { getCustomer, listContacts } from '../../shared/api/customer'
import { api, ApiError } from '../../shared/api/client'
import { newRequestKey } from '../../shared/api/requestKey'
import { useAuthStore } from '../../shared/store/auth'
import { listCustomInquiries, type CustomInquiryRow } from '../../shared/api/inquiry'
import { listInquiryApprovals } from '../../shared/api/dingtalk'
import AutoOaSync from '../../shared/components/AutoOaSync'
import { approvalProgress } from '../knowledge/approval-progress'
import SyncOaButton from '../../shared/components/SyncOaButton'
import { listSkusForPricing } from '../../shared/api/pricing'
import { usePermissions } from '../../shared/hooks/permissions'
import type { TagTone } from '../../shared/types'
import DetailHeader from '../../shared/components/DetailHeader'
import SectionCard from '../../shared/components/SectionCard'
import ContractDocsPanel from '../../shared/components/ContractDocsPanel'
import QuoteSendLogsPanel from './QuoteSendLogsPanel'
import BizDocPanel from '../../shared/components/BizDocPanel'
import EmptyState from '../../shared/components/EmptyState'
import PageLoading from '../../shared/components/PageLoading'
import WhatIfPanel from './WhatIfPanel'
import './quote-detail-layout.css'
import { optionMatcher } from '../../shared/components/optionMatch'
import RecordSearchSelect from '../../shared/components/RecordSearchSelect'
import { otherOption } from '../../shared/components/otherOption'
import {
  orderedChannels,
  rememberChannel,
  rememberedChannel,
  sendLogsQueryKey,
} from './sendChannel'

const STATUS_TONE: Record<string, TagTone> = {
  draft: 'grey',
  pending_approval: 'orange',
  approved: 'blue',
  sent: 'cyan',
  accepted: 'green',
  declined: 'red',
  approval_rejected: 'red',
  voided: 'grey',
}

const PAYMENT_TERMS_MAX_LENGTH = 128

/**
 * 收件人下拉里"不用联系人、手动填"这一项的哨兵值。
 *
 * 用一个不可能等于真实姓名的串（`\u0000` 开头）而不是「其他」两个字：
 * 客户真的有个联系人叫"其他"时，选人不会被误判成"手动填写"。
 */
const MANUAL_RECEIVER = '\u0000manual'

const CUSTOMER_FREIGHT_LABEL = '运费'
type QuoteFreightPayer = '' | 'company' | 'customer'
const QUOTE_FREIGHT_PAYERS = [
  { value: 'customer', label: '客户承担' },
  { value: 'company', label: '公司承担' },
]
const QUOTE_FREIGHT_GUIDE = '下单前请确认运费承担方和金额'

function quoteFloorText(item?: QuoteItemRow | null) {
  const floor = item?.review_floor ?? item?.minimum_price_snapshot
  return floor == null ? '—' : formatUnitPrice(floor, 'CNY')
}

function locateFreight(row: HTMLDivElement | null) {
  if (!row) return
  const input = row.querySelector('input')
  const target = input ?? row.querySelector<HTMLButtonElement>('.quote-payer button')
    ?? row.closest('#quote-charges')?.querySelector<HTMLElement>('.quote-document-fees [role="region"]')
  const section = target ?? row
  section.scrollIntoView({ block: 'center' })
  target?.focus({ preventScroll: true })
  input?.select()
}

function quoteFreightHint(payer: QuoteFreightPayer) {
  if (payer === 'company') return '公司承担的运费不向客户收取。无运费请填 0。'
  if (payer === 'customer') return '填写约定向客户收取的运费，计入报价应付合计'
  return '请选择承担方并填写金额。无运费时选公司承担，填 0。'
}

const CHARGE_AMOUNT_PATTERN = /^\d+(\.\d{1,2})?$/

function quoteFreightFields(payer: QuoteFreightPayer, amount: string) {
  if (!payer) throw new Error('请选择运费承担方')
  const value = parseChargeAmount(amount.trim(), false)
  if (payer === 'company') return { freight_payer: payer, amount: '0', company_freight: value }
  if (Number(value) <= 0) throw new Error('请填写向客户代收的运费金额')
  return { freight_payer: payer, amount: value }
}

const CHARGE_TYPES = [
  { value: 'logistics', label: '报价运费' },
  { value: 'packaging', label: '包装' },
  { value: 'tax', label: '税费' },
  { value: 'service', label: '服务费' },
  { value: 'discount', label: '优惠' },
  { value: 'other', label: '其他' },
]

/**
 * 附加费用金额的输入校验 —— **新增与修改共用这一份**（别各写一遍）。
 *
 * ⚠️ 不能写 `Number(raw || 0)`：空串会被静默转成 0，而 0 元在运费上意味着
 * "明确确认零运费"，于是一条"还没填金额"的费用会以 0 元落库、还被当成已确认，
 * 正式发送也放行。所以空输入必须显式拦住。
 */
function parseChargeAmount(raw: string, isDiscount: boolean): string {
  if (!raw) {
    throw new Error(
      isDiscount
        ? '请填写优惠金额（空输入不等于 0 元）'
        : '请填写金额',
    )
  }
  if (!CHARGE_AMOUNT_PATTERN.test(raw)) {
    throw new Error('金额必须是非负数字，最多两位小数')
  }
  return raw
}

/**
 * 批量录入的一行草稿。现货给 sku_id；定制件给 inquiry_id + 成本 + 报价
 * （定制件没有 SKU，也就没有价格规则可用，成本和报价必须人工给）。
 */
type ItemDraftRow = {
  mode: 'sku' | 'custom'
  sku_id?: number
  inquiry_id?: number
  quantity: string
  quoted_price: string
  price_edited?: boolean
  prices?: FactoryPrice[]
  spec?: string
  unit_cost: string
  remark: string
}

export default function QuoteDetailPage() {
  const params = useParams()
  const quoteId = Number(params.id)
  const [basisItemId, setBasisItemId] = useState<number>()
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedView = searchParams.get('view')
  const detailView = requestedView === 'versions' || requestedView === 'archive' ? requestedView : 'quote'
  const changeView = (view: string) => setSearchParams(current => {
    const next = new URLSearchParams(current)
    if (view === 'quote') next.delete('view')
    else next.set('view', view)
    return next
  })
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const currentUser = useAuthStore((state) => state.user)
  const { can } = usePermissions()
  const canManage = can('quote:manage')
  const [expiry, setExpiry] = useState<{id:number; date:string} | null>(null)
  const saveExpiry = useMutation({
    mutationFn: ({id, date}: {id:number; date:string}) => updateQuoteVersion(id, {valid_until: date}),
    onSuccess: async () => {
      await Promise.all(['quote-version', 'quote-versions', 'quotes', 'customer-quotes'].map(key =>
        queryClient.invalidateQueries({queryKey:[key]})))
      setExpiry(null)
      Toast.success('报价有效期已更新')
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const [paymentTermsDraft, setPaymentTermsDraft] = useState<{ versionId: number; text: string } | null>(null)
  const [flashPaymentTerms, setFlashPaymentTerms] = useState(false)
  const savePaymentTerms = useMutation({
    mutationFn: ({ versionId, text }: { versionId: number; text: string }) =>
      updateQuoteVersion(versionId, { payment_terms: text }),
    onSuccess: (_, { versionId }) => {
      setPaymentTermsDraft(null)
      // 改完这一行会重绘成新文案，亮一下让"改的是这里"有落点
      setFlashPaymentTerms(true)
      window.setTimeout(() => setFlashPaymentTerms(false), 1500)
      void queryClient.invalidateQueries({ queryKey: ['quote-version', versionId] })
      void queryClient.invalidateQueries({ queryKey: ['quote-versions', quoteId] })
      Toast.success('付款条件已保存')
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const [deliveryTermsDraft, setDeliveryTermsDraft] = useState<{ versionId: number; text: string } | null>(null)
  const saveDeliveryTerms = useMutation({
    mutationFn: ({ versionId, text }: { versionId: number; text: string }) =>
      updateQuoteVersion(versionId, { delivery_terms: text }),
    onSuccess: (_, { versionId }) => {
      setDeliveryTermsDraft(null)
      void queryClient.invalidateQueries({ queryKey: ['quote-version', versionId] })
      void queryClient.invalidateQueries({ queryKey: ['quote-versions', quoteId] })
      Toast.success('交付条款已确认')
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const [deleteVisible, setDeleteVisible] = useState(false)
  const deleteMutation = useMutation({
    mutationFn: () => deleteQuote(quoteId),
    onSuccess: () => {
      setDeleteVisible(false)
      Toast.success('报价单已删除')
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-quotes'] })
      navigate('/quotes', { replace: true })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const [voidVisible, setVoidVisible] = useState(false)
  const [voidReason, setVoidReason] = useState('')
  const voidMutation = useMutation({
    mutationFn: () => voidQuote(quoteId, voidReason.trim()),
    onSuccess: () => {
      setVoidVisible(false)
      setVoidReason('')
      Toast.success('报价已作废（记录保留）')
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      void queryClient.invalidateQueries({ queryKey: ['customer-quotes'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const versionsQuery = useQuery({
    queryKey: ['quote-versions', quoteId],
    queryFn: () => listQuoteVersions(quoteId),
    enabled: Number.isFinite(quoteId),
  })

  const requestedVersionId = searchParams.get('version') ? Number(searchParams.get('version')) : null
  /**
   * 这份报价的**所有**版本 id。
   *
   * 面板与"登记成功后失效缓存"必须用**同一个数组** —— 失效的键是按这个列表拼的，
   * 两处算法不一致（一处过滤、一处不过滤）就又会失效不到。
   */
  const allVersionIds = (versionsQuery.data ?? []).map((item) => item.id)
  const versionId = requestedVersionId !== null && allVersionIds.includes(requestedVersionId)
    ? requestedVersionId : allVersionIds[0]

  const linkedOrders = useQuery({
    queryKey: ['quote-jst-orders', versionId],
    queryFn: () => api.get<string[]>(`/quote-versions/${versionId}/jst-orders`),
    enabled: Boolean(versionId) && can('order:view') && can('quote:view'),
  })
  const detailQuery = useQuery({
    queryKey: ['quote-version', versionId],
    queryFn: () => getQuoteVersion(versionId!),
    refetchInterval: query => query.state.data?.submitted_jst_order_id &&
      !['已出库', '订单已取消'].includes(query.state.data.order_progress ?? '') ? 60000 : false,
    enabled: Boolean(versionId),
  })
  // 页签标题用报价单号，避免多个「报价详情」分不清
  useTabLabel(detailQuery.data?.quote?.quote_no)

  const [sampleVisible, setSampleVisible] = useState(false)
  const [priceTarget, setPriceTarget] = useState<QuoteItemRow | null>(null)
  const [newPrice, setNewPrice] = useState('')
  const [chargeVisible, setChargeVisible] = useState(false)
  const [invoiceVisible,setInvoiceVisible] = useState(false)
  const [freightPanelVisible, setFreightPanelVisible] = useState(false)
  const freightRow = useRef<HTMLDivElement>(null)
  const freightSaving = useRef<Promise<boolean> | null>(null)
  const [freightDraft, setFreightDraft] = useState<{
    version: number; chargeId?: number; payer: QuoteFreightPayer; amount: string; description: string; source?: string; feedback?: FreightSelection['feedback']
  }>()
  const [chargeForm, setChargeForm] = useState({ charge_type: 'logistics', description: '', amount: '', payer: '' as QuoteFreightPayer })
  /**
   * 正在改的那条费用（`null` = 没在改）。
   *
   * 为什么要单独一个：锁版之后「附加费用」里只有运费还能动，而从前那一列整个挂在
   * `editable` 上 —— 已审批通过的版本连「改」「删」都看不到，只剩「补填运费」一个
   * 按钮。用户想录真实运费就**只能再加一条**，而多条运费会被 `recalc_version`
   * 累加进总额（2026-10-14 那张「订单 501 / 报价 581」就是这么来的）。
   */
  const [editCharge, setEditCharge] = useState<QuoteChargeRow | null>(null)
  const [editChargeForm, setEditChargeForm] = useState({ description: '', amount: '', payer: '' as QuoteFreightPayer })
  const [sendVisible, setSendVisible] = useState(false)
  /**
   * 发送渠道默认值：**这个人上次用过的那个**（主人 2026-10-12 拍板）。
   *
   * 原来写死 `'邮件'`，于是"我连着 20 单都走企业微信"的人每单都要重选一次 ——
   * 默认值在教用户做错事。这里先读本地记忆，没有才用兜底值。
   */
  const [sendForm, setSendForm] = useState(() => ({
    channel: rememberedChannel(currentUser?.id),
    receiver: '',
    request_key: '',
  }))
  /** 收件人留空时的提示（必填，但点确认才提示，别一打开就红一片）。 */
  const [sendTouched, setSendTouched] = useState(false)
  /**
   * 收件人是不是"手动填写"这一支。
   *
   * ⚠️ **用显式状态，不要从值反推**。我第一版按"值不在联系人列表里"来判，
   * 结果**刚打开弹窗就露出一个空输入框**（那时的值就是空的、也不在任何列表里）——
   * 看起来像"默认要你手填"。显式状态才能区分"还没选"和"选了手动填写"。
   */
  const [manualReceiver, setManualReceiver] = useState(false)

  // 发送渠道的「其他」：选中后多一个输入框写具体渠道（不填就保持「其他」），
  // 写的内容直接存进 channel。选中即记住 —— 下次开这个弹窗就是它。
  const channelOption = otherOption({
    options: orderedChannels(currentUser?.id),
    value: sendForm.channel,
    onChange: (v) => {
      rememberChannel(currentUser?.id, v)
      setSendForm({ ...sendForm, channel: v })
    },
  })

  const [feedbackVisible, setFeedbackVisible] = useState(false)
  const [declineVisible, setDeclineVisible] = useState(false)
  const [declineReason, setDeclineReason] = useState('')
  const [submitVisible, setSubmitVisible] = useState(false)
  const [submitReason, setSubmitReason] = useState('')
  // 批量录入整版明细
  const [itemsVisible, setItemsVisible] = useState(false)
  const [itemRows, setItemRows] = useState<ItemDraftRow[]>([])

  const skusQuery = useQuery({
    queryKey: ['skus-for-pricing'],
    queryFn: listSkusForPricing,
    enabled: itemsVisible,
  })
  const skuOptions = useSkuOptions(itemsVisible ? skusQuery.data : undefined, true)
  /**
   * 可选定制需求：**只列这张报价所属客户的需求**（2026-10-12 主人提问核实）。
   *
   * 核实结果：这里原来拉的是 `listCustomInquiries({ page, page_size })`，
   * 把**全部客户**的需求都铺进下拉 —— 而需求列表接口本来就支持 `customer_id`
   * （`inquiry/router.py` 有那个参数），是这里没传。于是界面上能把 A 客户的需求
   * 选进 B 客户的报价，落库后需求编号/标题还会进快照、跟着对客文件流出去。
   * 后端已同步补上"需求与报价必须同一客户"的判据（`quote/service._build_custom_item_snapshot`），
   * 这里把下拉也收窄 —— 两层一起，界面上就不该出现选得动的错误选项。
   *
   * `customer_id` 还没读到时不发请求（enabled 里判），避免先拉一份"全部客户"的
   * 列表闪一下再换。
   */
  const quoteCustomerId = detailQuery.data?.quote?.customer_id
  const customerTermsQuery = useQuery({
    queryKey: ['customer', quoteCustomerId],
    queryFn: () => getCustomer(quoteCustomerId!),
    enabled: Boolean(quoteCustomerId) && can('customer:view') && canManage,
  })
  const customerFreightTerms = customerTermsQuery.data?.freight_terms?.trim()
  // 只取本客户需求的**总数**，用于空态说明；选项本身改为按需搜索（见下方下拉），
  // 不能再拿"第一页 100 条"充当全部。
  const inquiriesCountQuery = useQuery({
    queryKey: ['inquiries-for-quote-count', quoteCustomerId],
    queryFn: () => listCustomInquiries({ customer_id: quoteCustomerId, page: 1, page_size: 1 }),
    enabled: itemsVisible && Boolean(quoteCustomerId),
  })
  const customerHasInquiries = (inquiriesCountQuery.data?.total ?? 0) > 0
  /** 与原来本地筛的判据一致：本报价关联过的需求，或未被取代/归档且未挂别家报价的需求。 */
  const inquiryAccepted = (row: { oa_price_approved?: boolean; linked_quotes?: { id: number }[]; is_superseded?: boolean; status?: string }) =>
    Boolean(row.linked_quotes?.some((link) => link.id === quoteId)) ||
    (row.oa_price_approved === true && !row.linked_quotes?.length && !row.is_superseded && row.status !== 'archived')

  const patchRow = (index: number, patch: Partial<ItemDraftRow>) => {
    setItemRows((rows) => rows.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  }

  const openItemsEditor = () => {
    const rows = (detail?.items ?? []).map<ItemDraftRow>((item) => ({
      mode: item.is_custom ? 'custom' : 'sku',
      sku_id: item.sku_id ?? undefined,
      inquiry_id: item.inquiry_id ?? undefined,
      quantity: item.quantity_exact ?? String(item.quantity ?? ''),
      quoted_price: item.quoted_price_exact ?? String(item.quoted_price ?? ''),
      // 定制件的成本快照就是当初人工填的出厂单价，回填出来方便改
      spec: item.specification ?? undefined,
      unit_cost: item.is_custom ? String(item.cost_snapshot_exact ?? item.cost_snapshot ?? '') : '',
      remark: item.remark ?? '',
    }))
    setItemRows(rows.length ? rows : [{ mode: 'sku', quantity: '1', quoted_price: '', unit_cost: '', remark: '' }])
    setItemsVisible(true)
  }

  const itemsMutation = useMutation({
    mutationFn: () =>
      setQuoteVersionItems(
        version!.id,
        itemRows.map((row, index) => {
          const quantity = requiredQuantityText(row.quantity, `第 ${index + 1} 行数量`)
          // Omit an unedited price so the server resolves the applicable price at save time.
          const price = row.quoted_price.trim() || undefined
          if (version?.distribution_pricing && !price) throw new Error(`请填写第 ${index + 1} 行含运单价`)
          if (row.mode === 'custom') {
            if (!(Number(row.unit_cost) > 0)) throw new Error('第 ' + (index + 1) + ' 行请选择已登记的出厂价')
            return {
              spec_snapshot: row.spec || undefined,
              inquiry_id: row.inquiry_id,
              quantity,
              quoted_price: price,
              unit_cost: row.unit_cost.trim(),
              remark: row.remark.trim() || null,
            }
          }
          return {
            sku_id: row.sku_id,
            quantity,
            quoted_price: price,
            remark: row.remark.trim() || null,
          }
        }),
      ),
    onSuccess: (updated) => {
      Toast.success('明细已保存（整版替换）')
      // 保存后提示哪些商品资料需要补齐。
      // （详情页另有一条常驻提示，刷新也在）
      for (const warning of updated?.master_warnings ?? []) {
        Toast.warning({ content: warning, duration: 8 })
      }
      setItemsVisible(false)
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['price-drift', updated?.id] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 新建版本需要先确认：后端不带 confirm 会返回 42206 并给出说明，
  // 这里把它弹出来，用户确认后**带 confirm 重发**（onSuccess 才会照常触发）。
  const [gateMessage, setGateMessage] = useState('')
  const [gateRetry, setGateRetry] = useState<(() => void) | null>(null)
  const gate = (error: unknown, retry: () => unknown): boolean => {
    if (!isConfirmRequired(error)) return false
    setGateMessage(confirmMessageOf(error))
    // 包一层：`retry` 的返回值是 MutationResult，而 state 存的是 `() => void`
    setGateRetry(() => () => {
      retry()
    })
    return true
  }

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['opportunities'] })
    void queryClient.invalidateQueries({ queryKey: ['funnel'] })
    void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
    const versionRefresh = queryClient.invalidateQueries({ queryKey: ['quote-version'] })
    void queryClient.invalidateQueries({ queryKey: ['express-freight-batch'] })
    void queryClient.invalidateQueries({ queryKey: ['contract-builder-version-detail'] })
    void queryClient.invalidateQueries({ queryKey: ['quote-versions'] })
    void queryClient.invalidateQueries({ queryKey: ['quotes'] })
    void queryClient.invalidateQueries({ queryKey: ['approvals'] })
    void queryClient.invalidateQueries({ queryKey: ['customer'] })
    void queryClient.invalidateQueries({ queryKey: ['customers'] })
    void queryClient.invalidateQueries({ queryKey: ['customer-quotes'] })
    void queryClient.invalidateQueries({ queryKey: ['timeline'] })
    void queryClient.invalidateQueries({ queryKey: ['followups'] })
    void queryClient.invalidateQueries({ queryKey: ['notifications'] })
    void queryClient.invalidateQueries({ queryKey: ['notifications-unread'] })
    return versionRefresh
  }

  const detail = detailQuery.data
  const submittedOrderId = detail?.submitted_jst_order_id
  const submittedOrder = useQuery({
    queryKey: ['jst-order-detail', submittedOrderId],
    queryFn: () => api.get<{ can_cancel?: boolean }>(`/orders/jst/${submittedOrderId}`),
    enabled: Boolean(submittedOrderId) && can('order:view'),
    retry: false,
  })
  const hasActiveOrder = detail?.has_active_order ?? (detail?.quote?.status === 'converted')
  const orderLocked = Boolean(hasActiveOrder || submittedOrderId || (detail?.order_progress && detail.order_progress !== '订单已取消'))
  const hasOrderHistory = orderLocked || Boolean(detail?.has_order_history || detail?.version_order_cancelled)
  const version = detail?.version
  const quote = detail?.quote
  const locateFromList = searchParams.get('focus') === 'freight' && detailView === 'quote'
  useEffect(() => {
    if (!locateFromList || !version?.id) return
    const frame = requestAnimationFrame(() => locateFreight(freightRow.current))
    return () => cancelAnimationFrame(frame)
  }, [locateFromList, version?.id])
  /**
   * 收件人下拉：这个客户的联系人（后端已按权限脱敏，姓名/职位不受影响）。
   *
   * ⚠️ 这两个查询必须放在 `quote` / `versionId` 声明**之后** —— 放前面会
   * "use before declaration"（我第一版就放错了位置，tsc 直接报出来）。
   */
  const contactsQuery = useQuery({
    queryKey: ['customer-contacts', quote?.customer_id],
    queryFn: () => listContacts(quote!.customer_id),
    enabled: sendVisible && Boolean(quote?.customer_id),
  })

  /**
   * 收件人下拉的选项：这个客户的联系人。
   *
   * 值是**姓名**：后端 `receiver` 是 `String(128)` 的自由文本，存姓名既能对上人，
   * 又不会把脱敏过的手机号/企微号（带星号）写进库 —— 那种值一旦落库就永久残了，
   * 而且审计里看起来像真号码。
   */
  const contactOptions = (contactsQuery.data ?? []).map((contact) => ({
    value: contact.name,
    label: [contact.name, contact.title].filter(Boolean).join(' · '),
  }))

  /**
   * 关联询价的天初 OA 审批。
   *
   * 定制明细上记着 `inquiry_id`，那层「核价 / 报价复核」是在询价单上走的。
   * 报价页只说自己这版"还没批"，用户会以为流程卡死；把询价那层的轮次和状态
   * 摆出来，才知道到底堵在哪一层。只读展示 + 各自一个「立即同步」，
   * 判断权仍在后端，前端不替任何人放行。
   */
  const linkedInquiries = (() => {
    const seen = new Map<number, string | null>()
    for (const item of detail?.items ?? []) {
      if (item.inquiry_id) seen.set(item.inquiry_id, item.inquiry_no ?? null)
    }
    return Array.from(seen, ([id, inquiryNo]) => ({ id, inquiryNo }))
  })()
  const linkedInquiryKey = linkedInquiries.map((row) => row.id).join(',')
  const inquiryApprovalsQuery = useQuery({
    queryKey: ['quote-linked-inquiry-approvals', linkedInquiryKey],
    queryFn: async () => Promise.all(linkedInquiries.map(async (row) => ({
      inquiry: row,
      instances: await listInquiryApprovals(row.id),
    }))),
    enabled: linkedInquiries.length > 0,
  })
  const inquiryApprovalRows = (inquiryApprovalsQuery.data ?? []).map(({ inquiry, instances }) => {
    // 同一条需求可能被驳回重提多次：最新一轮先看轮次号，再看记录 id
    const latest = [...instances].sort((a, b) => (b.submit_round ?? 0) - (a.submit_round ?? 0) || b.id - a.id)[0]
    /**
     * 这一层到底走到哪个阶段：核价、报价复核是天初 OA 询价单里的**节点**，
     * 不单独占一张审批实例。所以阶段名从同步回来的 tasks 里取，
     * 不去按模板猜顺序 —— 模板改了，猜的那套就错。
     *   · 待审：还没办完的节点（待处理/处理中）；
     *   · 已通过：走完的节点全列出来；
     *   · 没同步过结果：留空，不编。
     */
    const stageText = (() => {
      if (!latest?.result) return ''
      const tasks = approvalProgress(latest.result).filter((entry) => entry.kind === 'task')
      if (tasks.length === 0) return ''
      const open = tasks.filter((entry) => entry.status.includes('待处理') || entry.status.includes('处理中'))
      const nodes = (open.length > 0 ? open : tasks).map((entry) => entry.node)
      return [...new Set(nodes)].join(' / ')
    })()
    /**
     * 报价这一关单独看 `business_stages.quotation`：
     * 整张询价单可能是 pending（后面还有打样、备货节点在办），
     * 但核价/报价复核这一关已经过了 —— 那就能正式报价。
     * 只看整单状态会把"已可报价"误显示成"待审批"，所以这里单独取。
     */
    const quotation = (() => {
      const stages = (latest?.result as { business_stages?: Record<string, unknown> } | null | undefined)?.business_stages
      const node = stages?.quotation as { status?: string; label?: string } | undefined
      if (!node || typeof node !== 'object') return null
      return { approved: node.status === 'approved' }
    })()
    return { key: inquiry.id, inquiry, latest, stageText, quotation }
  })

  const isCurrentVersion = Boolean(version && quote?.current_version_id === version.id)
  const rejection = version?.approval_status === 'rejected'
  const rejectionRecord = rejection
    ? detail?.approval?.records.findLast((record) => record.action === 'reject')
    : undefined
  const approvalSummary = detail?.approval?.summary
  const approvalReason = approvalSummary?.reason?.trim()
  const approvalTriggers = (approvalSummary?.offending ?? []).filter(
    item => item.sku_code !== '整单（优惠后）' || item.reason?.trim() !== approvalReason,
  )
  const missingApprovalReason = detail?.approval?.status === 'pending' && !approvalReason && approvalTriggers.length === 0
  const approvalAssignee = approvalSummary?.current_assignee_name
  const awaitingFinance = detail?.approval?.current_node === 'co_sign'
  const assignedApprover = typeof approvalAssignee === 'string' ? approvalAssignee.trim() : ''
  const editable = !orderLocked && isCurrentVersion && version?.approval_status === 'not_submitted' && !version?.sent_at
  /**
   * 锁版之后能不能**补/改运费**（主人 2026-10-12 拍板，方案 A+B）。
   *
   * 后端的判据是 `ensure_charge_change_allowed`：只有「物流」类费用放行。
   * 前端这里只是把入口露出来 —— 真正的拒绝在后端。
   */
  const canEditFreightOnly = Boolean(
    canManage && !orderLocked && isCurrentVersion && version && !version.accepted_at
    && (version.approval_status === 'pending' || version.approval_status === 'approved' || version.sent_at),
  )
  const canRespond = version?.distribution_pricing && !orderLocked && isCurrentVersion && quote?.status === 'sent' && Boolean(version?.sent_at)
    && version?.approval_status === 'approved' && !version.accepted_at && !version.declined_at
  /**
   * 这一版**已经有的那条运费**（没有就是 `undefined`）。
   *
   * 后端 `ensure_single_logistics_charge` 只允许一个版本有一条运费 —— 多条会被
   * 静默累加进总额。这里拿它把「补填运费」提前挡住并**说清去哪改**，
   * 而不是让用户填完一整个弹窗再吃一个拒绝。
   */
  const existingFreight = (detail?.charges ?? []).find((item) => item.is_logistics)

  // 动作消失也要给理由（主人 2026-10-12 原话：「这种我点又点不了，又不给提示为什么点不了，
  // 这种体验很不好，类似的情况都要修」）。「提交审批 / 批量录入 / 添加费用」三个入口都挂在
  // `canManage && editable` 上（判据见上面 `const editable`）：切到历史版本、版本已发送、审批通过之后
  // 它们**整块不渲染**，页面上一个字都不说 —— 用户只看到按钮没了。
  // pending / rejected 那两种情形页面上已有 Tag 说明（该版本正在审批中 / 审批未通过），
  // 这里只补没人说的这几种，能不能改的判据一个字没动。理由块见 shared/components/BlockedHint.tsx。
  const confirmedVersionLabel = approvalSummary?.auto_passed ? '按规则自动通过' : version?.approval_required ? '审批通过' : '已确认（无需审批）'
  const versionEditBlockedReason = !version || !canManage || orderLocked
    ? ''
    : !isCurrentVersion
      ? `历史版本（V${version.version_no}）不能再提交审批、录入明细或加费用；要改请切到当前版本或新建一版`
      : version.sent_at
        ? '已发送给客户，明细和费用不可改（运费例外）；要改请新建一版'
        : version.approval_status === 'approved'
          ? `${confirmedVersionLabel}，明细和费用不可改（运费例外）；要改请新建一版`
          : ''

  // A09 后半：草稿版本检测"价格已有更新"（系统带价的明细与当前适用价比对）
  const driftQuery = useQuery({
    queryKey: ['price-drift', version?.id, version?.distribution_pricing],
    queryFn: () => getPriceDrift(version!.id),
    enabled: Boolean(editable && version && !version.distribution_pricing),
  })

  // 主数据刷新：**先看预览再确认**（issue 建议第 5 条）。
  // 名称/规格/单位是印给客户的，刷新会改掉它们 —— 让人先看清"从什么变成什么"。
  const [masterPreviewOpen, setMasterPreviewOpen] = useState(false)
  const masterPreviewQuery = useQuery({
    queryKey: ['quote-master-preview', version?.id],
    queryFn: () => getQuoteMasterRefreshPreview(version!.id),
    enabled: masterPreviewOpen && Boolean(version),
  })

  const refreshMutation = useMutation({
    mutationFn: () => refreshPrices(version!.id),
    onSuccess: (price) => {
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['price-drift', version!.id] })
      Toast.success(`重新核价：${price.refreshed} 条已刷新、${price.skipped} 条未动`)
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const refreshProductInfo = useMutation({
    mutationFn: () => linkMasterData(version!.id),
    onSuccess: (result) => {
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['quote-master-preview', version!.id] })
      setMasterPreviewOpen(false)
      if (result.missing_count) Toast.warning(result.message)
      else Toast.success(result.message)
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const costRefreshMutation = useMutation({
    mutationFn: () => refreshQuoteCosts(versionId!),
    onSuccess: () => { Toast.success('草稿成本已更新，报价单价未改变'); refresh() },
    onError: (error: Error) => Toast.error(error.message),
  })

  const priceMutation = useMutation({
    mutationFn: () => updateQuoteItem(priceTarget!.id, { quoted_price: newPrice.trim() }),
    onSuccess: (item) => {
      Toast.success(
        item.approval_required ? '已改价：该明细超出你的价格权限，提交后会走审批' : '已改价',
      )
      // 改价重算明细时，也提示缺少的商品资料。
      // （详情页另有一条常驻提示，不依赖这次 Toast）
      for (const warning of item.master_warnings ?? []) {
        Toast.warning({ content: warning, duration: 8 })
      }
      setPriceTarget(null)
      setNewPrice('')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const versionAttemptKey = `crm:quote-version:${currentUser?.id}:${quoteId}`
  const versionMutation = useMutation<QuoteVersion, Error, string | undefined>({
    mutationFn: (requestKey) => createQuoteVersion(quoteId, Boolean(requestKey), requestKey),
    onSuccess: (created) => {
      sessionStorage.removeItem(versionAttemptKey)
      Toast.success(`已创建 V${created.version_no}`)
      setSearchParams({ version: String(created.id) })
      refresh()
    },
    onError: (error, requestKey) => {
      if (!requestKey && gate(error, () => submitVersion(true))) return
      if (requestKey && error instanceof ApiError && (error.status === 400 || error.status === 422)) {
        sessionStorage.removeItem(versionAttemptKey)
      } else if (requestKey && (!(error instanceof ApiError) || !error.status || error.status >= 500 || error.status === 409)) {
        Toast.error('创建结果待确认，请再次点击「新建版本」查询')
        return
      }
      Toast.error(error.message)
    },
  })

  const submitVersion = (confirmed = false) => {
    let requestKey: string | undefined
    try {
      requestKey = sessionStorage.getItem(versionAttemptKey) ?? undefined
      if (!requestKey && confirmed) {
        requestKey = newRequestKey()
        sessionStorage.setItem(versionAttemptKey, requestKey)
      }
    } catch {
      Toast.error('暂时无法保存提交编号，请刷新后重试')
      return
    }
    versionMutation.mutate(requestKey)
  }

  const submitMutation = useMutation({
    mutationFn: (direct: boolean) => submitApproval(versionId!, direct ? undefined : submitReason),
    onSuccess: (data, direct) => {
      if (data.version.approval_status === 'pending') Toast.success('已提交审批')
      else if (data.auto_passed) Toast.success('报价已按规则自动通过')
      else if (!direct) Toast.success(data.approval_required ? '审批已通过' : '报价已确认')
      setSubmitVisible(false)
      setSubmitReason('')
      refresh()
    },
  })

  const withdrawMutation = useMutation({
    mutationFn: () => withdrawApproval(versionId!),
    onSuccess: () => {
      Toast.success('已撤回审批')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const sendMutation = useMutation({
    mutationFn: () => markSent(versionId!, sendForm),
    onSuccess: () => {
      Toast.success(`已登记：通过${sendForm.channel}发给${sendForm.receiver}`)
      rememberChannel(currentUser?.id, sendForm.channel)
      setSendVisible(false)
      setSendTouched(false)
      refresh()
      // 刚登记的那条要立刻出现在下面的发送记录里
      void queryClient.invalidateQueries({
        // 键从这里取，别在页面里再写一遍字面量 —— 两个键对不上就永远失效不到
        queryKey: sendLogsQueryKey(allVersionIds),
      })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  /** 确认登记：收件人必填（留空的话事后无从查证发给了谁）。 */
  function submitSend() {
    setSendTouched(true)
    if (!sendForm.receiver.trim()) {
      Toast.error('请选择或填写接收人')
      return
    }
    sendMutation.mutate()
  }

  const acceptMutation = useMutation({
    mutationFn: () => acceptQuote(versionId!),
    onSuccess: () => {
      Toast.success('已记录客户接受')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const declineMutation = useMutation({
    mutationFn: () => declineQuote(versionId!, declineReason.trim() || undefined),
    onSuccess: () => {
      Toast.success('已记录客户拒绝')
      setDeclineVisible(false)
      setDeclineReason('')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const saveFreight = useMutation({
    mutationFn: async (draft: NonNullable<typeof freightDraft>) => {
      const values = {
        ...quoteFreightFields(draft.payer, draft.amount),
        ...(draft.feedback ? {freight_feedback: {...draft.feedback, quote_version_id: draft.version}} : {}),
        description: draft.description,
      }
      if (draft.chargeId) await updateQuoteCharge(draft.chargeId, values)
      else await addQuoteCharge(draft.version, { ...values, charge_type: 'logistics', is_discount: false })
    },
    onSuccess: async (_, draft) => {
      await refresh()
      setFreightDraft(current => current === draft ? undefined : current)
      Toast.success('运费已保存')
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const chargeMutation = useMutation({
    mutationFn: () => {
      const isDiscount = chargeForm.charge_type === 'discount'
      const fields = chargeForm.charge_type === 'logistics'
        ? quoteFreightFields(chargeForm.payer, chargeForm.amount)
        : { amount: parseChargeAmount(chargeForm.amount.trim(), isDiscount) }
      return addQuoteCharge(versionId!, {
        charge_type: chargeForm.charge_type,
        description: chargeForm.description,
        ...fields,
        // 折扣：前端传**正数**，后端负责归一成负数入库（库里恒为负数）
        is_discount: isDiscount,
      })
    },
    onSuccess: (saved) => {
      Toast.success('已添加附加费用')
      if(saved.freight_feedback) Toast.info(saved.freight_feedback.message)
      setChargeVisible(false)
      setChargeForm({ charge_type: 'logistics', description: '', amount: '', payer: '' as QuoteFreightPayer })
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  /**
   * 改一条已有的费用（后端 `PATCH /quote-charges/{id}`）。
   *
   * 只传说明与金额：分类码在锁版之后不能改（后端 `ensure_charge_change_allowed`
   * 会拒），而在草稿态想改分类，直接删了重加更直白 —— 所以这里不暴露分类下拉。
   */
  const updateChargeMutation = useMutation({
    mutationFn: () => {
      if (!editCharge) throw new Error('没有选中要修改的费用')
      const fields = editCharge.is_logistics
        ? quoteFreightFields(editChargeForm.payer, editChargeForm.amount)
        : { amount: parseChargeAmount(editChargeForm.amount.trim(), editCharge.is_discount) }
      return updateQuoteCharge(editCharge.id, {
        description: editChargeForm.description,
        ...fields,
      })
    },
    onSuccess: (saved) => {
      Toast.success('已保存并重算合计')
      if(saved.freight_feedback) Toast.info(saved.freight_feedback.message)
      setEditCharge(null)
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  /**
   * 打开「改这条费用」的弹窗。
   *
   * 折扣在库里恒为**负数**（`recalc_version` 直接代数相加），而界面上一直让用户
   * 填正数、由后端归一 —— 回填时要把符号转回来，否则编辑框里是 `-50`，
   * 一点保存就被"金额最多两位小数"拦下（看着像校验坏了）。
   */
  const openChargeEditor = (record: QuoteChargeRow) => {
    if(record.charge_type==='tax') {setInvoiceVisible(true);return}
    const amount = record.freight_payer_code === 'company' ? record.company_freight ?? '' : record.amount_exact ?? String(record.amount)
    setEditCharge(record)
    setEditChargeForm({
      description: record.description ?? '',
      amount: record.is_discount ? amount.replace(/^-/, '') : amount,
      payer: record.freight_payer_code ?? '',
    })
  }

  if (versionsQuery.isLoading || detailQuery.isLoading) {
    return <PageLoading />
  }
  const failedQuoteQuery = versionsQuery.isError ? versionsQuery : detailQuery
  const quoteLoadFailed = failedQuoteQuery.isError
    && !(failedQuoteQuery.error instanceof ApiError && [403, 404].includes(failedQuoteQuery.error.status ?? 0))
  if (!detail || !version || !quote) {
    return (
      <div className="page-container">
        <EmptyState
          title={quoteLoadFailed ? '报价加载失败' : '报价单不存在或无权查看'}
          hint={quoteLoadFailed ? '请重试加载这张报价' : '请核对报价链接，或回报价中心重新选择'}
        />
        <div style={{ display: 'flex', justifyContent: 'center', paddingBottom: 24 }}>
          {quoteLoadFailed && <Button type="primary" theme="solid" onClick={() => void failedQuoteQuery.refetch()}>重试</Button>}
          <Button theme={quoteLoadFailed ? 'borderless' : 'solid'} type="primary" onClick={() => navigate('/quotes')}>返回报价中心</Button>
        </div>
      </div>
    )
  }

  /**
   * 这一版是不是**旧口径**（`base_cost` 含运费）。
   *
   * 2026-10-09「产品价格与运费分离」：新报价的产品单价不含运费、运费代收代付，
   * 所以成本列不再加单件运费、单价要标"不含运费"。历史版本留在老口径上，
   * 页面显示也必须跟着它自己的口径走 —— 否则会用今天的公式解释当时的数字。
   *
   * 判据取自后端返回的 `pricing_basis`（版本上冻结的），**不在前端猜**。
   */
  const legacyBasis = version.pricing_basis === 'legacy'
  /** 后端算好的金额汇总；老后端没这个键时退回用 version 上的字段，保证不白屏 */
  const summary = detail.summary ?? {
    goods_amount: version.subtotal_amount,
    logistics_amount: version.logistics_amount ?? 0,
    other_charge_amount: version.other_charge_amount ?? 0,
    charge_amount: version.charge_amount,
    discount_amount: version.discount_amount,
    total_amount: version.total_amount,
    pricing_basis: version.pricing_basis,
    pricing_basis_label: version.pricing_basis_label,
  }
  const cny = (value: number | string) => formatMoney(toTwoDecimals(value), 'CNY')
  const otherFees = summary.other_fee_excluding_tax_exact ?? summary.other_charge_amount_exact ?? summary.other_charge_amount
  const invoiceTax = summary.invoice_tax_amount_exact ?? version.invoice_tax_amount_exact ?? '0'
  const freights = detail.charges.filter(charge => charge.is_logistics)
  const singleFreight = freights.length === 1 ? freights[0] : undefined
  const additionalCharges = detail.charges.filter(charge =>
    charge !== singleFreight && (!version.invoice_type || charge.charge_type !== 'tax')
  )
  const removeCharge = async (record: QuoteChargeRow) => {
    try {
      await deleteQuoteCharge(record.id)
      refresh()
    } catch (error) {
      Toast.error(`费用删除失败：${error instanceof Error ? error.message : '请重试'}`)
    }
  }

  /** 运费未确认的人话原因（后端给）；有值就要一直显示 */
  const freightUnconfirmed = detail.freight_unconfirmed_reason ?? null
  const pdfBlockedReasons = version.approval_status !== 'approved'
    ? [version.approval_status === 'pending' ? '审批通过后可下载报价 PDF'
      : detail.price_review?.blocked_reason ?? (detail.price_review?.requires_approval ? '请先提交审批' : '请先确认报价')]
    : [
        ...(detail.cost_problems?.length ? ['请先补齐报价成本'] : []),
        ...(!version.sent_at && detail.master_warnings?.length ? ['请先补齐商品资料'] : []),
        ...(freightUnconfirmed ? ['请先确认运费'] : []),
      ]
  const downloadCurrentPdf = () => void showDownloadResult(
    downloadQuotePdf(version.id, `${quote.quote_no}-V${version.version_no}.pdf`),
  )


  // 「这一步还差什么」的清单（判据在 shared/quote-todo.ts，单一真源）
  const canCreateSandboxOrder = quote.sandbox_order_enabled === true
    && quote.status === 'accepted' && quote.current_version_id === version.id
  const approvalItemCount = detail.items.filter(item => item.approval_required).length
  const requiresApproval = detail.price_review?.requires_approval ?? (version.approval_required || approvalItemCount > 0)
  const priceBlock = detail.price_review?.blocked_reason
  const quoteTodoList = version.distribution_pricing && version.accepted_at ? [] : quoteTodos({
    canCreateSandboxOrder,
    itemCount: detail.items.length,
    costProblems: detail.cost_problems?.map((p) => `${p.label}：${p.reason}`),
    masterWarnings: detail?.master_warnings,
    freightUnconfirmedReason: freightUnconfirmed,
    approvalStatus: version?.approval_status,
    distribution: !!version.distribution_pricing,
    approvalRequired: requiresApproval,
    approvalItemCount,
    sentAt: version?.sent_at,
    acceptedAt: version?.accepted_at,
    declinedAt: version?.declined_at,
    converted: hasActiveOrder,
  })
  const needsQuoteItems = quoteTodoList[0]?.key === 'items_missing'
  const hasQuoteItems = detail.items.length > 0
  const missingCodes = detail.items.filter(i => i.is_custom && i.inquiry_id && !i.fulfillment_sku_code).length
  const emptyDraft = !hasQuoteItems && quote.status === 'draft' && editable
  const canRequestSample = hasQuoteItems && can('sample:manage')
  const canRefreshItemDetails = canManage && editable
    && detail.items.some((item) => item.sku_id != null) && !detail.master_warnings?.length
  const orderMode = isCurrentVersion && !canCreateSandboxOrder && !hasActiveOrder
    && !detail.version_order_cancelled && !detail.submitted_jst_order_id && detail.order_progress !== '已关联订单'
    ? quoteOrderMode(quote.status, version.approval_status, version.distribution_pricing, requiresApproval) : null
  const canFillFreight = canManage && (editable || canEditFreightOnly)
  const canEstimateFreight = can('product:view')
  const canApplyFreightEstimate = canFillFreight && freights.length <= 1 && detail.items.length === 1 && detail.items[0]?.sku_id != null
  const draft = freightDraft?.version === version.id && freightDraft?.chargeId === singleFreight?.id
    ? freightDraft : undefined
  const distribution = !!version.distribution_pricing
  const payer = distribution ? 'company' : draft?.payer ?? singleFreight?.freight_payer_code ?? ''
  const freightAmount = draft?.amount ?? (payer === 'company'
    ? singleFreight?.company_freight ?? ''
    : singleFreight && Number(singleFreight.amount) > 0 ? Number(singleFreight.amount).toFixed(2) : '')
  // 已输入有效金额时，点下单会先等待运费保存，避免强制多点一次。
  const validDraft = draft && payer && CHARGE_AMOUNT_PATTERN.test(freightAmount.trim())
    && (payer === 'company' || Number(freightAmount) > 0)
  const needsApproval = orderMode === 'approval'
  const needsFreight = !orderLocked && (orderMode === 'check' || orderMode === 'ready')
    && (draft ? !validDraft : !!detail.order_freight_reason)
  const freightPrompt = needsFreight
    ? version.accepted_at ? '本版已锁定，请新建版本补齐运费后下单。'
      : draft ? '请填写运费。无运费时选公司承担，填 0。' : detail.order_freight_reason
    : null
  const guideTodo = quoteGuide(quoteTodoList, orderMode, priceBlock, freightPrompt)
  const showOrder = canManage && !priceBlock && (orderMode === 'check' || orderMode === 'ready')
    && (orderLocked || ['submit_approval', 'send_to_customer', 'await_customer', 'record_in_jst'].includes(guideTodo?.key ?? ''))
  const freightValues = {
    version: version.id, chargeId: singleFreight?.id, payer, amount: freightAmount,
    description: draft?.description ?? singleFreight?.description ?? '', source: draft?.source, feedback: draft?.feedback,
  }
  const focusFreight = () => requestAnimationFrame(() => {
    const input = freightRow.current?.querySelector('input')
    input?.focus()
    input?.select()
  })
  const cancelFreight = () => {
    if (!freightSaving.current) {
      setFreightDraft(undefined)
      saveFreight.reset()
    }
  }
  // 回车、离开编辑区和紧接着点下单共用同一次请求。
  const submitFreight = (): Promise<boolean> => {
    if (freightSaving.current) return freightSaving.current
    if (!canFillFreight || !draft) return Promise.resolve(true)
    if (!draft.amount.trim() && !singleFreight && !draft.description.trim()) {
      cancelFreight()
      return Promise.resolve(true)
    }
    const saving = saveFreight.mutateAsync(draft)
      .then(() => true, () => false)
      .finally(() => { freightSaving.current = null })
    freightSaving.current = saving
    return saving
  }
  const onFreightKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return
    if (event.key === 'Escape') { cancelFreight(); return }
    if (event.key !== 'Enter') return
    event.preventDefault()
    event.stopPropagation()
    if (!event.repeat) void submitFreight()
  }
  const choosePayer = (next: QuoteFreightPayer) => {
    if (next !== payer) {
      saveFreight.reset()
      setFreightDraft({ ...freightValues, payer: next })
    }
    focusFreight()
  }
  const applyFreightEstimate = (selection: FreightSelection) => {
    setFreightDraft({ ...freightValues, payer: payer || 'customer', amount: Number(selection.amount).toFixed(2), source: selection.source, feedback: selection.feedback })
    setFreightPanelVisible(false)
    freightRow.current?.scrollIntoView({ block: 'center' })
    focusFreight()
  }

  const prepareOrder = async () => {
    if (orderLocked) return true // 原单回查
    if (quote.status !== 'accepted' && quote.valid_until && quote.valid_until < formatBeijingDate(new Date())) {
      Toast.error('报价已过有效期，请先更新有效期')
      return false
    }
    if (!await submitFreight()) return false
    if (orderMode !== 'check') return orderMode === 'ready'
    if (submitMutation.isPending) return false
    try {
      const result = await submitMutation.mutateAsync(true)
      if (result.version.id !== version.id || result.version.approval_status !== 'approved') return false
      if (missingCodes > 0) {
        Toast.info('报价已确认，请在定制明细中关联商品后下单')
        document.getElementById('quote-items')?.scrollIntoView({ block: 'center' })
        return false
      }
      return true
    } catch (error) {
      Toast.error((error as Error).message)
      return false
    }
  }

  const itemColumns = [
    {
      title: '产品名称 / 需求',
      dataIndex: 'sku_code',
      // 1024 下七列合计 870px，卡内只有 699px：表格只能横向滚动，
      // 右端「审批 / 操作」被切成半个字。七列按"够用"重排为
      // 145/60/105/85/110/85/100 = 690，1024 正好放下。
      // 宽屏（2026-11-18）：其余六列合计 545 是死的，首列写 145 时 Semi 把
      // 多出来的 400 多像素平摊给所有列 —— 结果别的列变宽、产品名称还挤在
      // 145 里折三行。首列改成吃剩余宽度：1024 下仍是 154（和原来一样能放下），
      // 1440 下变成 500+，名称一行说完。
      width: '100%',
      // Semi 的单元格默认 `nowrap + ellipsis + overflow:hidden`：文案超过列宽就被裁成
      // 一个「…」，只在 render 里写 whiteSpace 不够（格子自己的 nowrap 仍会接管）。
      // 这一列是识别列，宁可折成两行也不能只剩省略号（2026-11-17 视觉审视 V2-06）。
      onCell: () => ({ style: { whiteSpace: 'normal' as const, textOverflow: 'clip', overflow: 'visible' } }),
      // 定制项（场景09）没有 SKU：显示需求编号 + 定制标记，
      // 否则这一格会是空的，看的人不知道这条是什么
      // 名称在上、编码辅助展示；规格仍保留独立列。
      // 从前这里只渲染 `sku_code`，而接口早就返回了 `sku_name`
      // （`quote_items.sku_name_snapshot`）—— 满屏 `TP-1210-ST` 这种编码，
      // 看的人不知道是哪件东西（主人 2026-10-10 指出）。
      render: (v: string | null, record: QuoteItemRow) => (
        <div style={{ lineHeight: 1.5 }}>
          {/* 名称在窄屏被挤时不再只剩「…」：允许折行，鼠标停上去给完整名称
              （2026-11-17 视觉审视 V2-06：首列是识别列，不能只剩省略号） */}
          {/* 表格单元格默认 `nowrap + ellipsis`，只写 overflowWrap 不生效 ——
              必须显式 whiteSpace: normal 才能折行（实测：内层 div 宽 474 被 190 宽的格子裁成「…」） */}
          <div
            title={displayName(record.sku_name) || v || '未命名产品'}
            style={{ overflowWrap: 'anywhere', whiteSpace: 'normal' }}
          >
            {displayName(record.sku_name) || v || '未命名产品'}
            {record.is_custom && (
              <Tag size="small" type="light" style={{ marginLeft: 6 }}>
                定制
              </Tag>
            )}
          </div>
          {record.is_custom && record.inquiry_id && <div style={{display:'flex',gap:12,alignItems:'center',flexWrap:'wrap',marginTop:6}}>
            {record.fulfillment_sku_code && <Tag>下单编码 {record.fulfillment_sku_code}</Tag>}
            {canManage && version.id === quote.current_version_id && !detail.submitted_jst_order_id &&
              (!detail.order_progress || detail.order_progress === '订单已取消') && (orderMode === 'ready' ?
                <CodeButton inquiry={record.inquiry_id} label={record.fulfillment_sku_code ? '更换商品' : '关联商品 / 申请编码'}
                  line={{quote:quote.id,version:version.id,item:record.id,previous:record.fulfillment_sku_id,
                    code:record.fulfillment_sku_code,name:record.sku_name}}/> :
                <CodeButton inquiry={record.inquiry_id}/>)}
          </div>}
          {/* 规格并进这一格，不再单占一列：它和产品是「同一条东西」的两行字，
              分两列反而要多横着看一次（十二列挤在 1130 里就是这个代价）。 */}
          {(record.specification || (v && record.sku_name)) && (
            /* 副行（规格 · 编码）在 1024 下会跟着名称一起折，把行高撑到五行：
               143px 的首列放不下「来源未记录采购数量 - XQ202610120002」。
               名称照旧折行（识别列不能只剩省略号），副行改为单行省略 + 悬停看全，
               行高回落到三行（2026-11-19）。 */
            <div
              title={[record.specification || '', v && record.sku_name ? v : ''].filter(Boolean).join(' · ')}
              style={{
                fontSize: 12,
                color: 'var(--crm-text-3)',
                whiteSpace: 'nowrap',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
              }}
            >
              {[record.specification || '', v && record.sku_name ? v : ''].filter(Boolean).join(' · ')}
            </div>
          )}
        </div>
      ),
    },
    /* 52 → 72：52 那会儿实测单元格只剩三十来像素，数量「1」被渲染成「1...」，
       一个数字后面挂省略号（2026-11-19 实拍）。72 够放四位数量加千分位逗号。 */
    { title: '数量', dataIndex: 'quantity', width: 72, render: (v: number) => v.toLocaleString('zh-CN') },
    {
      // 单价口径必须在列头写清"不含运费"：运费分离之后，客户与业务员都容易
      // 按含运费的旧口径理解，列头不写就会各理解一套。
      //
      // ⚠️ 但**只在本版确实是"单价不含运费"口径时才写**（2026-10-09 修）：
      // 从前这里硬编码，历史口径的报价也会显示"（不含运费）"，而那一版的单价
      // 里其实是含运费的 —— 等于在界面上改写已发报价的口径。判据用后端返回的
      // `pricing_basis`（版本上冻结的），不在前端猜。
      title: <span className="quote-document-price-heading">
        单价
        <small>{distribution ? (version.price_includes_tax ? '含税、含基础运费' : version.invoice_type ? '不含税、含基础运费' : '含基础运费') : version.price_includes_tax ? '含税，不含运费' : version.invoice_type ? '不含税及运费' : legacyBasis ? '含运费' : '不含运费'}</small>
      </span>,
      dataIndex: 'quoted_price',
      // 这一列的表头最长（「实际报价（不含运费）」约 154px），但 1024 下七列
      // 只剩 699px 可用。110 宽 + 表头允许折两行：口径不丢，列也不再被裁。
      width: 105,
      onHeaderCell: () => ({ style: { whiteSpace: 'normal', lineHeight: 1.35 } }),
      className: 'cell-money',
      render: (value: number, record: QuoteItemRow) => {
        // 方案 §4.1"显示价格来源"：拟报价的依据（客户专属价/建议零售价/手工）
        const sourceLabel =
          record.price_source === 'customer_specific'
            ? '客户专属价'
            : record.price_source === 'level'
              ? '客户等级价'
              : record.price_source === 'general'
                ? '建议零售价'
                : record.price_source
                  ? '手工价'
                  : ''
        return (
          <div style={{ lineHeight: 1.5 }}>
            {/* 统一两位小数：quoted_price_exact 是 Decimal 序列化出来的（如 150.0000），
                直接渲染会和同表的 ¥100.00 形成两种精度 */}
            <span
              style={{
                fontWeight: 600,
                color: record.approval_required ? 'var(--crm-error)' : 'var(--crm-text)',
              }}
            >
              {/* 单价保真（2026-11-17）：曾经这里用 toFixed(2)，33.3333 会被四舍五入成 33.33，
                  和金额对不上。统一走 formatUnitPrice。 */}
              {formatUnitPrice(record.quoted_price_exact ?? value, 'CNY')}
            </span>
            {record.tax_inclusive_unit_price_exact!=null && <div style={{fontSize:12,color:'var(--crm-text-3)'}}>含税参考 {formatUnitPrice(record.tax_inclusive_unit_price_exact,'CNY')}</div>}
            {/* 价格来源并进这一格：它解释的就是「这个价从哪来」，与金额同一行读最顺 */}
            {sourceLabel && (
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                {sourceLabel}
                {record.customer_level_snapshot ? `（${customerLevelLabel(record.customer_level_snapshot)}）` : ''}
              </div>
            )}
          </div>
        )
      },
    },
    {
      title: (
        <span className="crm-help-label">
          利润率
          <HelpTip forLabel="利润率" text={distribution ? '单件毛利按含运单价计算，公司的预计运费在整单利润中扣除' : '单件毛利 ÷ 单件报价（不含运费）。头部的毛利率是整单合计口径，两者算法相同、取数范围不同'} />
        </span>
      ),
      dataIndex: 'profit_rate_snapshot',
      /* 85 装不下「100.00%」（实测被裁成「100.0...」）——
         明细表七列合计超出内容区时各列一起被压，这一列正好压到小数点后。
         96 才够，产品名称是弹性列，会自然让出这 11px。 */
      width: 96,
      render: (v: number | null, record: QuoteItemRow) =>
        v == null || detail.cost_problems?.some(problem => problem.item_id === record.id) ? '—' : `${(v * 100).toFixed(2)}%`,
    },
    {
      title: '金额',
      dataIndex: 'amount',
      /* 110 装不下「¥105,600.00」——六位数带小数被裁成「¥105,600.…」。
         132 才够（数量/单价两列不动，产品名称弹性列让出 22px）。 */
      width: 132,
      /* 金额右对齐，与列表页、回款中心同一口径（.cell-right 见 index.css）。 */
      className: 'cell-right',
      render: (v: number, record: QuoteItemRow) => formatMoney(record.amount_exact ?? v, 'CNY'),
    },
    {
      title: '单项核价',
      dataIndex: 'approval_required',
      // 80 时「权限内」连状态点一起只剩约 62px，尾字被省略号吃掉；
      // 85 才能在 1024 下完整显示，所以从首列让 5px 过来。
      width: 85,
      render: (v: boolean, record: QuoteItemRow) => {
        const problem = detail.cost_problems?.find(item => item.item_id === record.id)
        if (!problem) {
          const passed = version.approval_status === 'approved'
          const label = !v ? '权限内' : passed ? (approvalSummary?.auto_passed ? '规则免审' : '已获批') : '需审批'
          return <StatusDot label={label} tone={v && !passed ? 'orange' : 'green'} bold={v && !passed} />
        }
        return <span className="quote-line-cost">
          <StatusDot label="缺成本" tone="orange" />
          {problem.sku_id && can('price:manage') && (
            <Link to={`/prices?tab=costs&sku_id=${problem.sku_id}`}>维护成本</Link>
          )}
        </span>
      },
    },
    {
      title: '操作',
      width: costingTrial ? 216 : 130,
      render: (_: unknown, record: QuoteItemRow) => (
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 10, whiteSpace: 'nowrap' }}>
            {canManage && editable && can('price:manage') && (
              <CostingTrialLink version={version.id} item={record.id} />
            )}
            {canManage && editable && (
              <button type="button" className="crm-text-action"
                style={{ color: 'var(--crm-primary)' }}
                onClick={() => {
                  setPriceTarget(record)
                  setNewPrice(record.quoted_price_exact ?? String(record.quoted_price))
                }}
              >
                改价
              </button>
            )}
            <button type="button" className="crm-text-action" aria-haspopup="dialog" onClick={() => setBasisItemId(record.id)}>
              核价依据
            </button>
          </span>
      ),
    },
  ]

  const basisItem = detail.items.find(item => item.id === basisItemId)
  return (
    <div className={`page-container quote-document${emptyDraft && detailView === 'quote' ? ' quote-document--empty' : ''}`}>
      <div className="quote-document-surface">
      <DetailHeader
        title={quote.quote_no}
        extra={(() => {
          const stage = guideTodo?.stage ?? currentStage(quoteTodoList)
          const { primary, secondary } = quoteActions(stage)

          // 每个动作的"能不能露"（判据一个字没动，仍是原来那些）
          const conditions: Record<string, boolean> = {
            '确认报价': Boolean(canManage && editable && !priceBlock),
            '新建版本': Boolean(canManage && !orderLocked && (!rejection || isCurrentVersion)),
            '撤回审批': Boolean(canManage && isCurrentVersion && version.approval_status === 'pending'),
            '确认已发给客户': Boolean(
              distribution && canManage && isCurrentVersion && version.approval_status === 'approved'
              && (quote.status === 'approved' || quote.status === 'sent'),
            ),
            '登记再次发送': Boolean(
              distribution && canManage && isCurrentVersion && version.approval_status === 'approved'
              && (quote.status === 'approved' || quote.status === 'sent'),
            ),
            '记录客户反馈': Boolean(canManage && canRespond),
            // ⚠️ 这里只放**原本就在这一行里**的动作。「批量录入」「添加费用」
            // 分别在「报价明细」「附加费用」两个区块内（我第一版把它们搬上来，
            // 等于同一个入口出现两次），所以**不列在这里**。
            // 没检测到价差就**不给入口**（菜单里直接不出现）；
            // 有价差但这一版已锁定（已发送/已审批/历史版本）也不能按 —— 那是另一种说法，
            // 见下面 moreNotes 里那句具体原因，不再用笼统的"当前版本/状态不可用"。
            '一键刷新到最新适用价': Boolean(
              canManage && editable && driftQuery.data?.items?.some((it) => it.drift),
            ),
          }

          // 页面上的动作（顺序即渲染顺序）。不在表里的（例如弹窗内部按钮）不参与分层。
          const actions: { label: string; element: ReactElement }[] = [
            {
              label: '新建版本',
              element: <Button loading={versionMutation.isPending} onClick={() => submitVersion()}>新建版本</Button>,
            },
            {
              label: '确认报价',
              element: (
                <Button type="primary" theme="outline" disabled={submitMutation.isPending} onClick={async () => {
                  if (!await submitFreight()) return
                  submitMutation.reset()
                  setSubmitVisible(true)
                }}>
                  {needsApproval ? '提交审批' : showOrder ? '仅确认报价' : '确认报价'}
                </Button>
              ),
            },
            {
              label: '撤回审批',
              element: (
                <Popconfirm
                  title="确认撤回当前版本的报价审批？"
                  content="撤回后本次审批结束，报价回到草稿；需要审批时须重新提交"
                  onConfirm={() => withdrawMutation.mutate()}
                  disabled={withdrawMutation.isPending}
                >
                  <Button loading={withdrawMutation.isPending}>撤回审批</Button>
                </Popconfirm>
              ),
            },
            {
              label: '确认已发给客户',
              element: (
                <Button
                  theme="outline"
                  type="primary"
                  onClick={() => {
                    setSendForm({
                      ...sendForm,
                      request_key: Array.from(
                        crypto.getRandomValues(new Uint8Array(16)),
                        (v) => v.toString(16).padStart(2, '0'),
                      ).join(''),
                    })
                    setSendVisible(true)
                  }}
                >
                  确认已发给客户
                </Button>
              ),
            },
            {
              // 同阶段里的第二次发送（补发/重发）
              label: '登记再次发送',
              element: (
                <Button
                  theme="outline"
                  type="primary"
                  onClick={() => {
                    setSendForm({
                      ...sendForm,
                      request_key: Array.from(
                        crypto.getRandomValues(new Uint8Array(16)),
                        (v) => v.toString(16).padStart(2, '0'),
                      ).join(''),
                    })
                    setSendVisible(true)
                  }}
                >
                  登记再次发送
                </Button>
              ),
            },
            {
              label: '记录客户反馈',
              element: <Button onClick={() => setFeedbackVisible(true)}>记录客户反馈</Button>,
            },
            {
              // 原文案与判据照抄（它在"价格有漂移"那条提示里，动作是直接刷新）
              label: '一键刷新到最新适用价',
              element: (
                <Button loading={refreshMutation.isPending} onClick={() => refreshMutation.mutate()}>
                  一键刷新到最新适用价
                </Button>
              ),
            },
          ]

          const visible = actions.filter((action) => conditions[action.label] !== false)
          const byLabel = new Map(visible.map((action) => [action.label, action]))

          const rendered: ReactElement[] = []
          const used = new Set<string>()
          // solid=true 才给实心：这一阶段**唯一**的主推动作。其余一律无底文字按钮，
          // 否则一排按钮全是实心块，等于没有主操作（新建版本/下载报价 PDF 就是踩过的坑）。
          const take = (label: string, solid = false): ReactElement | null => {
            // `确认已发给客户` / `登记再次发送` 是同一个位置的两副文案：
            // 发送过就显示"登记再次发送"，否则"确认已发给客户"
            if (label === '登记再次发送' && !byLabel.has('登记再次发送')) return null
            const item = byLabel.get(label)
            if (!item || used.has(label)) return null
            used.add(label)
            // ⚠️ 这些元素是**放进数组**渲染的，必须有 key ——
            // 少了它会报 "Each child in a list should have a unique key prop"，
            // CI 的 UI 冒烟把控制台报错当失败（我第一版就漏了）。
            // 主操作实心；危险动作保留红色、只去掉描边；其余统一成 type=tertiary
            // （Semi 里 theme="borderless" 对 primary 型按钮仍带一层浅底，tertiary 才是纯文字）。
            const isDanger = (item.element.props as { type?: string }).type === 'danger'
            return cloneElement(
              item.element as ReactElement<{ theme?: 'solid' | 'borderless'; type?: string }>,
              solid
                ? { key: label, theme: 'solid' }
                : isDanger
                  ? { key: label, theme: 'borderless' }
                  : { key: label, type: 'tertiary' },
            )
          }

          const primaryLabel = conditions['记录客户反馈'] ? '记录客户反馈' : primary?.label
          if (detailView === 'quote' && !emptyDraft && needsQuoteItems && canManage && editable) {
            rendered.push(<Button key="add-items" type="primary" theme="solid" onClick={openItemsEditor}>添加明细</Button>)
          } else if (primaryLabel && !(detailView === 'quote' && emptyDraft)) {
            const element = take(primaryLabel, !showOrder)
            if (element) rendered.push(element)
          }
          for (const item of secondary) {
            const element = take(item.label)
            if (element) rendered.push(element)
          }
          if (conditions['记录客户反馈'] && stage !== 'sent') {
            const resend = take('登记再次发送')
            if (resend) rendered.push(resend)
          }


          const more = SECONDARY_ACTIONS
            .filter(label => label !== '新建版本' && byLabel.has(label) && !used.has(label))
            .map(label => byLabel.get(label)!)
          if (canManage && !hasOrderHistory && quote.status === 'draft' && (currentUser?.roles.includes('admin') || currentUser?.id === quote.owner_id)) {
            more.push({
              label: '删除报价',
              element: <Button type="danger" theme="borderless" onClick={() => setDeleteVisible(true)}>删除报价</Button>,
            })
          }
          if (canManage && !hasOrderHistory && (quote.status === 'sent' || quote.status === 'accepted')) {
            more.push({
              label: '作废报价',
              element: <Button type="danger" theme="borderless" onClick={() => {
                setVoidReason('')
                setVoidVisible(true)
              }}>作废报价</Button>,
            })
          }
          const hasDrift = Boolean(driftQuery.data?.items?.some(item => item.drift))
          const lockedPriceHint = hasDrift && !editable && !orderLocked
            ? '当前报价版本已锁定，如需改价，请新建版本'
            : null

          return (
            <div className="quote-actions" style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              {rendered}
              {detailView === 'quote' && !detail.submitted_jst_order_id && detail.order_progress && detail.order_progress !== '已关联订单' && (
                <span role="status">{detail.order_progress}</span>
              )}
              {detailView === 'quote' && detail.submitted_jst_order_id && (
                <>
                  <span className="quote-order-state quote-order-state--submitted">
                    <span>{detail.order_progress ?? '已下单'}</span>
                    <OrderNumber id={detail.submitted_jst_order_id} linked={can('order:view')} />
                  </span>
                  {submittedOrder.data?.can_cancel && <JstCancelOrderButton orderId={detail.submitted_jst_order_id} />}
                </>
              )}
              {detailView === 'quote' && !emptyDraft && showOrder && (
                  needsFreight ? (
                    canFillFreight
                      ? <Button theme="solid" onClick={() => locateFreight(freightRow.current)}>填写运费</Button>
                      : <Button loading={versionMutation.isPending} onClick={() => submitVersion()}>新建版本</Button>
                  ) : orderMode === 'ready' && missingCodes > 0 && (!detail.order_progress || detail.order_progress === '订单已取消') ?
                  <Button onClick={()=>document.getElementById('quote-items')?.scrollIntoView({block:'center'})}>
                    请先关联商品（{missingCodes}）
                  </Button> :
                  <QuoteOrderButton key={version.id} prominent beforeOpen={prepareOrder} label={detail.order_progress && detail.order_progress !== '订单已取消' ? '回查原单' : detail.cancelled_jst_order_id ? "重新下单" : "下单"} quoteNo={quote.quote_no} customerName={quote.customer_name}
                    customerId={quote.customer_id} customerAddress={customerTermsQuery.data?.address}
                    quoteId={quote.id} versionId={version.id} />
                )}
              {more.length === 1 && more[0].element}
              {more.length > 1 && (
                <Dropdown trigger="click" position="bottomRight" render={
                  <Dropdown.Menu>
                    {more.map(action => <Dropdown.Item key={action.label}>{action.element}</Dropdown.Item>)}
                  </Dropdown.Menu>
                }>
                  <Button>更多操作</Button>
                </Dropdown>
              )}
              {lockedPriceHint && <span className="workflow-guide">{lockedPriceHint}</span>}
            </div>
          )
        })()}
        tags={
          <>
            <Tag color={STATUS_TONE[hasActiveOrder ? 'converted' : quote.status] ?? 'grey'}>
              {hasActiveOrder ? '已关联订单' : quote.status_label}
            </Tag>
            {/* 版本号原来是个实心蓝标签，跟主按钮抢眼、也把页头压得很重。
                版本号是次要信息，用描边款就够了（2026-11-16）。 */}
            {allVersionIds.length > 1 && <Tag className="tag-plain">V{version.version_no}</Tag>}
            {!detail.submitted_jst_order_id && !hasActiveOrder && detail.order_progress === '已关联订单' &&
              <Tag color="grey">{detail.order_progress}</Tag>}
            {version.approval_required && version.approval_status === 'pending' && <Tag color="orange">超出价格权限</Tag>}
          </>
        }
        metaFull
        meta={
          <div className="quote-document-meta">
            <div className="quote-meta-row">
              <span className="quote-meta-field">
                <span className="quote-meta-label">客户</span>
                <Link to={`/customers/${quote.customer_id}`}>{quote.customer_name}</Link>
              </span>
              <span className="quote-meta-field">
                <span className="quote-meta-label">负责人</span>
                <span>{quote.owner_name ?? '—'}</span>
              </span>
              <span className="quote-meta-field">
                <span className="quote-meta-label">有效期至</span>
                {canManage && editable && expiry?.id === version.id ? <>
                  <input type="date" aria-label="报价有效期至" value={expiry.date}
                    onChange={e => setExpiry({id:version.id, date:e.target.value})} />
                  <Button size="small" loading={saveExpiry.isPending} disabled={!expiry.date}
                    onClick={() => saveExpiry.mutate(expiry)}>保存</Button>
                  <Button type="tertiary" size="small" disabled={saveExpiry.isPending} onClick={() => setExpiry(null)}>取消</Button>
                </> : <>
                  <span>{quote.valid_until ?? '—'}</span>
                  {canManage && editable && <button type="button" className="quote-payment-terms-edit" aria-label="修改有效期"
                    onClick={() => setExpiry({id:version.id, date:quote.valid_until ?? ''})}>
                    <IconEditStroked size="small" aria-hidden="true" />修改
                  </button>}
                </>}
              </span>
              {can('order:view') && linkedOrders.data?.map(root => (
                <OrderNumber key={root} id={root} linked prefix="聚水潭订单 " />
              ))}
            </div>
            <div className="quote-meta-row quote-meta-terms">
              <span className={`quote-meta-field quote-payment-terms${flashPaymentTerms ? ' flash-updated' : ''}`}>
                <span className="quote-meta-label">付款条件</span>
                <span>{version.payment_terms || '未填写'}</span>
                {canManage && editable && (
                  <button type="button" className="quote-payment-terms-edit" aria-label="修改付款条件"
                    onClick={() => setPaymentTermsDraft({ versionId: version.id, text: version.payment_terms ?? '' })}>
                    <IconEditStroked size="small" aria-hidden="true" />
                    修改
                  </button>
                )}
              </span>
              <span className="quote-meta-field">
                <span className="quote-meta-label">报价类型</span>
                <Tag size="small" color={distribution ? 'blue' : 'grey'}>{distribution ? '分销报价' : '线下报价'}</Tag>
              </span>
              {version.delivery_terms && <span className="quote-meta-field quote-meta-delivery">
                <span className="quote-meta-label">交付条款</span>
                <span>{version.delivery_terms}</span>
              </span>}
            </div>
            {distribution && detailView === 'quote' && <div className="workflow-guide" role="status">
              <strong>分销核价 · {quote.status === 'accepted' ? '客户已接受' : '客户接受后生效'}</strong>
              <span>　仅用于核价，不能从 CRM 下单。单价包含基础运费，偏远地区加收的运费另列。每天按商品核价，低于报价时发送站内提醒</span>
            </div>}
            {detailView === 'quote' && !!detail.cancelled_jst_orders?.length && (
              <div className="quote-meta-row quote-cancel-history">
                <span className="quote-meta-label">已取消订单</span>
                {detail.cancelled_jst_orders.map(({ order_id }) =>
                  <OrderNumber key={order_id} id={order_id} linked={can('order:view')} cancelled />)}
              </div>
            )}
          </div>
        }
      >
        {(approvalReason || approvalTriggers.length > 0 || missingApprovalReason) && (
          <section className="quote-approval-trigger" aria-label="审批原因">
            <strong>{approvalSummary?.auto_passed ? '已按规则自动通过' : '审批原因'}</strong>
            {approvalReason && <p>{approvalReason}</p>}
            {missingApprovalReason && <p>未记录审批原因</p>}
            {approvalTriggers.length > 0 && (
              <ul>
                {approvalTriggers.map((item, index) => {
                  const facts = [
                    item.quoted_price != null && `报价 ${formatUnitPrice(item.quoted_price, 'CNY')}`,
                    item.minimum_price != null && `最低允许价 ${formatUnitPrice(item.minimum_price, 'CNY')}`,
                    item.profit_rate != null && `利润率 ${(item.profit_rate * 100).toFixed(2)}%`,
                  ].filter(Boolean)
                  return (
                    <li key={`${item.sku_code}-${index}`}>
                      <strong>{item.sku_code || '商品明细'}</strong>
                      <span>{item.reason || facts.join(' · ') || '触发人工审批'}</span>
                    </li>
                  )
                })}
              </ul>
            )}
          </section>
        )}

        {isCurrentVersion && detail.version_order_cancelled && (
          <p className="workflow-guide">此版原关联的订单已取消。需要重新报价时，请新建报价版本</p>
        )}
        {rejection && (
          <div className="workflow-next quote-approval-rejection">
            <div>
              <strong>报价审批已拒绝</strong>
              <p className="quote-approval-opinion">{rejectionRecord?.comment?.trim() || '审批人未填写意见'}</p>
              {rejectionRecord && (
                <p className="workflow-guide">
                  {[rejectionRecord.approver_name, formatBeijingTime(rejectionRecord.created_at)].filter(Boolean).join(' · ')}
                </p>
              )}
              {isCurrentVersion && canManage && !hasActiveOrder && <p className="workflow-guide">新建版本后，在新版修改并重新提交审批</p>}
            </div>
            {!isCurrentVersion && quote.current_version_id && allVersionIds.includes(quote.current_version_id) && (
              <Button theme="outline"
                onClick={() => setSearchParams({ version: String(quote.current_version_id) })}>打开当前版本</Button>
            )}
          </div>
        )}

        {/* 版本页签下面正是「按钮突然全没了」发生的地方：切到历史版本、或这一版已经发送/审批通过时，
            提交审批、批量录入、添加费用都会整块消失（判据 `canManage && editable`）。
            常驻一行说明它们为什么不在这儿、下一步该怎么做（规矩见 shared/components/BlockedHint.tsx）。 */}
        {versionEditBlockedReason && (
          /* 这块原来是橙底 + 项目符号 + 内边距的整块警示，在页头占掉整整一行高。
             它本质是一句「为什么改不了」，压成一行灰字就够了 —— 放在工具栏下面，
             不抢「现在这一步」的注意力。 */
          <BlockedHint
            compact
            reasons={[versionEditBlockedReason]}
            action="改这一版报价"
            // 紧凑模式默认封顶 260px（那是给表单行、弹窗底部这种窄地方定的），
            // 放在页头这条整宽的分隔线上就把一句话压成两行、右边空一大片。
            // 这里不封顶：整宽一行说完。
            style={{ maxWidth: 'none' }}
          />
        )}

      {/*
        「这一步还差什么」（2026-10-13 主人：把阻塞原因收成一个待办区）。
        ⚠️ 2026-11-16：原来它是页头下面**单独一张白卡**，页头一张、它一张，
        两张白卡贴着，中间还夹着锁版说明，读起来像页头被切成两半。
        现在收进页头卡内部，用一条分隔线接在动作行下面 ——
        "单号 + 状态 + 元信息 + 动作 + 差什么" 全在一步之内看全。
        判据全部来自 `shared/quote-todo.ts`（单一真源），页面只负责渲染与跳转 ——
        别在这里自己判一遍，否则两处会说法不一。
      */}
      {detailView === 'quote' && !emptyDraft && !detail.version_order_cancelled && !orderLocked && guideTodo && guideTodo.key !== 'approval_rejected' && (
        <div className="quote-document-guide">
          <Tag color={guideTodo.stage === 'master' || guideTodo.stage === 'cost' || needsApproval ? 'orange' : 'blue'} size="small">
            {awaitingFinance && guideTodo.key === 'approval_pending' ? '待财务会签' : !canManage && orderMode ? quote.status_label : guideTodo.label}
          </Tag>
          <div className={guideTodo.key === 'approval_pending' ? 'quote-todo-row quote-approval-stage' : 'quote-todo-row'}>
            <span className="quote-todo-reason">
              {!canManage && orderMode === 'ready'
                ? '请由报价负责人办理下单'
                : guideTodo.key === 'submit_approval' && (!canManage || !editable)
                ? '这一版报价尚未确认'
                : guideTodo.key === 'approval_pending' && assignedApprover
                  ? `当前由「${assignedApprover}」处理`
                  : guideTodo.reasons.map(reason => <span key={reason} style={{ display: 'block' }}>{reason}</span>)}
            </span>
            {guideTodo.key === 'sandbox_order' && <SandboxOrderButton rows={[quote]} />}
            {guideTodo.key !== 'freight_unconfirmed' && guideTodo.anchor && guideTodo.anchor !== 'quote-items' && (
              <span className="quote-todo-side">
                <button type="button" className="crm-text-action qt-link" onClick={() => {
                  const section = document.getElementById(guideTodo.anchor!)
                  section?.scrollIntoView({ behavior: 'smooth', block: 'center' })
                }}>
                  {guideTodo.action}
                </button>
              </span>
            )}
          </div>
        </div>
      )}
      </DetailHeader>

      <Tabs type="line" className="quote-document-tabs" activeKey={detailView} onChange={changeView}
        tabList={[
          { itemKey: 'quote', tab: '报价单' },
          { itemKey: 'versions', tab: '历史版本' },
          { itemKey: 'archive', tab: '发送与归档' },
        ]}
      />

      <div hidden={detailView !== 'quote'} className="quote-document-content" role="tabpanel" aria-label="报价单">

      {canManage && editable && !distribution && customerFreightTerms && (
        <div className="workflow-next" style={{ marginBottom: 12 }}>
          <div>
            <strong>客户运费约定</strong>
            <p style={{ whiteSpace: 'pre-line' }}>{customerFreightTerms}</p>
            {version.delivery_terms?.includes(customerFreightTerms) && <span>已写入本版交付条款</span>}
          </div>
          {!version.delivery_terms?.includes(customerFreightTerms) && (
            <Button theme="outline" onClick={() => setDeliveryTermsDraft({
              versionId: version.id,
              text: [version.delivery_terms?.trim(), `运费约定：${customerFreightTerms}`].filter(Boolean).join('\n'),
            })}>核对并写入交付条款</Button>
          )}
        </div>
      )}
      <Modal title="确认本版交付条款"
        visible={Boolean(canManage && editable && deliveryTermsDraft?.versionId === version.id)}
        onCancel={() => { if (!saveDeliveryTerms.isPending) setDeliveryTermsDraft(null) }}
        onOk={() => {
          const text = deliveryTermsDraft?.text.trim()
          if (deliveryTermsDraft && text && [...text].length <= 128) {
            saveDeliveryTerms.mutate({ versionId: deliveryTermsDraft.versionId, text })
          }
        }}
        confirmLoading={saveDeliveryTerms.isPending}
        okButtonProps={{ disabled: !deliveryTermsDraft?.text.trim() || [...deliveryTermsDraft.text.trim()].length > 128 }}
        okText="确认交付条款">
        <TextArea aria-label="本版交付条款" rows={4} value={deliveryTermsDraft?.text ?? ''}
          onChange={(text) => setDeliveryTermsDraft((draft) => draft ? { ...draft, text } : null)}
          disabled={saveDeliveryTerms.isPending} />
        <p className="settings-help">最多 128 个字。交付条款会显示在对客报价单，运费金额在费用项中填写</p>
      </Modal>

      <Modal
        title="修改付款条件"
        visible={Boolean(canManage && editable && paymentTermsDraft?.versionId === version.id)}
        onCancel={() => {
          if (!savePaymentTerms.isPending) setPaymentTermsDraft(null)
        }}
        onOk={() => {
          const text = paymentTermsDraft?.text.trim()
          if (!paymentTermsDraft || !text || [...text].length > PAYMENT_TERMS_MAX_LENGTH) return
          savePaymentTerms.mutate({ versionId: paymentTermsDraft.versionId, text })
        }}
        okText="保存"
        confirmLoading={savePaymentTerms.isPending}
        okButtonProps={{
          disabled: !paymentTermsDraft?.text.trim()
            || [...paymentTermsDraft.text.trim()].length > PAYMENT_TERMS_MAX_LENGTH,
        }}
      >
        <FormLabel required><label htmlFor="quote-payment-terms">付款条件</label></FormLabel>
        <TextArea
          id="quote-payment-terms"
          aria-required
          aria-describedby="quote-payment-terms-help"
          rows={2}
          value={paymentTermsDraft?.text ?? ''}
          disabled={savePaymentTerms.isPending}
          placeholder="例如：先付 30% 定金，发货前付清尾款"
          onChange={(text) => setPaymentTermsDraft((draft) => draft ? { ...draft, text } : null)}
        />
        <p className="settings-help" id="quote-payment-terms-help">
          仅修改这版报价，所填内容会出现在对客报价单上。最多 {PAYMENT_TERMS_MAX_LENGTH} 个字
        </p>
      </Modal>
      <Modal
        title={`确认删除报价「${quote.quote_no}」？`}
        visible={deleteVisible}
        okText="确认删除"
        cancelText="取消"
        okType="danger"
        confirmLoading={deleteMutation.isPending}
        cancelButtonProps={{ disabled: deleteMutation.isPending }}
        closable={!deleteMutation.isPending}
        maskClosable={false}
        onCancel={() => { if (!deleteMutation.isPending) setDeleteVisible(false) }}
        onOk={() => { if (!deleteMutation.isPending) deleteMutation.mutate() }}
      >
        删除的是整张报价单，包含所有版本，不是仅删除当前查看的版本。
        删除后将从报价列表移除，历史版本和审计记录仍保留。已关联订单，或已有版本发送、被客户接受/拒绝的报价不能删除
      </Modal>

      {(detail.master_warnings ?? []).length > 0 && (
        <div className="quote-master-warning">
          <div className="qmw-main">
            <div className="qmw-title">以下明细缺少商品资料</div>
            {detail.master_warnings!.map((warning, index) => {
              // 编码正好能直接喂给产品中心的关键字搜索（产品列表支持按 SKU 编码搜）。
              const skuCode = warning.split('：')[0]?.trim() ?? ''
              const canSearchProduct = skuCode.length > 0 && !skuCode.startsWith('SKU编号')
              const fillLabel = '去产品中心补资料'
              return (
                <div className="qmw-item" key={index}>
                  {warning}
                  {can('product:manage') ? (
                    <Link
                      className="qmw-fill-link"
                      to={canSearchProduct ? `/products?keyword=${encodeURIComponent(skuCode)}` : '/products'}
                      title="在产品中心补齐并保存后，回到本页点「刷新商品资料」"
                    >
                      {fillLabel}
                    </Link>
                  ) : (
                    <span className="qmw-fill-hint">请联系产品管理员补齐</span>
                  )}
                </div>
              )
            })}
          </div>
          {/* 入口放到右侧垂直居中：原来按钮压在文案最后一行下面，整条看着又长又挤。
              现在"说明在左、动作在右"，一眼知道下一步点哪儿。 */}
          <div className="qmw-side">
            {canManage && editable && (
              <Button type="primary" size="small" theme="outline" onClick={() => setMasterPreviewOpen(true)}>
                刷新商品资料
              </Button>
            )}
          </div>
        </div>
      )}


      {/*
        主数据刷新预览（issue 建议第 5 条）：**先看再刷**。
        名称/规格/单位是印给客户的，刷新会改掉它们 —— 直接刷完再发现问题
        比先看一眼贵得多。已发送/已审批的版本不给刷（内容是对客承诺），
        这里如实说明并引导新建版本。
      */}
      {/*
        新建版本确认
        `gateMessage` 那条路保留：后端返回 42206 时（例如别的入口触发）仍会弹它。
      */}
      <ConfirmRequiredModal
        visible={Boolean(gateMessage)}
        message={gateMessage}
        onCancel={() => {
          setGateMessage('')
          setGateRetry(null)
        }}
        onConfirm={() => {
          const retry = gateRetry
          setGateMessage('')
          setGateRetry(null)
          retry?.()
        }}
      />

      <Modal
        visible={masterPreviewOpen}
        footer={null}
        onCancel={() => setMasterPreviewOpen(false)}
        width={680}
        style={{ maxWidth: 'calc(100vw - 48px)' }}
        header={
          <div className="crm-mp-header">
            <span className="crm-mp-icon" aria-hidden="true">⟳</span>
            <div>
              <div className="crm-mp-title">刷新商品资料</div>
              <div className="crm-mp-sub">将产品中心已保存的名称、规格和单位同步到这版报价</div>
            </div>
          </div>
        }
      >
        {masterPreviewQuery.isLoading && <div className="crm-mp-loading">正在比对…</div>}
        {masterPreviewQuery.isError && (
          <div role="alert">
            商品资料预览加载失败
            <Button size="small" theme="borderless" onClick={() => void masterPreviewQuery.refetch()}>重试</Button>
          </div>
        )}
        {masterPreviewQuery.data && (
          <div className="crm-mp-body">
            {/* 有变化才显示条数胶囊；没有变化时下面单独给一个完整的空状态，
                不再让"没有需要变化的明细"出现两遍。 */}
            {masterPreviewQuery.data.changed_count > 0 && (
              <div className="crm-mp-summary">
                <span className="crm-mp-count">{masterPreviewQuery.data.changed_count} 条明细会因刷新而改变</span>
                {/* 后端 message 和上面这条胶囊是同一句话（"1 条明细会因刷新而改变"），
                    两遍并排出现，看起来像重复渲染。只有 message 说了别的事才显示，
                    口径不变、只是不重复。 */}
                {masterPreviewQuery.data.message
                  && !masterPreviewQuery.data.message.includes('会因刷新而改变')
                  && (
                    <span className="crm-mp-summary-hint">{masterPreviewQuery.data.message}</span>
                  )}
              </div>
            )}
            {!masterPreviewQuery.data.refreshable && (
              <div className="crm-mp-blocked">
                <span className="crm-mp-blocked-icon" aria-hidden="true">!</span>
                <span>{masterPreviewQuery.data.blocked_reason}</span>
              </div>
            )}
            {masterPreviewQuery.data.items
              .filter((it) => it.changes.length > 0 || it.unconfirmed_labels.length > 0)
              .map((it, index) => (
                <div
                  key={it.item_id}
                  className="crm-mp-item"
                  style={{ animationDelay: `${index * 60}ms` }}
                >
                  <div className="crm-mp-item-head">
                    <span className="crm-mp-sku">{it.sku_code}</span>
                    <span className="crm-mp-item-tag">明细</span>
                  </div>
                  {it.unconfirmed_labels.length > 0 && (
                    <div className="crm-mp-note">请到产品中心核对：{it.unconfirmed_labels.join('、')}。这条明细暂不更新</div>
                  )}
                  {it.changes.length > 0 && (
                    <div className="crm-mp-rows">
                      {it.changes.map((c) => (
                        <div key={c.field} className="crm-mp-row">
                          <span className="crm-mp-label">{c.label}</span>
                          {/* 旧值划一道线，新值用主色 + 一次高亮扫过：一眼看出"换成什么" */}
                          <span className={c.before ? 'crm-mp-before crm-mp-strike' : 'crm-mp-before'}>
                            {c.before ?? '（空）'}
                          </span>
                          <span className="crm-mp-arrow" aria-hidden="true">→</span>
                          <span className="crm-mp-after">{c.after ?? '（空）'}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            {masterPreviewQuery.data.changed_count === 0 && (
              <div className="crm-mp-empty">
                <span className="crm-mp-empty-icon" aria-hidden="true">✓</span>
                <div>
                  <div className="crm-mp-empty-title">商品资料已是最新</div>
                  <div className="crm-mp-empty-hint">产品中心保存的名称、规格和单位与这版报价一致，无需刷新</div>
                </div>
              </div>
            )}
            <div className="crm-mp-footer">
              <Button onClick={() => setMasterPreviewOpen(false)}>
                {masterPreviewQuery.data.changed_count === 0 ? '关闭' : '取消'}
              </Button>
              {masterPreviewQuery.data.changed_count > 0 && (
                <Popconfirm
                  title="更新这版报价的商品资料？"
                  content="按预览更新名称、规格和单位，报价单价保持原值"
                  onConfirm={() => refreshProductInfo.mutate()}
                >
                  <Button
                    type="primary"
                    disabled={!masterPreviewQuery.data.refreshable}
                    loading={refreshProductInfo.isPending}
                  >
                    确认刷新
                  </Button>
                </Popconfirm>
              )}
            </div>
          </div>
        )}
      </Modal>

      {editable && driftQuery.data?.any_drift && (
        <div
          style={{
            marginBottom: 16,
            background: 'var(--crm-warning-soft)',
            border: '1px solid var(--crm-warning, #fa8c16)',
            borderRadius: 6,
            padding: '10px 14px',
            display: 'flex',
            alignItems: 'center',
            gap: 12,
          }}
        >
          <span style={{ flex: 1 }}>
            价格已有更新：{driftQuery.data.items.filter((it) => it.drift).length} 条明细的适用价与当前拟报价不一致
            （手工改价的明细不会被自动覆盖）
          </span>
          <Button
            size="small"
            theme="outline"
            type="primary"
            loading={refreshMutation.isPending}
            onClick={() => refreshMutation.mutate()}
          >
            一键刷新到最新适用价
          </Button>
        </div>
      )}
      {emptyDraft ? (
        <section id="quote-items" className="quote-empty-draft" aria-labelledby="quote-empty-draft-title">
          <h2 id="quote-empty-draft-title">当前报价暂无商品</h2>
          {canManage && <>
            <p>{distribution ? '每款填一件代发的含运单价。客户接受报价后，系统每天自动核价。' : '添加商品和数量后，即可核对单价、运费和税费'}</p>
            <Button type="primary" theme="solid" onClick={openItemsEditor}>添加明细</Button>
          </>}
        </section>
      ) : <SectionCard
        id="quote-items"
        title={<span className="ds-head"><span className="ds-icon tone-orange"><IconList size="small" /></span><span className="ds-head-title">报价明细</span></span>}
        className="quote-document-section"
        extra={
          <div className="quote-actions" style={{ display: 'flex', gap: 8 }}>
          {!needsQuoteItems && canManage && editable && (
            <Button size="small" theme="borderless" type="tertiary" onClick={openItemsEditor}>
              编辑明细
            </Button>
          )}
          {(canRequestSample || canRefreshItemDetails) && (
            <Dropdown
              trigger="click"
              position="bottomRight"
              render={
                <Dropdown.Menu>
                  {canRequestSample && (
                    <Dropdown.Item onClick={() => setSampleVisible(true)}>
                      按此版本申请打样
                    </Dropdown.Item>
                  )}
                  {canRefreshItemDetails && (
                    <Dropdown.Item onClick={() => setMasterPreviewOpen(true)}>
                      刷新商品资料
                    </Dropdown.Item>
                  )}
                </Dropdown.Menu>
              }
            >
              <Button size="small" theme="borderless" aria-label="报价明细更多操作">更多</Button>
            </Dropdown>
          )}
          </div>
        }
      >
        {/* 窄屏（681px）下让滚动发生在表格自己身上，而不是把列压扁到只剩省略号 */}
        <div className="table-x-scroll">
        <Table<QuoteItemRow>
          columns={itemColumns}
          dataSource={detail.items}
          rowKey="id"
          pagination={false}
          className="quote-items-table"
          empty="没有明细"
        />
        </div>
        {Boolean(detail.cost_problems?.length) && <div id="quote-cost-status" className="quote-cost-strip">
          <span>共 {detail.cost_problems!.length} 条商品缺少成本</span>
          {canManage && editable ? (
            <Popconfirm title="用当前成本更新草稿？报价单价、数量保持不变"
              onConfirm={() => costRefreshMutation.mutate()}>
              <Button size="small" theme="borderless" loading={costRefreshMutation.isPending}>更新草稿成本</Button>
            </Popconfirm>
          ) : <span>如需更新成本，请新建版本</span>}
        </div>}
      </SectionCard>}

      {sampleVisible && <SampleFromSourceModal source={{ quote_version_id: version.id }} onClose={() => setSampleVisible(false)} />}

      {(!emptyDraft || detail.charges.length > 0 || version.invoice_type) && <div className="quote-document-money" id="quote-charges">
        <SectionCard title={<span className="ds-head"><span className="ds-icon tone-green"><IconHistogram size="small" /></span><span className="ds-head-title">金额汇总</span></span>} className="quote-document-section quote-document-summary" extra={
          canManage && editable && <Button size="small" theme="borderless" onClick={() => {
            setChargeForm({ charge_type: 'packaging', amount: '', description: '', payer: '' })
            setChargeVisible(true)
          }}>添加费用</Button>
        }>
          <div className="quote-summary-lines">
            <div className="quote-summary-line">
              <span className="quote-summary-label">产品货款</span>
              <span className="quote-summary-amount">{cny(detail.summary?.goods_amount_exact ?? summary.goods_amount)}</span>
            </div>
            <div className="quote-summary-line" id="quote-freight-row" ref={freightRow}
              onBlur={event => {
                if (event.currentTarget.contains(event.relatedTarget)) return
                if (event.target instanceof HTMLInputElement && draft) void submitFreight()
              }}>
              <span className="crm-help-label quote-summary-label">
                {distribution ? '公司预计运费' : '运费'}
                <HelpTip forLabel="运费" text={distribution ? '选填，仅用于估算利润，不向客户重复收费' : '可先提交价格审批。下单前须选承担方并填写金额，无运费时选公司承担，填 0。'} />
              </span>
              <div className="quote-summary-actions">
                {!distribution && (!canFillFreight || freights.length > 1) &&
                  <strong>{detail.freight_info?.payer ?? singleFreight?.freight_payer ?? '未填写'}</strong>}
                {canFillFreight && freights.length <= 1 && <>
                  {!distribution && <div className="quote-payer" role="group" aria-label="运费承担方">
                    {QUOTE_FREIGHT_PAYERS.map(option => (
                      <button key={option.value} type="button" aria-pressed={payer === option.value}
                        disabled={saveFreight.isPending}
                        onMouseDown={event => event.preventDefault()}
                        onClick={() => choosePayer(option.value as QuoteFreightPayer)}>
                        {option.label}
                      </button>
                    ))}
                  </div>}
                  {!distribution && payer === 'company' && <span>公司承担运费</span>}
                  {payer && <Input aria-label={distribution ? '公司预计运费（元）' : payer === 'company' ? '公司承担运费（元）' : '客户承担运费（元）'} prefix="¥" style={{ width: 128 }}
                    inputMode="decimal" autoComplete="off" value={freightAmount} placeholder={distribution ? '预计运费' : payer === 'company' ? '无运费填 0' : '代收运费'} disabled={saveFreight.isPending}
                    onKeyDown={onFreightKeyDown} enterKeyHint="done"
                    onChange={amount => { saveFreight.reset(); setFreightDraft({ ...freightValues, amount }) }} />}
                </>}
                {canEstimateFreight && <button type="button" className="crm-text-action" disabled={saveFreight.isPending}
                  onClick={() => setFreightPanelVisible(true)}>运费试算</button>}
                {canFillFreight && draft && <>
                  {saveFreight.isPending ? <small role="status">保存中…</small> : <>
                    {(draft.source || saveFreight.isError) && <button type="button" className="crm-text-action" onClick={() => void submitFreight()}>
                      {saveFreight.isError ? '重试' : '使用此运费'}
                    </button>}
                    <button type="button" className="crm-text-action" onMouseDown={event => event.preventDefault()} onClick={cancelFreight}>取消</button>
                  </>}
                </>}
                {canFillFreight && singleFreight && !draft && <Popconfirm title="删除这条费用？" onConfirm={() => removeCharge(singleFreight)}>
                  <button type="button" className="crm-text-action quote-remove-freight">删除运费</button>
                </Popconfirm>}
                {(!canFillFreight || freights.length > 1) && detail.freight_info?.has_company &&
                  <span className="quote-company-estimate">
                    {!distribution && '公司承担运费 '}{detail.freight_info.company_estimate == null ? '未填写' : cny(detail.freight_info.company_estimate)}
                    <small>仅用于估算利润</small>
                  </span>}
                {distribution && <small className="quote-freight-note-inline">预计运费仅用于计算利润，不增加客户应付金额{!draft && singleFreight?.company_freight == null ? '。未填写时，利润暂未扣除运费' : ''}</small>}
                {!distribution && canFillFreight && payer === 'company' && !draft && singleFreight?.company_freight == null &&
                  <small className="quote-freight-note-inline">请填写公司承担的金额，无运费填 0</small>}
                {draft && <div className="quote-freight-note-inline">
                  <Input aria-label="运费说明" placeholder="运费说明（选填）" value={draft.description} disabled={saveFreight.isPending}
                    onKeyDown={onFreightKeyDown} enterKeyHint="done"
                    onChange={description => setFreightDraft({ ...freightValues, description })} />
                  {draft.source && <span>{draft.source}，请核对金额和承担方</span>}
                  {saveFreight.error && <span role="alert" style={{ color: 'var(--crm-error)' }}>{saveFreight.error.message}</span>}
                  {version.sent_at && <span>保存后原发送记录保留，当前报价更新为未发送</span>}
                </div>}
                {!draft && singleFreight?.description && <small className="quote-freight-note-inline">{singleFreight.description}</small>}
              </div>
              <span className="quote-summary-amount">
                {!distribution && <small className="quote-freight-customer-label">客户另付运费</small>}
                {distribution ? '单价已含基础运费' : draft ? (payer === 'company' ? '¥0.00' : '编辑中') : !existingFreight && !freightUnconfirmed ? '—' : <>
                  {(!freightUnconfirmed || existingFreight) && cny(summary.logistics_amount_exact ?? summary.logistics_amount)}
                  {freightUnconfirmed && <span className="quote-freight-pending">{existingFreight ? ' · 待确认' : '待确认'}</span>}
                </>}
              </span>
            </div>
            {(version.invoice_type || (canManage && editable)) && <div className="quote-summary-line">
              <span className="quote-summary-label">{version.invoice_type ? `${version.price_includes_tax ? '其中税费' : '税费'} · ${version.invoice_type_label}（${version.invoice_tax_rate}%）` : '税费'}</span>
              {canManage && editable && <div className="quote-summary-actions">
                <button type="button" className="crm-text-action" aria-haspopup="dialog" onClick={() => setInvoiceVisible(true)}>开票与税费</button>
              </div>}
              <span className="quote-summary-amount">{version.invoice_type ? cny(invoiceTax) : '—'}</span>
            </div>}
            {Number(otherFees) !== 0 && <div className="quote-summary-line">
              <span className="quote-summary-label">其他费用</span>
              <span className="quote-summary-amount">{cny(otherFees)}</span>
            </div>}
            {Number(detail.summary?.discount_amount_exact ?? summary.discount_amount) !== 0 && <div className="quote-summary-line">
              <span className="quote-summary-label">优惠</span>
              <span className="quote-summary-amount">{cny(detail.summary?.discount_amount_exact ?? summary.discount_amount)}</span>
            </div>}
          </div>
          <div className="quote-summary-total">
            <div className="qst-main">
              <span className="qst-label">应付合计</span>
              <span className="qst-amount">{cny(version.total_amount_exact ?? summary.total_amount)}</span>
            </div>
            <div className="quote-document-profit">
              <span className="qst-label">预计利润合计</span>
              {/* ⚠️ 无 `price:manage` 时后端会把 `total_profit` 置 null
                  （2026-10-14 审查修）—— 原来写 `?? 0` 会显示成「¥0.00」，
                  看着像"这单不赚钱"，而不是"你没权限看"。 */}
              <span>
                {version.total_profit == null
                  ? can('price:manage') && (detail.cost_problems ?? []).length > 0
                    ? '待补成本'
                    : '无价格权限，不显示利润'
                  : cny(version.total_profit)}
              </span>
            </div>
          </div>
        </SectionCard>
        {additionalCharges.length > 0 && <div className="quote-document-fees">
          <h3>附加费用</h3>
          <div className="table-x-scroll" role="region" aria-label="附加费用明细" tabIndex={0}>
            <Table<QuoteChargeRow>
              className="quote-charge-table"
              columns={[
                {
                  title: '类型',
                  dataIndex: 'type_label',
                  width: 110,
                  render: (label: string, record: QuoteChargeRow) => record.is_logistics
                    ? (record.freight_payer ?? '报价运费') : label,
                },
                {
                  // 运费要能一眼看出"确认了没有"：金额 0 不等于已确认零运费，
                  // 空输入与明确零运费必须分得开（正式发送要求后者）。
                  title: '说明',
                  dataIndex: 'description',
                  render: (v: string | null, record: QuoteChargeRow) => (
                    <span>
                      {v ?? '-'}
                      {record.is_logistics &&
                        (record.logistics_confirmed_at ? (
                          <Tag size="small" type="light" color="green" style={{ marginLeft: 6 }}>
                            运费已确认
                          </Tag>
                        ) : (
                          <Tag size="small" type="light" color="orange" style={{ marginLeft: 6 }}>
                            待确认运费
                          </Tag>
                        ))}
                    </span>
                  ),
                },
                {
                  title: '金额',
                  dataIndex: 'amount',
                  width: 184,
                  align: 'right' as const,
                  className: 'cell-right quote-charge-amount',
                  render: (v: number, record: QuoteChargeRow) => cny(record.amount_exact ?? v),
                },
                {
                  // 锁版之后这一列**照旧露出运费的那两个动作**（2026-10-14 修）。
                  //
                  // 后端一直允许"改运费 / 删运费"（`ensure_charge_change_allowed`
                  // 只要改前改后都是运费就放行），而从前这一列整个挂在 `editable` 上：
                  // 版本一审批通过就只剩「补填运费」，用户想录真实运费**只能再加一条**，
                  // 多条运费会被累加进总额 —— 那张「订单 501 / 报价 581」就是这么来的。
                  // 判据与「补填运费」按钮同源（`canEditFreightOnly`），没另立一套。
                  // 表头原来留空（title: ''）—— 一张表的最后一列没有列名，
                  // 只能靠"改/删除"这两个词猜它是操作列；补上「操作」。
                  title: '操作',
                  width: 100,
                  render: (_: unknown, record: QuoteChargeRow) => {
                    if (!canManage) return null
                    const touchable = editable || (Boolean(record.is_logistics) && canEditFreightOnly)
                    if (!touchable) return null
                    return (
                      <span style={{ display: 'inline-flex', gap: 10 }}>
                        <button type="button" className="crm-text-action" onClick={() => openChargeEditor(record)}>改</button>
                        {!(record.charge_type==='tax' && version.invoice_type) && <Popconfirm
                          title="删除这条费用？"
                          onConfirm={() => removeCharge(record)}
                        >
                          <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>删除</button>
                        </Popconfirm>}
                      </span>
                    )
                  },
                },
              ]}
              dataSource={additionalCharges}
              rowKey="id"
              scroll={{ x: '100%' }}
              pagination={false}
              empty="没有附加费用"
            />
          </div>
        </div>}
      </div>}
      </div>

      {basisItem && <Modal title="核价依据" width={520} visible closeOnEsc footer={null} onCancel={() => setBasisItemId(undefined)}>
        <div className="quote-basis-dialog">
          <div className="quote-basis-product">
            <span className="ds-icon tone-blue"><IconPriceTag size="small" /></span>
            <div>
              <strong>{displayName(basisItem.sku_name) || basisItem.sku_code}</strong>
              <small>商品编码 {basisItem.sku_code || '未维护'}</small>
            </div>
          </div>
          <dl className="quote-basis-values">
            <div className="quote-basis-card is-cost">
              <dt>{legacyBasis ? '成本快照（含运费）' : '商品成本'}</dt>
              <dd>{basisItem.cost_snapshot == null ? '—' : formatUnitPrice(basisItem.cost_snapshot + (legacyBasis ? basisItem.logistics_cost_snapshot ?? 0 : 0), 'CNY')}</dd>
            </div>
            <div className="quote-basis-card is-suggest">
              <dt>建议价</dt>
              <dd>{basisItem.recommended_price_snapshot == null ? '—' : formatUnitPrice(basisItem.recommended_price_snapshot_exact ?? basisItem.recommended_price_snapshot, 'CNY')}</dd>
            </div>
            <div className="quote-basis-card is-floor">
              <dt className="crm-help-label">本版核价底价 <HelpTip forLabel="本版核价底价" text="草稿按本版保存的底价和当前适用控价中较高的一项核对。有效客户约定价另行核对。" /></dt>
              <dd>{quoteFloorText(basisItem)}</dd>
            </div>
          </dl>
          {detail.cost_problems?.filter(problem => problem.item_id === basisItem.id).map(problem => (
            <p key={problem.item_id} className="quote-basis-warning">{problem.reason}</p>
          ))}
          <p className="quote-basis-note">
            <IconInfoCircle size="small" />
            <span>这里显示本版保存的核价数据，提交时会复核当前权限和控价。</span>
          </p>
          {canManage && editable && !distribution && basisItem.sku_id && (
            <Popconfirm title="用当前成本和控价重新核算所有现货明细？"
              content="保留报价单价和数量。核价结果可能改变是否需要审批。"
              onConfirm={() => costRefreshMutation.mutate()}>
              <Button size="small" loading={costRefreshMutation.isPending}>更新草稿核价</Button>
            </Popconfirm>
          )}
        </div>
      </Modal>}

      <SideSheet
        title="运费试算"
        closeOnEsc
        visible={canEstimateFreight && freightPanelVisible}
        onCancel={() => setFreightPanelVisible(false)}
        width="min(960px, 100vw)"
        className="quote-freight-sheet"
      >
        {!canFillFreight && <p className="quote-freight-note">此报价的运费当前不可修改，试算结果供参考</p>}
        {canFillFreight && !canApplyFreightEstimate && <p className="quote-freight-note">
          {freights.length > 1
            ? '已有多笔运费，试算结果仅供参考。请到费用明细中逐笔核对'
            : '多商品或定制报价请与物流公司核对整单运费，再填写运费'}
        </p>}
        <ExpressFreightPanel
          key={version.id}
          quoteItems={detail.items.flatMap(item => item.sku_id == null ? [] : [{
            sku_id: item.sku_id,
            quantity: item.quantity_exact ?? String(item.quantity),
            label: item.sku_name ?? item.sku_code ?? '报价商品',
          }])}
          onApply={canApplyFreightEstimate ? applyFreightEstimate : undefined}
        />
      </SideSheet>

      <div hidden={detailView !== 'versions'} className="quote-document-content" role="tabpanel" aria-label="历史版本">
        <SectionCard title={<span className="ds-head"><span className="ds-icon tone-purple"><IconRefresh size="small" /></span><span className="ds-head-title">报价版本</span></span>} className="quote-document-section" extra={
          canManage && !rejection && !orderLocked && <Button size="small" loading={versionMutation.isPending} onClick={() => submitVersion()}>新建版本</Button>
        }>
        <div className="quote-version-row">
          {allVersionIds.length > 1 && <div className="quote-version-tabs">
            <span style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>版本：</span>
            {(versionsQuery.data ?? []).map((item) => (
              <Button
                key={item.id}
                size="small"
                // 当前版本原来是一块实心主色按钮，在页头下面又压一个深色块。
                // 版本标签使用浅色底表示选中。
                theme={item.id === version.id ? 'light' : 'borderless'}
                onClick={() => setSearchParams({ version: String(item.id) })}
              >
                V{item.version_no}
              </Button>
            ))}
          </div>}
          <div className="quote-version-meta">
            {version.approval_status === 'not_submitted' && <span>草稿</span>}
            {version.approval_status === 'pending' && <span>审批中</span>}
            {version.approval_status === 'approved' && <span className="qvm-chip">{confirmedVersionLabel}</span>}
            {version.sent_at && (
              <span>已发送 {formatBeijingDate(version.sent_at)}</span>
            )}
            {version.accepted_at && (
              <span className="qvm-chip qvm-chip-ok">
                客户已接受 {formatBeijingDate(version.accepted_at)}
              </span>
            )}
            {version.declined_at && (
              <span className="qvm-chip qvm-chip-bad">客户已拒绝</span>
            )}
          </div>
        </div>

        </SectionCard>
        {detailView === 'versions' && <SectionCard title={<span className="ds-head"><span className="ds-icon tone-blue"><IconHistogram size="small" /></span><span className="ds-head-title">价格试算与版本对比</span></span>} className="quote-document-section">
          <WhatIfPanel key={version.id} quoteId={quoteId} versionId={version.id} items={detail.items} />
        </SectionCard>}

      {detail.approval && (
        <SectionCard title={<span className="ds-head"><span className="ds-icon tone-teal"><IconSend size="small" /></span><span className="ds-head-title">审批记录</span></span>} className="quote-document-section">
          <Table
            columns={[
              { title: '动作', dataIndex: 'action', width: 120,
                render: (v: string) =>
                  ({ submit: '提交申请', approve: '同意', reject: '拒绝', withdraw: '撤回', transfer: '转交' })[v] ?? '审批操作' },
              { title: '处理人', dataIndex: 'approver_name', width: 150,
                render: (v: string | null, row: ApprovalRecordRow) => (
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                    {v ?? '-'}
                    {(row.action === 'approve' || row.action === 'reject') && row.approver_id != null && row.approver_id === detail.approval?.applicant_id && (
                      <Tag color="orange" size="small">本人审批</Tag>
                    )}
                  </span>
                ) },
              { title: '意见', dataIndex: 'comment', render: (v: string | null) => v ?? '-' },
              {
                title: '审批时间',
                dataIndex: 'created_at',
                width: 190,
                render: (v: string) => formatBeijingTime(v),
              },
            ]}
            dataSource={detail.approval.records}
            rowKey="id"
            pagination={false}
          />
        </SectionCard>
      )}

      </div>

      <div hidden={detailView !== 'quote'} className="quote-document-content">
      {/* 关联询价的审批：只有明细里带 inquiry_id 才出现，纯现货报价看不到这张卡 */}
      {linkedInquiries.length > 0 && (
        <SectionCard title={<span className="ds-head"><span className="ds-icon tone-orange"><IconLink size="small" /></span><span className="ds-head-title crm-help-label">关联询价的审批进度
          <HelpTip forLabel="关联询价的审批进度" text="正式发送前，关联询价须完成核价和报价复核。后续打样、采购、备货可以继续进行" />
        </span></span>} className="oa-inquiry-card quote-document-section">
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginBottom: 12 }}>
            「核价 / 报价复核」在天初 OA 的询价单上办理；这一层没通过时，正式对外发送仍会被拦
          </div>
          {inquiryApprovalsQuery.isError && (
            <div className="inline-note" role="status" style={{ display: 'grid', gap: 6, justifyItems: 'start' }}>
              <span>暂时无法确认关联询价的审批进度；这不影响保存草稿</span>
              <Button
                size="small"
                theme="borderless"
                style={{ paddingLeft: 0 }}
                onClick={() => void inquiryApprovalsQuery.refetch()}
              >
                重新读取审批进度
              </Button>
            </div>
          )}
          {/* 不用表格：这里最多一两条，五列表格会把两三个词摊到一屏宽，
              两头都贴着卡片边，看着像被挤出来的一排字。
              改成"左主信息 + 右状态/动作"的两栏行，行与行之间一条细线。 */}
          <div className="oa-inquiry-list">
            {inquiryApprovalRows.map((row) => (
              <div className="oa-inquiry-row" key={row.key}>
                {/* 左边是一段"审批概况"，右边只有一个按钮：
                    状态贴编号，不再单独飘到右上角；按钮垂直居中，
                    不和状态标签在右上角上下挤成一对。 */}
                <div className="oa-inquiry-main">
                  <div className="oa-inquiry-head">
                    <span className="oa-inquiry-no">{row.inquiry.inquiryNo ?? '未编号需求'}</span>
                    {row.latest ? (
                      <Tag
                        color={row.latest.status === 'approved' ? 'green'
                          : row.latest.status === 'pending' ? 'orange'
                            : row.latest.status === 'rejected' ? 'red' : 'grey'}
                        type="light"
                      >
                        {row.latest.status_label}
                      </Tag>
                    ) : (
                      <Tag color="grey" type="light">未发起</Tag>
                    )}
                  </div>
                  <span className="oa-inquiry-meta">
                    {row.latest ? (
                      <>
                        {'当前阶段 '}
                        <strong>{row.stageText || (row.latest.status === 'pending' ? '同步后可见' : '—')}</strong>
                        {` · 第 ${row.latest.submit_round ?? 1} 轮 · 最近同步 ${row.latest.synced_at ? formatBeijingTime(row.latest.synced_at) : '从未同步'}`}
                      </>
                    ) : (
                      '尚未发起天初 OA 审批'
                    )}
                  </span>
                  {row.quotation?.approved && (
                    <span className="oa-stage-approved crm-help-label">
                      ✓ 核价 / 报价复核已通过
                      <HelpTip forLabel="核价与报价复核" text="天初 OA 里核价和报价复核两个节点都通过了；之后这份报价才能正式发给客户" />
                    </span>
                  )}
                </div>
                {row.latest?.provider === 'self_oa' && canManage && (
                  <span className="oa-inquiry-action">
                    {<AutoOaSync
                      row={row.latest}
                      invalidateKeys={[
                        ['quote-linked-inquiry-approvals', linkedInquiryKey],
                        ['quote-version', versionId],
                        ['quote-versions', quoteId],
                      ]}
                    />}
                    <SyncOaButton
                      oaId={row.latest.id}
                      invalidateKeys={[
                        ['quote-linked-inquiry-approvals', linkedInquiryKey],
                        ['quote-version', versionId],
                        ['quote-versions', quoteId],
                      ]}
                    />
                  </span>
                )}              </div>
            ))}
          </div>
        </SectionCard>
      )}

      </div>

      <Modal
        width={520}
        title={`改价：${priceTarget?.sku_code ?? ''}`}
        visible={Boolean(priceTarget)}
        onCancel={() => setPriceTarget(null)}
        onOk={() => {
          if (!newPrice.trim() || Number(newPrice) <= 0) {
            Toast.warning('请输入有效价格')
            return
          }
          priceMutation.mutate()
        }}
        confirmLoading={priceMutation.isPending}
        okText="保存"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          {/* 三个参考价拆成柔和分色小格，数字加粗，扫一眼就知道哪个是底线。 */}
          <div className="quote-price-refs">
            <div className="quote-price-ref is-cost">
              <span>成本</span>
              <strong>
                {priceTarget?.cost_snapshot == null || priceTarget.logistics_cost_snapshot == null
                  ? '-'
                  : formatUnitPrice(priceTarget.cost_snapshot + priceTarget.logistics_cost_snapshot, 'CNY')}
              </strong>
            </div>
            <div className="quote-price-ref is-suggest">
              <span>建议价</span>
              <strong>
                {/* 建议价原来直接印库里的四位小数（¥142.8571），和左右两栏的两位小数不一样 */}
                {priceTarget?.recommended_price_snapshot == null
                  ? '-'
                  : formatUnitPrice(priceTarget.recommended_price_snapshot, 'CNY')}
              </strong>
            </div>
            <div className="quote-price-ref is-floor">
              <span>本版核价底价</span>
              <strong>
                {quoteFloorText(priceTarget)}
              </strong>
            </div>
          </div>
          {/* 输入框只有 placeholder 自我介绍，点进去字就没了 —— 补固定标签 */}
          <div className="form-rows">
            <div className="form-row">
              <label className="form-row-label">{distribution ? '含基础运费单价' : '实际报价'}</label>
              <div className="form-row-control">
                <Input value={newPrice} onChange={setNewPrice} placeholder="填数字，单位元" />
              </div>
            </div>
          </div>
          <div className="quote-price-hint">
            <IconInfoCircle size="small" />
            <span>保存后会按你的价格权限重新判断是否需要审批</span>
          </div>
        </div>
      </Modal>

      <Modal
        title={hasQuoteItems ? '编辑报价明细' : '添加报价明细'}
        visible={itemsVisible}
        onCancel={() => setItemsVisible(false)}
        onOk={() => itemsMutation.mutate()}
        confirmLoading={itemsMutation.isPending}
        okText="保存明细"
        /* 固定 900 在 681px 视口下会顶出屏幕，改成跟着视口收窄 */
        width={Math.min(900, window.innerWidth - 24)}
      >
        <div className="qie">
          <div className="qie-note">
            <span className="qie-note-icon" aria-hidden>i</span>
            <p>
              {hasQuoteItems ? (
                <>保存后将更新当前版本，<strong>已删除的明细将被移除</strong></>
              ) : (
                <>新增明细将追加至当前报价</>
              )}<br />
              {distribution ? <>
                <strong>每款填含运单价</strong>　例如商品 36 元、基础运费 7 元，这里填 43 元。<br />
                偏远地区另收的运费不用填，核价时会单独列出。公司预计运费仅用于估算利润。
              </> : '选择商品可查看图片及参考价，报价可修改，定制件需填写成本和报价'}
            </p>
          </div>
          <div className="qie-list">
            {itemRows.map((row, index) => (
              <div className="qie-row" key={index}>
                <div className="qie-row-head">
                  <div className="qie-row-title">
                    {/* 原来这里是「01 + 明细 1」两个元素，说的是同一件事；
                        2026-12-07 主人选 A：只留序号块，读屏靠 title 补全语义。 */}
                    <span
                      className="qie-row-index"
                      title={`第 ${index + 1} 条明细`}
                    >
                      {String(index + 1).padStart(2, '0')}
                    </span>
                    <span className={`qie-mode-pill ${row.mode === 'custom' ? 'is-custom' : ''}`}>
                      {row.mode === 'custom' ? '定制' : '现货'}
                    </span>
                  </div>
                  <Button
                    theme="borderless"
                    type="danger"
                    size="small"
                    className="qie-remove"
                    onClick={() => setItemRows((rows) => rows.filter((_, i) => i !== index))}
                  >
                    删除
                  </Button>
                </div>
                <div className={`qie-grid ${row.mode === 'custom' ? 'is-custom' : ''}`}>
                  <ItemField label="录入方式" className="qie-field-mode">
                    <Select
                      style={{ width: '100%' }}
                      value={row.mode}
                      onChange={(value) =>
                        patchRow(index, {
                          mode: value as ItemDraftRow['mode'],
                          sku_id: undefined,
                          inquiry_id: undefined,
                          spec: undefined,
                          prices: undefined,
                          unit_cost: '',
                          quoted_price: '',
                        })
                      }
                      optionList={[
                        { value: 'sku', label: '现货 SKU' },
                        { value: 'custom', label: '定制需求' },
                      ]}
                    />
                  </ItemField>
                  {row.mode === 'custom' ? (
                    <ItemField label="定制需求" className="qie-field-product">
                      <RecordSearchSelect<CustomInquiryRow>
                        key={`quote-inquiry-${quoteId}-${index}-${quoteCustomerId}`}
                        scope={`quote-inquiry-${quoteCustomerId}`}
                        enabled={itemsVisible && Boolean(quoteCustomerId)}
                        placeholder={customerHasInquiries ? '输入需求标题或编号搜索' : '本客户暂无可选定制需求'}
                        value={row.inquiry_id}
                        fallbackLabel={row.inquiry_id ? `原关联需求 编号 ${row.inquiry_id}` : undefined}
                        list={(input) => listCustomInquiries({ ...input, customer_id: quoteCustomerId })}
                        labelOf={(item) => `${item.inquiry_no ?? `编号 ${item.id}`} · ${item.title}`}
                        accept={inquiryAccepted}
                        onChange={(item) => {
                          if (item?.id !== row.inquiry_id) {
                            const prices = factoryPrices(item)
                            const single = prices.length === 1 ? prices[0] : undefined
                            patchRow(index, { inquiry_id: item?.id, prices, spec:single?.spec, unit_cost: single?.price ?? '', quoted_price: '' })
                          }
                        }}
                        style={{ width: '100%' }}
                      />
                      {/* 下拉只列**本客户**的需求（2026-10-12 主人提问核实）：空的时候要说清
                          是"这个客户还没有需求"，而不是让用户以为系统里没数据、或者去别处找。
                          改成服务端搜索后，依据总数判断空态，不再看"第一页有没有"。 */}
                      {!inquiriesCountQuery.isLoading && !customerHasInquiries && !row.inquiry_id && (
                        <span className="qie-inline-hint">
                          请到<Link to="/inquiries" style={{ margin: '0 4px' }}>「定制需求」</Link>
                          选择客户的当前版本，或打开该需求已经关联的原报价
                        </span>
                      )}
                    </ItemField>
                  ) : (
                    <ItemField label="现货 SKU" className="qie-field-product">
                      <Select
                        style={{ width: '100%' }}
                        placeholder="选择 SKU"
                        filter={optionMatcher}
                        value={row.sku_id}
                        onChange={(value) => {
                          if (value !== row.sku_id) patchRow(index, { sku_id: value as number, quoted_price: '', price_edited: false })
                        }}
                        {...skuOptions}
                      />
                    </ItemField>
                  )}
                  <ItemField label="数量" className="qie-field-qty">
                    <Input
                      placeholder="数量"
                      value={row.quantity}
                      onChange={(value) => patchRow(index, { quantity: value })}
                    />
                  </ItemField>
                  {row.mode === 'sku' ? (
                    <QuoteItemPrices distributionPricing={distribution}
                      includesTax={version.price_includes_tax}
                      sku={(skusQuery.data ?? []).find((sku) => sku.id === row.sku_id)}
                      customerId={quoteCustomerId}
                      quantity={row.quantity}
                      value={row.price_edited || row.quoted_price ? row.quoted_price : undefined}
                      onChange={(value) => patchRow(index, { quoted_price: value, price_edited: true })}
                    />
                  ) : (
                    <ItemField label={distribution ? '含运单价（元）' : version.price_includes_tax ? '含税对客单价（元）' : '对客单价（元）'} className="qie-field-price">
                      <Input placeholder={distribution ? "含基础运费" : "对客单价"} inputMode="decimal" value={row.quoted_price}
                        onChange={(value) => patchRow(index, { quoted_price: value })} />
                    </ItemField>
                  )}
                  {row.mode === 'custom' && (
                    <ItemField label="出厂单价（元，必填）" className="qie-field-cost">
                      <FactoryPriceSelect inquiryId={row.inquiry_id} prices={row.prices} cost={row.unit_cost} spec={row.spec}
                        onChange={p=>patchRow(index,{spec:p.spec,unit_cost:p.price})}/>
                    </ItemField>
                  )}
                  <ItemField label="备注" className="qie-field-remark">
                    <Input
                      placeholder="可选，例如交期、包装要求"
                      value={row.remark}
                      onChange={(value) => patchRow(index, { remark: value })}
                    />
                  </ItemField>
                </div>
              </div>
            ))}
          </div>
          <div className="qie-add">
            <Button
              className="qie-add-button"
              theme="borderless"
              onClick={() =>
                setItemRows((rows) => [
                  ...rows,
                  { mode: 'sku', quantity: '1', quoted_price: '', unit_cost: '', remark: '' },
                ])
              }
            >
              + 添加一行
            </Button>
            <span className="qie-add-hint">可一次录入多条，保存时整版提交</span>
          </div>
        </div>
      </Modal>

      {invoiceVisible && <QuoteInvoiceEditor version={version} goods={detail.summary?.goods_amount_exact??String(version.subtotal_amount)}
        hasManualTax={!version.invoice_type && detail.charges.some(c=>c.charge_type==='tax')}
        onClose={()=>setInvoiceVisible(false)} onSaved={()=>{setInvoiceVisible(false);refresh()}} />}
      <Modal
        width={600}
        title={editable ? '添加附加费用' : '填写报价运费'}
        visible={chargeVisible}
        onCancel={() => {setChargeVisible(false)}}
        onOk={() => chargeMutation.mutate()}
        confirmLoading={chargeMutation.isPending}
        okText={editable ? '添加' : '保存运费'}
        // 已经有一条运费时**不给提交**（后端也会按同一条判据拒），先把去处说清楚
        okButtonProps={{ disabled: !editable && Boolean(existingFreight) }}
      >
        <p className="modal-desc">{chargeForm.charge_type === 'logistics' ? QUOTE_FREIGHT_GUIDE : '费用或优惠计入报价总额'}</p>
        <div style={{ display: 'grid', gap: 12 }}>
          {/* 锁版之后只允许运费（后端 `ensure_charge_change_allowed` 也是这个判据）：
              这里把选项直接收敛成一项，而不是让用户选完再被拒 —— 少一次白填。
              顺带说明**为什么只有它**、以及补完之后还要做什么。 */}
          {!editable && (existingFreight ? (
            // 已经有一条了：说清"不该再加"，并指出"去哪里改" —— 这一支正是
            // 2026-10-14 那张「订单 501 / 报价 581」踩的坑：当时没有这一支，
            // 用户只能再加一条，两条被累加进总额。
            <div className="send-context">
              <div className="send-context-line">
                这一版已经有一条运费 {formatMoney(existingFreight.amount_exact ?? existingFreight.amount, 'CNY')}
                {existingFreight.description ? `（${existingFreight.description}）` : '（没写说明）'}
                ，不能再新增第二条
              </div>
              <div className="send-context-hint">
                请在「金额汇总」的运费行修改或删除
              </div>
            </div>
          ) : (
            <div className="send-context">
              <div className="send-context-line">
                这一版{version?.sent_at ? '已经发送给客户' : version?.approval_status === 'pending' ? '正在审批' : confirmedVersionLabel}，还可以补填运费
              </div>
              <div className="send-context-hint">
                补填运费无需重走审批。修改其他费用和优惠请新建版本
                {version?.sent_at ? '修改运费后，本版报价更新为未发送' : ''}
              </div>
            </div>
          ))}
          {/* 三个框原来全靠 placeholder 自我介绍：一点进去字就没了，
              三个空格子长得一模一样，填完也看不出这格是"说明"还是"金额"。
              每格上面配一个固定小标签（和数据字典、回收节奏同一套做法），
              placeholder 只留"怎么填"的例子。 */}
          <div className="form-rows">
            <div className="form-row">
              <label className="form-row-label">类型</label>
              <div className="form-row-control">
                <Select
                  value={chargeForm.charge_type}
                  onSelect={(value) => {if(value==='tax'){setChargeVisible(false);setInvoiceVisible(true)}else setChargeForm({ ...chargeForm, charge_type: value as string })}}
                  optionList={editable ? CHARGE_TYPES.filter(item => item.value !== 'logistics') : CHARGE_TYPES.filter((item) => item.value === 'logistics')}
                  disabled={!editable}
                  style={{ width: '100%' }}
                />
              </div>
            </div>
            <div className="form-row">
              <label className="form-row-label">{chargeForm.charge_type === 'other' ? '具体费用' : '说明'}</label>
              <div className="form-row-control">
                <Input
                  value={chargeForm.description}
                  onChange={(value) => setChargeForm({ ...chargeForm, description: value })}
                  placeholder={chargeForm.charge_type === 'other' ? '请填写具体费用，如装卸费' : '例如：宁波到苏州运费'}
                  disabled={!editable && Boolean(existingFreight)}
                />
              </div>
            </div>
            {chargeForm.charge_type === 'logistics' && (
              <div className="form-row">
                <label className="form-row-label">运费承担方</label>
                <div className="form-row-control">
                  <Select aria-label="报价运费承担方" placeholder="请选择"
                    value={chargeForm.payer || undefined} optionList={QUOTE_FREIGHT_PAYERS}
                    onChange={(value) => setChargeForm({ ...chargeForm, payer: value as QuoteFreightPayer })}
                    disabled={!editable && Boolean(existingFreight)} style={{ width: '100%' }} />
                </div>
              </div>
            )}
            <div className="form-row">
              <label htmlFor="quote-charge-amount" className="form-row-label">
                {chargeForm.charge_type === 'logistics' ? (chargeForm.payer === 'company' ? (distribution ? '公司预计运费' : '公司承担运费') : CUSTOMER_FREIGHT_LABEL) + '（元）' : '金额'}
              </label>
              <div className="form-row-control">
                <Input
                  id="quote-charge-amount"
                  value={chargeForm.amount}
                  onChange={(value) => setChargeForm({ ...chargeForm, amount: value })}
                  placeholder={
                    chargeForm.charge_type === 'discount'
                      ? '填正数，系统自动扣减'
                      : chargeForm.charge_type === 'logistics'
                        ? '填写运费金额'
                        : '填写金额'
                  }
                  disabled={(!editable && Boolean(existingFreight))
                    || (chargeForm.charge_type === 'logistics' && !chargeForm.payer)}
                />
                {chargeForm.charge_type === 'logistics' && (
                  <div className="form-row-hint" style={{ lineHeight: 1.6 }}>
                    {quoteFreightHint(chargeForm.payer)}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      </Modal>

      {/* 改一条已有费用（2026-10-14 新增入口）。
          后端 `PATCH /quote-charges/{id}` 一直存在，只是前端从来没接过 ——
          于是"运费填错了"在锁版之后只能"再加一条"，而多条会被累加进总额。
          这里**只暴露说明与金额**：分类码锁版后不能改（后端会拒），草稿态想换分类
          直接删了重加更直白，给它一个下拉反而像支持切换分类。 */}
      <Modal
        width={520}
        title={editCharge?.is_logistics ? '修改运费' : '改这条费用'}
        visible={Boolean(editCharge)}
        onCancel={() => {setEditCharge(null)}}
        onOk={() => updateChargeMutation.mutate()}
        confirmLoading={updateChargeMutation.isPending}
        okText="保存"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          {editCharge?.is_logistics && (
            <div className="send-context">
              <div className="send-context-line">{QUOTE_FREIGHT_GUIDE}</div>
              {version?.sent_at && (
                <div className="send-context-hint">保存后，这一版需要重新登记发送</div>
              )}
            </div>
          )}
          <Input
            value={editChargeForm.description}
            onChange={(value) => setEditChargeForm({ ...editChargeForm, description: value })}
            placeholder="说明，例如：宁波到苏州运费"
          />
          {editCharge?.is_logistics && (
            <div>
              <div>运费承担方</div>
              <Select aria-label="修改报价运费承担方" value={editChargeForm.payer}
                optionList={QUOTE_FREIGHT_PAYERS}
                onChange={(value) => setEditChargeForm({ ...editChargeForm, payer: value as QuoteFreightPayer })}
                style={{ width: '100%' }} />
            </div>
          )}
          <label htmlFor="quote-edit-charge-amount">
            {editCharge?.is_logistics ? (editChargeForm.payer === 'company' ? (distribution ? '公司预计运费' : '公司承担运费') : CUSTOMER_FREIGHT_LABEL) + '（元）' : editCharge?.is_discount ? '优惠金额' : '金额'}
          </label>
          <Input
            id="quote-edit-charge-amount"
            value={editChargeForm.amount}
            disabled={editCharge?.is_logistics && !editChargeForm.payer}
            onChange={(value) => setEditChargeForm({ ...editChargeForm, amount: value })}
            placeholder={
              editCharge?.is_discount
                ? '优惠金额（填正数，系统自动扣减）'
                : editCharge?.is_logistics ? '填写运费金额' : '填写金额'
            }
          />
          {editCharge?.is_logistics && <div className="form-row-hint">{quoteFreightHint(editChargeForm.payer)}</div>}
        </div>
      </Modal>

      <Modal
        title={needsApproval ? '申请价格审批' : '确认报价'}
        visible={submitVisible}
        onCancel={() => { if (!submitMutation.isPending) setSubmitVisible(false) }}
        onOk={() => {
          if (freightUnconfirmed) {
            Toast.error(freightUnconfirmed)
            return
          }
          submitMutation.mutate(false)
        }}
        confirmLoading={submitMutation.isPending}
        okText={needsApproval ? '提交审批' : '确认报价'}
        okButtonProps={{ disabled: Boolean(freightUnconfirmed || priceBlock) }}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          {freightUnconfirmed && (
            <div className="send-context" style={{ borderLeft: '3px solid var(--crm-warning)' }}>
              <div className="send-context-line">
                <Tag size="small" type="light" color="orange" style={{ marginRight: 6 }}>
                  待补运费
                </Tag>
                请先确认运费
              </div>
              <div className="send-context-hint">
                {freightUnconfirmed}
              </div>
            </div>
          )}
          {submitMutation.error && (
            <div className="send-context" role="alert" style={{ borderLeft: '3px solid var(--crm-error)' }}>
              {submitMutation.error.message}
            </div>
          )}
          <div style={{ color: 'var(--crm-text-2)', fontSize: 13 }}>
            {needsApproval
              ? '审批通过后，填好运费即可下单。'
              : '确认后将锁定本版报价。如需改价，可新建版本。'}
          </div>
          <Input
            value={submitReason}
            onChange={setSubmitReason}
            placeholder="申请说明（可不填），例如：客户年度大单要求让价"
          />
        </div>
      </Modal>

      <Modal
        width={520}
        title="作废报价"
        visible={voidVisible}
        onCancel={() => { if (!voidMutation.isPending) setVoidVisible(false) }}
        onOk={() => voidMutation.mutate()}
        confirmLoading={voidMutation.isPending}
        okText="确认作废"
        okButtonProps={{ disabled: !voidReason.trim(), type: 'danger' }}
      >
        <div style={{ display: 'grid', gap: 10 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            作废后报价仍保留在列表（状态“已作废”），不能再发送或改版
          </div>
          <TextArea
            value={voidReason}
            onChange={setVoidReason}
            maxLength={255}
            placeholder="填写作废原因（必填，例如：客户取消合作 / 价格作废重报）"
          />
        </div>
      </Modal>

      <Modal
        title="记录客户反馈"
        visible={feedbackVisible && canManage && canRespond}
        onCancel={() => { if (!acceptMutation.isPending) setFeedbackVisible(false) }}
        footer={(
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <Button type="tertiary" onClick={() => setFeedbackVisible(false)} disabled={acceptMutation.isPending}>取消</Button>
            <Button type="danger" theme="outline" disabled={acceptMutation.isPending} onClick={() => {
              setFeedbackVisible(false)
              setDeclineVisible(true)
            }}>客户拒绝</Button>
            <Button type="primary" theme="solid" loading={acceptMutation.isPending} onClick={() => {
              acceptMutation.mutate(undefined, { onSuccess: () => setFeedbackVisible(false) })
            }}>客户接受</Button>
          </div>
        )}
      >
        请按客户实际答复登记。
      </Modal>

      <Modal
        width={520}
        title="记录客户拒绝"
        visible={declineVisible}
        onCancel={() => setDeclineVisible(false)}
        onOk={() => declineMutation.mutate()}
        confirmLoading={declineMutation.isPending}
        okText="确认记录"
      >
        <TextArea value={declineReason} onChange={setDeclineReason}
          placeholder="填写客户实际拒绝原因（可不填）" />
      </Modal>

      {/* 「确认已发给客户」（2026-10-12 主人反馈"可模糊"后重做）。
          原来只有一个渠道下拉 + 一个自由文本输入框，**没有任何一句话说清这是在登记什么**：
          发给客户还是发给主管、登记完会发生什么、系统到底发没发出去 —— 全靠猜。 */}
      <Modal
        title={version?.sent_at ? '登记再次发送' : '确认已发给客户'}
        visible={sendVisible}
        onCancel={() => {
          setSendVisible(false)
          setSendTouched(false)
        }}
        onOk={submitSend}
        confirmLoading={sendMutation.isPending}
        okText="确认：我已经发给客户了"
        width={520}
      >
        <div style={{ display: 'grid', gap: 14 }}>
          {/* ① 先说是哪一份、发给谁 —— 原来的弹窗连报价单号都不显示 */}
          <div className="send-context">
            <div className="send-context-line">
              报价单 <strong>{quote?.quote_no}</strong>
              <Tag size="small" style={{ marginLeft: 6 }}>V{version?.version_no}</Tag>
            </div>
            <div className="send-context-line">
              这是「已发给客户」的记录：
              <strong>{quote?.customer_name || '（未取到客户名）'}</strong>
            </div>
            <div className="send-context-hint">
              请在发出本版报价后确认。需要报价文件时，可下载 PDF。
              登记后，这一版会锁定并记录发送状态
              <div style={{ marginTop: 6 }}>
                <GuardedButton
                  size="small"
                  theme="borderless"
                  type="tertiary"
                  disabled={pdfBlockedReasons.length > 0}
                  blockedReasons={pdfBlockedReasons}
                  onClick={downloadCurrentPdf}
                >
                  下载报价 PDF
                </GuardedButton>
              </div>
            </div>
          </div>

          {/* ② 渠道：默认是这个人上次用过的，不是写死的邮件 */}
          <div>
            <div className="send-field-label">通过什么发给客户的</div>
            <Select
              value={channelOption.selectValue}
              onSelect={channelOption.onSelect}
              optionList={orderedChannels(currentUser?.id).map((value) => ({ value, label: value }))}
              style={{ width: '100%' }}
            />
            {channelOption.showInput && (
              <Input
                value={channelOption.inputValue}
                onChange={channelOption.onInput}
                placeholder="请说明是什么渠道（可不填）"
                style={{ marginTop: 8 }}
              />
            )}
          </div>

          {/* ③ 收件人：必填 + 从客户联系人里选（原来可留空，事后无从查证） */}
          <div>
            {/* 用共用件标必填，不要手写星号：全站必填标记只有 `.required-mark`
                一个来源（手写的星号 CSS 选不中、颜色也不随主题走 —— 这是
                `FormLabel` 存在的理由）。这里原来手写了一个红 `*`，
                `ops/check_form_required_marks.py` 顺手扫出来的。 */}
            <FormLabel required className="send-field-label" style={{ marginBottom: 4 }}>
              发给了谁
            </FormLabel>
            <Select
              value={
                // 三态：没选 → 占位；选了手动填写 → 显示那一项；选了联系人 → 显示联系人
                manualReceiver ? MANUAL_RECEIVER : (sendForm.receiver || undefined)
              }
              onChange={(picked) => {
                const next = String(picked ?? '')
                setSendTouched(true)
                const manual = next === MANUAL_RECEIVER
                setManualReceiver(manual)
                setSendForm({
                  ...sendForm,
                  // 切到「手动填写」时先清空：留着一个联系人姓名会让人以为已经填好了
                  receiver: manual ? '' : next,
                })
              }}
              optionList={[
                ...contactOptions,
                { value: MANUAL_RECEIVER, label: '其他（手动填写）' },
              ]}
              style={{ width: '100%' }}
              placeholder="选这个客户的联系人"
            />
            {manualReceiver && (
              <Input
                value={sendForm.receiver}
                onChange={(value) => {
                  setSendTouched(true)
                  setSendForm({ ...sendForm, receiver: value })
                }}
                placeholder="填姓名或称呼，例如：李经理"
                style={{ marginTop: 8 }}
                validateStatus={sendTouched && !sendForm.receiver.trim() ? 'error' : 'default'}
              />
            )}
            {sendTouched && !sendForm.receiver.trim() && (
              <div className="send-field-error">
                必须填"发给了谁" —— 这条记录是将来对账"到底发出去没有"的依据
              </div>
            )}
            {contactOptions.length === 0 && (
              <div className="send-field-hint">
                暂无联系人，可手动填写姓名
              </div>
            )}
          </div>
        </div>
      </Modal>

      {detailView === 'archive' && <div className="quote-document-content quote-document-archive" role="tabpanel" aria-label="发送与归档">
        <GuardedButton theme="outline" size="small" disabled={pdfBlockedReasons.length > 0}
          blockedReasons={pdfBlockedReasons} onClick={downloadCurrentPdf}>下载报价 PDF</GuardedButton>
        <div className="quote-document-archive-list">
          <div className="qa-col">
            {/* 发过给谁：按整单看 —— V1 发给客户、现在走到 V3，那份发送事实仍要看得见 */}
            <div className="quote-archive-head">
              发送记录
            </div>
            <QuoteSendLogsPanel versionIds={allVersionIds} />
          </div>

          <div className="qa-col">
            {/* 签了什么：合同会钉死"依据的是哪一版"，所以也按整单筛 */}
            <div className="quote-archive-head">
              合同文档
            </div>
            <ContractDocsPanel
              quoteId={quoteId}
              boxed={false}
              empty="当前报价暂无关联合同"
            />
          </div>

          <div className="qa-col qa-col-last">
            {/* 场景10：对客 Excel 报价单——金额取自当前选中版本的快照，
                之后改价或改模板都不会影响已导出的那份 */}
            <div className="quote-archive-head">
              对外单据（对客报价 Excel）
            </div>
            <BizDocPanel
              docType="quote_sheet"
              quoteId={quoteId}
              quoteVersionId={versionId}
              canManage={canManage}
              compact
              compactEmptyText="尚未生成对客报价 Excel，后续价格或模板变更不影响已生成的文件"
            />
          </div>
        </div>
      </div>}
      </div>
    </div>
  )
}


/**
 * 批量录入里「标签 + 控件」的小竖排（2026-11-17 视觉审视 V2-07：输入框一旦有值、
 * placeholder 就消失，用户只能凭数字猜这是数量还是单价）。
 * 标签常驻在控件上方，窄屏换行、横向滚动都不影响「标签跟控件在一起」。
 */
function ItemField({
  label,
  children,
  className,
}: {
  label: string
  children: React.ReactNode
  className?: string
}) {
  return (
    <div className={`qie-field ${className ?? ''}`}>
      <span className="qie-field-label">{label}</span>
      {children}
    </div>
  )
}
