import { formatBeijingTime } from '../../shared/beijing-time'
import { displayName } from '../../shared/display-name'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { useEffect, useId, useRef, useState, type CSSProperties } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ConfirmRequiredModal,
  isConfirmRequired,
  confirmMessageOf,
} from '../../shared/components/ConfirmRequiredModal'
import type { ReactNode } from 'react'
import { Banner, Button, Checkbox, DatePicker, Dropdown, Input, InputNumber, Modal, Popconfirm, Select, Table, Tabs, Tag, TextArea, Toast } from '@douyinfe/semi-ui'
import AllocationAdjustModal from './AllocationAdjustModal'
import OrderJstShipmentsPanel from './OrderJstShipmentsPanel'
import OrderJstWritebackModal from './OrderJstWritebackModal'
import { ApiError } from '../../shared/api/client'
import FormLabel from '../../shared/components/FormLabel'
import { emptyText } from '../../shared/hooks/emptyText'
import GuardedButton from '../../shared/components/GuardedButton'
import { blockedReasons } from '../../shared/components/blocked-hint-reasons'
import type { TagTone } from '../../shared/types'

import {
  cancelOrder,
  restoreOrder,
  cancelOrderShipment,
  changeOrderStatus,
  deleteReceivable,
  createOrderShipment,
  createPayment,
  createReceivable,
  generateReceivables,
  updateReceivable,
  getOrder,
  listOrderItems,
  listOrderMilestones,
  listOrderPayments,
  listOrderReceivables,
  listOrderShipments,
  listOrderStatusHistory,
  orderFinanceSummary,
  refreshStatus,
  confirmScheduleChange,
  cancelScheduleChange,
  createScheduleChange,
  listScheduleChanges,
  previewScheduleChange,
  repurchase,
  recordShipmentFreight,
  rescheduleOrderShipment,
  shipOrderShipment,
  syncErp,
  getErpReadiness,
  updateOrderMilestone,
  updateOrderMilestoneScope,
  type OrderItem,
  type OrderMilestoneRow,
  type OrderStatusRow,
  type Payment,
  type Receivable,
  type ShipmentBatchRow,
  type ShipmentOverview,
  listOrderWritebackJobs,
  retryOrderWritebackJob,
  updateOrderJstLink,
  voidPayment,
} from '../../shared/api/order'
import {
  cancelReturn,
  confirmReturnReceived,
  createReturn,
  deleteReturnRefundAttachment,
  downloadReturnRefundAttachment,
  financeReturn,
  getOrderReturns,
  getReturnable,
  getReturnSettlementPreview,
  hasPendingReturnCreate,
  refundReturn,
  reviseReturnAmount,
  reviewReturn,
  settleReturn,
  updateReturnAmount,
  uploadReturnRefundAttachment,
  voidReturn,
  type ReturnableItem,
  type ReturnCreatePayload,
  type SalesReturn,
} from '../../shared/api/returns'
import { downloadFile, uploadFile, type FileRow } from '../../shared/api/file'
import UserSearchSelect from '../../shared/components/UserSearchSelect'
import { usePermissions } from '../../shared/hooks/permissions'
import { useAuthStore } from '../../shared/store/auth'
import DetailHeader from '../../shared/components/DetailHeader'
import KpiStrip, { type KpiItem } from '../../shared/components/KpiStrip'
import SectionCard from '../../shared/components/SectionCard'
import { IconFile, IconAIEditLevel1 } from '@douyinfe/semi-icons'
import ContractDocsPanel from '../../shared/components/ContractDocsPanel'
import AgentInsight from '../../shared/components/AgentInsight'
import BizDocPanel from '../../shared/components/BizDocPanel'
import { agentRiskAnalysis } from '../../shared/api/agent'
import { otherOption } from '../../shared/components/otherOption'
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'
import { paymentCents, paymentMoney } from '../../shared/payment-allocation'

/** 收款方式。值是中文本身（后端 `payment_method` 是自由文本），
 *  选中「其他」后写的内容可以直接存回该字段。 */
const PAYMENT_METHODS = ['银行转账', '承兑汇票', '现金', '支票', '其他']

/** 交期倒排固定六节点。顺序就是业务顺序，界面不能按对象键顺序碰运气。 */
const SCHEDULE_NODE_DEFS = [
  { key: 'contract', label: '签订合同' },
  { key: 'deposit', label: '付定金' },
  { key: 'pre_sample_sent', label: '样品寄出' },
  { key: 'pre_sample_confirmed', label: '客户确认样品' },
  { key: 'first_shipment', label: '首批发货' },
  { key: 'payment', label: '收款' },
] as const

const ALL_SCHEDULE_NODE_KEYS: readonly string[] = SCHEDULE_NODE_DEFS.map(({ key }) => key)

/** 订单当前适用节点：老订单 plan_offsets 为空 = 六个全选；有子集就只认子集。 */
function scheduleScopeFromOffsets(offsets?: Record<string, number> | null): string[] {
  const configured = offsets ? ALL_SCHEDULE_NODE_KEYS.filter((key) => key in offsets) : []
  return configured.length > 0 ? configured : [...ALL_SCHEDULE_NODE_KEYS]
}

const DEFAULT_PLAN_OFFSETS: Record<string, number> = {
  contract: 30,
  deposit: 28,
  pre_sample_sent: 20,
  pre_sample_confirmed: 15,
  first_shipment: 0,
  payment: -15,
}

/** 把“提前天数”说成人话；负数不是错误，是发货后的节点。 */
function scheduleTimingText(offset: number): string {
  if (!Number.isFinite(offset)) return '天数待填写'
  if (offset > 0) return `发货前 ${offset} 天`
  if (offset < 0) return `发货后 ${Math.abs(offset)} 天`
  return '发货当天'
}

const SCHEDULE_STATE_LABELS = {
  new: '新增',
  change: '调整',
  same: '不变',
  locked: '已发生',
  waiting: '待填写',
} as const
import PaymentVoucherControl from '../common/PaymentVoucherControl'
import PaymentConfirmButton from '../common/PaymentConfirmButton'
import { newRequestKey } from '../../shared/api/requestKey'
import { calendarDay, calendarDayOrToday, shiftCalendarDay } from '../../shared/calendar-day'
import { requiredQuantityText } from '../../shared/number-input'
import ReceivablePlanPicker, { defaultPlanRows, planBlockedReasons } from '../../shared/components/ReceivablePlanPicker'
import EmptyState from '../../shared/components/EmptyState'
import PageLoading from '../../shared/components/PageLoading'

type PaymentAttempt = {
  receivable_plan_id: number
  received_date: string
  received_amount: string
  payment_method: string
  request_key: string
}

function readPaymentAttempt(storageKey: string | null): PaymentAttempt | null {
  if (!storageKey) return null
  try {
    const raw = sessionStorage.getItem(storageKey)
    return raw ? JSON.parse(raw) : null
  } catch {
    return null
  }
}

function clearPaymentAttempt(storageKey: string, requestKey: string) {
  try {
    if (readPaymentAttempt(storageKey)?.request_key === requestKey) {
      sessionStorage.removeItem(storageKey)
    }
  } catch {
    // 保留旧提交仍可安全重试，避免清除失败影响已成功的回款。
  }
}

/** 数量按十进制原文显示，沿用原来不显示尾零的格式。 */
function shipmentQuantity(value: number | string): string {
  return String(value).replace(/(\.\d*?[1-9])0+$|\.0+$/, '$1')
}

function shipmentQuantityUnits(value: string): bigint {
  const [whole, fraction = ''] = value.replace(/^\+/, '').split('.')
  return BigInt(whole || '0') * 1000n + BigInt(fraction.padEnd(3, '0').slice(0, 3))
}

function shipmentDifference(planned: string, actual: string): string {
  const delta = shipmentQuantityUnits(planned) - shipmentQuantityUnits(actual)
  if (delta === 0n) return '与计划一致'
  const units = delta > 0n ? delta : -delta
  const amount = shipmentQuantity(`${units / 1000n}.${String(units % 1000n).padStart(3, '0')}`)
  return delta > 0n ? `少发 ${amount}，可重新排批` : `比计划多发 ${amount}`
}

/**
 * 整单交期结论（§9.8 复审）。
 *
 * 口径（业务 2026-10-07 拍板）：**全部发完**才给「最后一批 vs 交期」的最终结论；
 * 没发完就如实说"未完成 · 还剩几件"，不要把中间状态当结论 ——
 * 原来订购 10、已发 6、剩 4 件又没排新批次时，照样显示"-2 天"。
 */
function ShipmentVerdict({ summary }: { summary?: ShipmentOverview['summary'] }) {
  if (!summary) return null
  const base = summary.last_batch_vs_delivery_basis === 'shipping' ? '建议发货日' : '客户交期'
  const box: CSSProperties = {
    display: 'flex',
    alignItems: 'center',
    gap: 8,
    fontSize: 12,
    color: 'var(--crm-text-2)',
    padding: '8px 10px',
    marginBottom: 10,
    borderRadius: 6,
    background: 'var(--crm-fill-0, rgba(0,0,0,0.03))',
  }

  if (!summary.all_shipped) {
    return (
      <div style={box}>
        <Tag color="orange" style={{ flex: 'none' }}>未完成</Tag>
        <span>
          整单还没发完，还剩 <strong>{shipmentQuantity(summary.remaining_exact ?? summary.remaining)}</strong> 件未发
          {summary.remaining > 0 && summary.pending_batch_count === 0
            ? '（当前也没有待发批次，请先「排发货批次」）'
            : ''}
          。发完才会给出「最后一批 vs 交期」的最终结论。
        </span>
      </div>
    )
  }

  const days = summary.last_batch_vs_delivery_days
  return (
    <div style={box}>
      <Tag color="green" style={{ flex: 'none' }}>已发完</Tag>
      <span>
        {days === null ? (
          '这单没有可比的交期或发货日，算不出偏差。'
        ) : (
          <>
            按{base}
            {summary.suggested_ship_date ? `（${summary.suggested_ship_date}）` : ''}算，最后一批
            {days > 0 ? (
              <strong style={{ color: 'var(--crm-danger, #d45)' }}>晚了 {days} 天</strong>
            ) : days < 0 ? (
              <strong>提前了 {Math.abs(days)} 天</strong>
            ) : (
              <strong>正好准时</strong>
            )}
            。
          </>
        )}
      </span>
    </div>
  )
}

const TABS = [
  { tab: '订单明细', itemKey: 'items' },
  { tab: '跟单节点', itemKey: 'milestones' },
  { tab: '发货批次', itemKey: 'shipments' },
  { tab: '出货记录', itemKey: 'jstShipments' },
  { tab: '退货记录', itemKey: 'returns' },
  { tab: '履约状态', itemKey: 'status' },
  { tab: '应收计划', itemKey: 'receivables' },
  { tab: '回款记录', itemKey: 'payments' },
  // 场景12：下单文件按模板出图，来源报价与本次差异一起落快照
  { tab: '对外单据', itemKey: 'bizdocs' },
]

function scheduleActorLabel(name: string | null, id: number | null) {
  const value = name?.trim()
  if (value && !/^\d+$/.test(value)) return value
  return id ? '未知用户' : '系统'
}

// 跟单里程碑状态（模块⑤）：完成/逾期/待办，逾期由计划日期与当天比较自动判定
const MILESTONE_TONE: Record<string, TagTone> = {
  done: 'green',
  overdue: 'red',
  pending: 'grey',
  skipped: 'grey',
}

const STATUS_TONE: Record<string, TagTone> = {
  pending: 'grey',
  in_production: 'blue',
  shipped: 'cyan',
  delivered: 'violet',
  completed: 'green',
  cancelled: 'grey',
}

const PLAN_TONE: Record<string, TagTone> = {
  pending: 'grey',
  partial: 'orange',
  paid: 'green',
  overdue: 'red',
}

const RETURN_TONE: Record<string, TagTone> = {
  reviewing: 'orange',
  pending: 'orange',
  receiving_pending: 'cyan',
  completed: 'blue',
  finance_returned: 'orange',
  refunded: 'green',
  settled: 'green',
  rejected: 'red',
  cancelled: 'grey',
  voided: 'grey',
}

function formatAttachmentSize(bytes?: number | null) {
  if (bytes === null || bytes === undefined) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(2)} MB`
}

type ShipmentFreightPayer = 'company' | 'customer'
const SHIPMENT_FREIGHT_PAYERS = [
  { label: '客户承担', value: 'customer' },
  { label: '公司承担', value: 'company' },
]

function refundTotalCents(goods: string, adjustment: string): bigint {
  const adjustmentText = adjustment.trim() || '0'
  const signedAdjustment = adjustmentText.startsWith('-')
    ? -paymentCents(adjustmentText.slice(1))
    : paymentCents(adjustmentText)
  return paymentCents(goods) + signedAdjustment
}

function refundTotalText(total: bigint): string {
  return total < 0n ? `-${paymentMoney(-total)}` : paymentMoney(total)
}

function ReturnAmountField({ label, value, valid, onChange, required, signed }: {
  label: string
  value: string
  valid: boolean
  onChange: (value: string) => void
  required?: boolean
  signed?: boolean
}) {
  const id = useId()
  const error = value.trim() && !valid
    ? (signed ? '请输入正数、负数或 0，最多两位小数。' : '请输入大于或等于 0 的金额，最多两位小数。')
    : ''
  return <div>
    <FormLabel required={required}>{label}</FormLabel>
    <Input aria-label={label} inputMode="decimal" value={value} onChange={onChange} suffix="元"
      placeholder={signed ? '留空按 0，可填负数' : required ? '无货款退款填 0' : '留空按 0'}
      validateStatus={error ? 'error' : 'default'} aria-invalid={Boolean(error)}
      aria-describedby={error ? `${id}-error` : undefined} />
    {error && <div id={`${id}-error`} style={{ fontSize: 12, color: 'var(--crm-error)', marginTop: 4 }}>{error}</div>}
  </div>
}

export default function OrderDetailPage() {
  const params = useParams()
  const orderId = Number(params.id)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const currentUser = useAuthStore((state) => state.user)
  const canManage = can('order:manage')
  const canPayment = can('payment:manage')
  const canViewPayment = can('payment:view')
  const canReviewReturn = can('order:assign')
  // 收货确认：业务员或主管；财务也有 order:manage，不能只看 canManage。
  const canConfirmReceipt = canReviewReturn || Boolean(currentUser?.roles?.includes('salesperson'))

  const [activeKey, setActiveKey] = useState('items')
  const orderTabsRef = useRef<HTMLDivElement>(null)
  // 订单详情的几个 tab 都是宽表（回款记录 10 列、跟单节点 8 列）：1024 卡内只有 699，
  // 不做窄屏分档就会顶出横向滚动条、最后一两列整列被切（2026-11-19 实拍）。
  const [viewportWidth, setViewportWidth] = useState(() => (typeof window === 'undefined' ? 1440 : window.innerWidth))
  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setViewportWidth(window.innerWidth)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  const narrowScreen = viewportWidth < 1200
  const [statusVisible, setStatusVisible] = useState(false)
  const [jstLinkVisible, setJstLinkVisible] = useState(false)
  const [jstLinkValue, setJstLinkValue] = useState('')
  const [wbVisible, setWbVisible] = useState(false)
  const wbJobsQuery = useQuery({
    queryKey: ['order-jst-writeback', orderId],
    queryFn: () => listOrderWritebackJobs(orderId),
  })
  const wbJobs = wbJobsQuery.data?.items ?? []
  const wbSuccess = wbJobs.find(j => j.kind === 'create' && j.status === 'success')
  const wbLatest = wbJobs[0]
  const wbRetryMutation = useMutation({
    mutationFn: (jobId: number) => retryOrderWritebackJob(jobId),
    onSuccess: () => {
      Toast.success('已重新入队')
      void queryClient.invalidateQueries({ queryKey: ['order-jst-writeback', orderId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const jstLinkMutation = useMutation({
    mutationFn: () => updateOrderJstLink(orderId, jstLinkValue.trim() || null),
    onSuccess: () => {
      Toast.success('聚水潭接号已保存')
      setJstLinkVisible(false)
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-jst-shipments', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['shipments'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const [targetStatus, setTargetStatus] = useState<string | null>(null)
  const [receiptCorrectionReason, setReceiptCorrectionReason] = useState('')
  const [orderMoreVisible, setOrderMoreVisible] = useState(false)
  //: 取消订单是**不可逆的终态动作**，单独一个确认弹窗把影响讲清楚
  //: （见下面「取消订单」那个 Modal）。
  const [cancelVisible, setCancelVisible] = useState(false)
  //: 「已完成」订单取消属于纠错，后端要求写理由；普通订单选填。
  const [cancelReason, setCancelReason] = useState('')
  const [newReceivable, setNewReceivable] = useState<{ name: string; amount: string; date: Date | null } | null>(null)
  const [generateVisible, setGenerateVisible] = useState(false)
  const [generateRows, setGenerateRows] = useState(defaultPlanRows)
  const [dueEdit, setDueEdit] = useState<{ plan: Receivable; date: Date | null } | null>(null)
  const newDueDay = calendarDay(dueEdit?.date)
  const [paymentTarget, setPaymentTarget] = useState<Receivable | null>(null)
  //: 已确认回款作废（2026-11-25）：普通 Modal，原因必填。
  const [voidTarget, setVoidTarget] = useState<Payment | null>(null)
  const [voidReason, setVoidReason] = useState('')
  //: 销售售后（2026-11-26）。申请 / 主管审核 / 确认收到退货 / 财务退款 / 作废各有独立弹窗，
  //: 状态机不允许一步跳过去，弹窗也只做当前一步。
  const [returnVisible, setReturnVisible] = useState(false)
  const [returnReasonCode, setReturnReasonCode] = useState<'customer_rejected' | 'quality_issue' | 'wrong_item' | 'other'>('customer_rejected')
  const [returnReason, setReturnReason] = useState('')
  const [returnRemark, setReturnRemark] = useState('')
  const [returnDate, setReturnDate] = useState<Date | null>(new Date())
  const [returnQty, setReturnQty] = useState<Record<number, string>>({})
  const [returnGoodsAmount, setReturnGoodsAmount] = useState('')
  const [returnAdjustmentAmount, setReturnAdjustmentAmount] = useState('0')
  const [returnAdjustmentNote, setReturnAdjustmentNote] = useState('')
  const [returnTrackingNo, setReturnTrackingNo] = useState('')
  const [returnApplicationFile, setReturnApplicationFile] = useState<FileRow | null>(null)
  const returnApplicationInputRef = useRef<HTMLInputElement>(null)
  const [reviewTarget, setReviewTarget] = useState<SalesReturn | null>(null)
  const [reviewDecision, setReviewDecision] = useState<'approve' | 'reject'>('approve')
  const [reviewNote, setReviewNote] = useState('')
  const [amountTarget, setAmountTarget] = useState<SalesReturn | null>(null)
  const [amountDraft, setAmountDraft] = useState('')
  const [amountNote, setAmountNote] = useState('')
  const [refundTarget, setRefundTarget] = useState<SalesReturn | null>(null)
  const [refundReference, setRefundReference] = useState('')
  const [settlePaymentMethod, setSettlePaymentMethod] = useState('线下转账')
  const [settleReceivingAccount, setSettleReceivingAccount] = useState('')
  const [settleNote, setSettleNote] = useState('')
  const [receiveTarget, setReceiveTarget] = useState<SalesReturn | null>(null)
  const [receiveNote, setReceiveNote] = useState('')
  const [receiveTrackingNo, setReceiveTrackingNo] = useState('')
  const refundAttachmentInputRef = useRef<HTMLInputElement>(null)
  const [cancelReturnTarget, setCancelReturnTarget] = useState<SalesReturn | null>(null)
  const [cancelReturnReason, setCancelReturnReason] = useState('')
  const [voidReturnTarget, setVoidReturnTarget] = useState<SalesReturn | null>(null)
  const [voidReturnReason, setVoidReturnReason] = useState('')
  //: 财务打回：财务只写原因退回；业务员/主管改金额后再交主管复审。
  const [financeReturnTarget, setFinanceReturnTarget] = useState<SalesReturn | null>(null)
  const [financeReturnReason, setFinanceReturnReason] = useState('')
  const [revisionTarget, setRevisionTarget] = useState<SalesReturn | null>(null)
  const [revisionGoodsAmount, setRevisionGoodsAmount] = useState('')
  const [revisionAdjustmentAmount, setRevisionAdjustmentAmount] = useState('0')
  const [revisionAdjustmentNote, setRevisionAdjustmentNote] = useState('')
  const [revisionNote, setRevisionNote] = useState('')
  //: 「调整回款分配」弹窗要调的那笔回款（第十批）。null = 关着。
  const [allocationPayment, setAllocationPayment] = useState<Payment | null>(null)
  const [paymentForm, setPaymentForm] = useState({ amount: '', date: new Date(), method: '银行转账' })

  // 收款方式的「其他」：选中后多一个输入框写具体方式（不填就保持「其他」）。
  const methodOption = otherOption({
    options: PAYMENT_METHODS,
    value: paymentForm.method,
    onChange: (v) => setPaymentForm({ ...paymentForm, method: v }),
  })
  // 同一标签页内按账号、订单、应收期恢复未确认的提交。
  const paymentStorageKey = (planId: number) => currentUser
    ? `crm-payment-attempt:${currentUser?.id}:${orderId}:${planId}`
    : null
  const [paymentRetryRequired, setPaymentRetryRequired] = useState(false)
  // 跟单里程碑（模块⑤）：编辑弹窗状态
  const [milestoneEdit, setMilestoneEdit] = useState<OrderMilestoneRow | null>(null)
  //: 交期变更弹窗（方案 :105）：提交时先预览受影响面，确认后再生成变更单
  const [scheduleVisible, setScheduleVisible] = useState(false)
  const [scheduleForm, setScheduleForm] = useState({
    new_delivery_date: '', reason: '', delivery_kind: 'shipping' as 'shipping' | 'arrival', transit_days: 0,
    plan_offsets: { ...DEFAULT_PLAN_OFFSETS } as Record<string, number>,
    //: 本单适用的固定节点；空计划的老订单默认全选，保存过子集后按子集渲染。
    included_nodes: [...ALL_SCHEDULE_NODE_KEYS] as string[],
  })
  // 提交给后端的 plan_offsets 只包含已勾选节点：键集合就是本单的适用范围，
  // 不再额外传一个 scope 字段，后端确认计划时把子集写回订单。
  const scheduleRequest = () => ({
    new_delivery_date: scheduleForm.new_delivery_date,
    delivery_kind: scheduleForm.delivery_kind,
    transit_days: scheduleForm.transit_days,
    plan_offsets: Object.fromEntries(
      scheduleForm.included_nodes.map((key) => [key, scheduleForm.plan_offsets[key]]),
    ) as Record<string, number>,
    reason: scheduleForm.reason || null,
  })

  const [schedulePreview, setSchedulePreview] = useState<{
    new_shipment_date: string
    shift_days: number | null
    nodes: { node: string; label: string; before: string | null; after: string | null }[]
    batches: { batch_id: number; batch_no: number; before: string | null; after: string | null }[]
    /** 旧交期没有可换算的发货日时，这几批要人工改计划日（系统不猜） */
    batches_to_confirm?: { batch_id: number; batch_no: number; planned_date: string }[]
  } | null>(null)
  // 预览结果在六行节点下面；点页脚的「提交待确认计划」后如果不滚过去，
  // 用户会觉得“点了没反应”。这里只滚弹窗内部，不动整页。
  const schedulePreviewRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    if (!schedulePreview) return
    const frame = requestAnimationFrame(() => {
      const preview = schedulePreviewRef.current
      const body = preview?.closest('.semi-modal-body')
      if (!preview || !body) return
      // 只滚弹窗正文，不能 scrollIntoView —— 那会把整个页面/遮罩一起推上去，
      // 弹窗标题被顶出屏幕。这里算预览卡相对正文的偏移，直接设 scrollTop。
      const bodyRect = body.getBoundingClientRect()
      const previewRect = preview.getBoundingClientRect()
      body.scrollTo({
        top: body.scrollTop + previewRect.top - bodyRect.top - 8,
        behavior: 'smooth',
      })
    })
    return () => cancelAnimationFrame(frame)
  }, [schedulePreview])
  useEffect(() => {
    if (!scheduleVisible) return
    // 上次看完预览关掉弹窗，正文可能停在底部；重新打开要先回到顶部。
    const frame = requestAnimationFrame(() => {
      const body = schedulePreviewRef.current?.closest('.semi-modal-body')
      body?.scrollTo({ top: 0 })
    })
    return () => cancelAnimationFrame(frame)
  }, [scheduleVisible])
  const [milestoneForm, setMilestoneForm] = useState<{
    skipped: boolean
    skip_reason: string
    planned_date: string | null
    actual_date: string | null
    owner_id: number | null
    evidence: string
    overdue_reason: string
    remark: string
  }>({ skipped: false, skip_reason: '', planned_date: null, actual_date: null, owner_id: null, evidence: '', overdue_reason: '', remark: '' })

  // AI 回款风险分析（API §37 专用接口，需 agent:use）
  const aiMutation = useMutation({
    mutationFn: (id: number) => agentRiskAnalysis({ order_id: id }),
  })
  const aiMatchesOrder = aiMutation.variables === orderId

  const orderQuery = useQuery({
    queryKey: ['order', orderId],
    queryFn: () => getOrder(orderId),
    enabled: Number.isFinite(orderId),
  })
  // 页签标题用订单号，避免多个「订单详情」分不清
  useTabLabel(orderQuery.data?.order_no)
  const itemsQuery = useQuery({
    queryKey: ['order-items', orderId],
    queryFn: () => listOrderItems(orderId),
    enabled: Number.isFinite(orderId),
  })
  // 跟单里程碑（模块⑤）：首次打开自动初始化六个节点
  const milestonesQuery = useQuery({
    queryKey: ['order-milestones', orderId],
    queryFn: () => listOrderMilestones(orderId),
    enabled: Number.isFinite(orderId) && activeKey === 'milestones',
  })
  const statusQuery = useQuery({
    queryKey: ['order-status', orderId],
    queryFn: () => listOrderStatusHistory(orderId),
    enabled: Number.isFinite(orderId) && activeKey === 'status',
  })
  const receivablesQuery = useQuery({
    queryKey: ['order-receivables', orderId],
    queryFn: () => listOrderReceivables(orderId),
    enabled: Number.isFinite(orderId),
  })
  const paymentsQuery = useQuery({
    queryKey: ['order-payments', orderId],
    queryFn: () => listOrderPayments(orderId),
    // 底部「订单全景」要报收款笔数，所以不再只等页签激活
    enabled: Number.isFinite(orderId),
  })
  const summaryQuery = useQuery({
    queryKey: ['order-finance', orderId],
    queryFn: () => orderFinanceSummary(orderId),
    enabled: Number.isFinite(orderId),
  })
  // 发货批次（§3.5/场景13）：计划与实发分开，未发量决定整单能否完成
  const shipmentsQuery = useQuery({
    queryKey: ['order-shipments', orderId],
    queryFn: () => listOrderShipments(orderId),
    // 同上：全景要报发货批次数
    enabled: Number.isFinite(orderId),
  })
  // 销售退货：列表常开（页签角标/操作都要用），可退明细只在页签或弹窗打开时拉
  const returnsQuery = useQuery({
    queryKey: ['order-returns', orderId],
    queryFn: () => getOrderReturns(orderId),
    enabled: Number.isFinite(orderId),
  })
  const returnableQuery = useQuery({
    queryKey: ['order-returnable', orderId],
    queryFn: () => getReturnable(orderId),
    enabled: Number.isFinite(orderId) && (activeKey === 'returns' || returnVisible),
  })

  const settlementPreviewQuery = useQuery({
    queryKey: ['return-settlement-preview', refundTarget?.id],
    queryFn: () => getReturnSettlementPreview(refundTarget!.id),
    enabled: Boolean(refundTarget) && Number(refundTarget?.offset_amount_exact) === 0,
    staleTime: 0,
  })

  const milestonesRefresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['timeline', 'customer'] })
    void queryClient.invalidateQueries({ queryKey: ['order-milestones', orderId] })
  }
  // 交期变更（方案 :105）：入口在「跟单节点」页，确认后才重排
  // 保存节点范围独立于交期预览：没有交期日期时也能先告诉系统“这单不做样品”。
  const saveScopeMutation = useMutation({
    mutationFn: () => updateOrderMilestoneScope(orderId, scheduleForm.included_nodes),
    onSuccess: (data) => {
      Toast.success('节点范围已保存')
      // 后端会把已发生/已跳过节点强制并回范围；表单以后端返回为准，
      // 避免这些历史节点因为一次保存从当前表里被前端自己藏掉。
      setScheduleForm((form) => ({ ...form, included_nodes: data.nodes }))
      setSchedulePreview(null)
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      milestonesRefresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const scheduleChangesQuery = useQuery({
    queryKey: ['order-schedule-changes', orderId],
    queryFn: () => listScheduleChanges(orderId),
    enabled: Number.isFinite(orderId) && activeKey === 'milestones',
  })
  // 节点责任人按需搜索（姓名 / 登录账号），不再只取前 100 个用户：
  // 人员多时，第 101 位以后的人既不进下拉、也反查不到姓名。
  const schedulePreviewMutation = useMutation({
    mutationFn: () => previewScheduleChange(orderId, scheduleRequest()),
    onSuccess: (data) => setSchedulePreview(data),
    onError: (error: Error) => Toast.error(error.message),
  })
  const createScheduleMutation = useMutation({
    mutationFn: () => createScheduleChange(orderId, scheduleRequest()),
    onSuccess: () => {
      Toast.success('已生成交期变更单，确认后才重排计划')
      setScheduleVisible(false)
      setSchedulePreview(null)
      void queryClient.invalidateQueries({ queryKey: ['order-schedule-changes', orderId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  // 一个按钮承担两步：还没有预览时先算影响面，预览出现后再点才真正提交。
  // 放在 mutation 后面是为了拿到最新的 schedulePreview，而不是闭包里初值。
  const submitSchedulePlan = () => {
    if (!schedulePreview) {
      schedulePreviewMutation.mutate()
      return
    }
    createScheduleMutation.mutate()
  }
  const confirmScheduleMutation = useMutation({
    mutationFn: (changeId: number) => confirmScheduleChange(orderId, changeId),
    onSuccess: () => {
      Toast.success('已确认，节点与批次计划日已重排')
      milestonesRefresh()
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-shipments', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-schedule-changes', orderId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const cancelScheduleMutation = useMutation({
    mutationFn: (changeId: number) => cancelScheduleChange(orderId, changeId),
    onSuccess: () => {
      Toast.success('已作废，可以重新发起交期变更')
      void queryClient.invalidateQueries({ queryKey: ['order-schedule-changes', orderId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const milestoneSaveMutation = useMutation({
    mutationFn: () =>
      updateOrderMilestone(orderId, milestoneEdit!.id, {
        skipped: milestoneForm.skipped,
        skip_reason: milestoneForm.skipped ? milestoneForm.skip_reason : undefined,
        planned_date: milestoneForm.planned_date,
        actual_date: milestoneForm.actual_date,
        owner_id: milestoneForm.owner_id,
        evidence: milestoneForm.evidence || null,
        overdue_reason: milestoneForm.overdue_reason || null,
        remark: milestoneForm.remark || null,
      }),
    onSuccess: () => {
      Toast.success('里程碑已更新')
      setMilestoneEdit(null)
      milestonesRefresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const openMilestoneEdit = (row: OrderMilestoneRow) => {
    setMilestoneEdit(row)
    setMilestoneForm({
      skipped: row.status === 'skipped',
      skip_reason: row.skip_reason ?? '',
      planned_date: row.planned_date,
      actual_date: row.actual_date,
      owner_id: row.owner_id ?? null,
      evidence: row.evidence ?? '',
      overdue_reason: row.overdue_reason ?? '',
      remark: row.remark ?? '',
    })
  }

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
    void queryClient.invalidateQueries({ queryKey: ['timeline', 'customer'] })
    void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-receivables', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-payments', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-status', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-finance', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-returns', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-returnable', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['orders'] })
    void queryClient.invalidateQueries({ queryKey: ['receivables'] })
    void queryClient.invalidateQueries({ queryKey: ['payments'] })
  }

  // 提示里的跳转统一走这里：切页签 + 把页签滚到视口内，避免用户自己找入口。
  const jumpToTab = (tab: string) => {
    setActiveKey(tab)
    orderTabsRef.current?.scrollIntoView({ block: 'start' })
    orderTabsRef.current?.focus({ preventScroll: true })
  }

  const statusMutation = useMutation({
    mutationFn: () => changeOrderStatus(
      orderId, targetStatus!, correctingReceipt ? receiptCorrectionReason.trim() : '在订单详情页更新',
    ),
    onSuccess: (result) => {
      // 文案要说清**是什么对象**变了，不能只写"已更新为「已发货」"——
      // 提示是全局浮层，用户切到别的页面它还会挂几秒，没有主语就完全对不上号。
      Toast.success(result.status === 'completed'
        ? `${result.order_no} 已完成，全部回款已由财务确认`
        : `${result.order_no} 的履约状态已更新为「${result.status_label}」`)
      setStatusVisible(false)
      refresh()
    },
  })
  const openStatusEditor = (status: string | null = null) => {
    statusMutation.reset()
    setTargetStatus(status)
    setReceiptCorrectionReason('')
    setStatusVisible(true)
  }

  /**
   * **取消订单**（不可逆的终态动作）。
   *
   * 这里必须走 `cancelOrder`（`POST /orders/{id}/cancel`）而不是把履约状态
   * 改成 `cancelled` —— 两者后果差很远：专用接口会同步处理回款与应收
   * （已有确认回款直接拒绝取消、待确认回款随单驳回、未回清的应收计划置为
   * 已取消以停止催收、未发货批次随单取消）。走"更新履约状态"那条路，
   * 上面这些**一件都不会发生**，会留下"订单已取消但催收照发"的脏账。
   */
  const cancelMutation = useMutation({
    mutationFn: (reason: string) => cancelOrder(orderId, reason || undefined),
    onSuccess: (result) => {
      Toast.success(`${result.order_no} 已取消`)
      setCancelVisible(false)
      setCancelReason('')
      refresh()
      shipmentsRefresh()
      void queryClient.invalidateQueries({ queryKey: ['quote-version'] })
      void queryClient.invalidateQueries({ queryKey: ['order-schedule-changes', orderId] })
    },
    onError: () => {
      void queryClient.invalidateQueries({ queryKey: ['order-payments', orderId] })
    },
  })

  // 恢复已取消订单：不重建、保留原编号与明细；应收与批次需重新生成/重排
  const restoreMutation = useMutation({
    mutationFn: () => restoreOrder(orderId),
    onSuccess: (result) => {
      Toast.success(`${result.order_no} 已恢复`)
      refresh()
      shipmentsRefresh()
      void queryClient.invalidateQueries({ queryKey: ['order-payments', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-schedule-changes', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['quote-version'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // ---- 销售售后：申请（金额构成） → 主管审核 → 业务员/主管确认收货 → 财务自动抵扣/退现 ----
  const createReturnMutation = useMutation({
    mutationFn: (payload: ReturnCreatePayload | null) => createReturn(orderId, payload),
    onSuccess: (row, payload) => {
      Toast.success(payload === null || row.status !== 'reviewing'
        ? `已核对售后单 ${row.return_no}（${row.status_label}）`
        : `售后单 ${row.return_no} 已提交，退款总额 ${formatMoney(row.total_amount_exact, row.currency)}，等主管审核`)
      setReturnVisible(false)
      setReturnQty({})
      setReturnGoodsAmount('')
      setReturnAdjustmentAmount('0')
      setReturnAdjustmentNote('')
      setReturnTrackingNo('')
      setReturnApplicationFile(null)
      setReturnReason('')
      setReturnRemark('')
      refresh()
    },
    onError: (error) => {
      Toast.error(error.message)
      void returnsQuery.refetch()
      if (returnableQuery.isEnabled) void returnableQuery.refetch()
    },
  })
  const uploadReturnApplicationMutation = useMutation({
    mutationFn: (file: File) =>
      uploadFile(file, {
        businessType: 'order',
        businessId: orderId,
        category: 'return_application',
      }),
    onSuccess: (file) => setReturnApplicationFile(file),
    onError: (error: Error) => Toast.error(error.message || '退款登记表上传失败'),
  })
  const cancelReturnMutation = useMutation({
    mutationFn: (payload: { id: number; reason: string }) => cancelReturn(payload.id, payload.reason),
    onSuccess: (row) => {
      Toast.success(`退货单 ${row.return_no} 已取消`)
      setCancelReturnTarget(null)
      setCancelReturnReason('')
      refresh()
    },
  })
  const reviewReturnMutation = useMutation({
    mutationFn: (payload: { id: number; decision: 'approve' | 'reject'; note?: string }) =>
      reviewReturn(payload.id, payload.decision, payload.note),
    onSuccess: (row) => {
      Toast.success(
        row.status === 'receiving_pending'
          ? `售后单 ${row.return_no} 已通过审核，待确认收到退货`
          : row.status === 'completed'
            ? `售后单 ${row.return_no} 已通过复审，货已收到，待财务退款`
            : row.status === 'pending'
              ? `售后单 ${row.return_no} 已通过审核，等填退货总额`
              : `售后单 ${row.return_no} 已驳回，可退数量已释放`,
      )
      setReviewTarget(null)
      setReviewNote('')
      refresh()
    },
  })
  const confirmReceiveMutation = useMutation({
    mutationFn: (payload: { id: number; note?: string; trackingNo?: string }) =>
      confirmReturnReceived(payload.id, {
        note: payload.note,
        tracking_no: payload.trackingNo,
      }),
    onSuccess: (row) => {
      Toast.success(`售后单 ${row.return_no} 已确认收到退货，待财务退款`)
      setReceiveTarget(null)
      setReceiveNote('')
      setReceiveTrackingNo('')
      refresh()
    },
  })
  const updateReturnAmountMutation = useMutation({
    mutationFn: (payload: { id: number; amount: number; note?: string }) =>
      updateReturnAmount(payload.id, payload.amount, payload.note),
    onSuccess: (row) => {
      Toast.success(
        `退货单 ${row.return_no} 退货总额已更新为 ${formatMoney(row.total_amount_exact, row.currency)}`,
      )
      setAmountTarget(null)
      setAmountDraft('')
      setAmountNote('')
      refresh()
    },
  })
  const financeReturnMutation = useMutation({
    mutationFn: (payload: { id: number; reason: string }) => financeReturn(payload.id, payload.reason),
    onSuccess: (row) => {
      Toast.success(`售后单 ${row.return_no} 已退回修改，等待业务员或主管调整`)
      setFinanceReturnTarget(null)
      setFinanceReturnReason('')
      refresh()
    },
  })
  const reviseReturnAmountMutation = useMutation({
    mutationFn: (payload: {
      id: number
      goods: string
      adjustment: string
      adjustmentNote?: string
      note?: string
    }) => reviseReturnAmount(payload.id, {
      goods_refund_amount: payload.goods,
      adjustment_amount: payload.adjustment,
      adjustment_note: payload.adjustmentNote,
      note: payload.note,
    }),
    onSuccess: (row) => {
      Toast.success(`售后单 ${row.return_no} 已修改为 ${formatMoney(row.total_amount_exact, row.currency)}，待主管复审`)
      setRevisionTarget(null)
      setRevisionGoodsAmount('')
      setRevisionAdjustmentAmount('0')
      setRevisionAdjustmentNote('')
      setRevisionNote('')
      refresh()
    },
  })
  const refundReturnMutation = useMutation({
    mutationFn: (payload: { id: number; reference: string }) => refundReturn(payload.id, payload.reference),
    onSuccess: (row) => {
      Toast.success(`退货单 ${row.return_no} 已登记退款`)
      setRefundTarget(null)
      setRefundReference('')
      refresh()
    },
  })
  const settleReturnMutation = useMutation({
    mutationFn: (payload: {
      id: number
      reference?: string
      paymentMethod?: string
      receivingAccount?: string
      note?: string
      expectedOffset: string
      expectedCash: string
    }) =>
      settleReturn(payload.id, {
        expected_offset: payload.expectedOffset,
        expected_cash: payload.expectedCash,
        refund_reference: payload.reference,
        payment_method: payload.paymentMethod,
        receiving_account: payload.receivingAccount,
        note: payload.note,
      }),
    onSuccess: (row) => {
      const offset = Number(row.offset_amount_exact)
      const cash = Number(row.refund_amount_exact)
      const extra = offset > 0
        ? `，自动抵扣客户未付款 ${formatMoney(offset, row.currency)}`
        : ''
      const tail = cash > 0
        ? `，现金退还 ${formatMoney(cash, row.currency)}`
        : '，无现金退还'
      Toast.success(`售后单 ${row.return_no} 已确认退款${extra}${tail}`)
      setRefundTarget(null)
      setRefundReference('')
      setSettlePaymentMethod('线下转账')
      setSettleReceivingAccount('')
      setSettleNote('')
      refresh()
    },
    onError: () => void settlementPreviewQuery.refetch(),
  })
  const uploadRefundAttachmentMutation = useMutation({
    mutationFn: (payload: { id: number; file: File }) =>
      uploadReturnRefundAttachment(payload.id, payload.file),
    onSuccess: (row) => {
      Toast.success('退款附件已上传')
      setRefundTarget(row)
      refresh()
    },
    onError: (error: Error) => {
      Toast.error(error.message || '退款附件上传失败')
    },
  })
  const deleteRefundAttachmentMutation = useMutation({
    mutationFn: (id: number) => deleteReturnRefundAttachment(id),
    onSuccess: (row) => {
      Toast.success('退款附件已删除')
      setRefundTarget(row)
      refresh()
    },
    onError: (error: Error) => {
      Toast.error(error.message || '退款附件删除失败')
    },
  })
  const voidReturnMutation = useMutation({
    mutationFn: (payload: { id: number; reason: string }) => voidReturn(payload.id, payload.reason),
    onSuccess: (row) => {
      const restoredOldOffset = Number(row.offset_amount_exact) > 0
      Toast.success(
        restoredOldOffset
          ? `退货单 ${row.return_no} 已作废，原抵扣的客户未付款已恢复`
          : `退货单 ${row.return_no} 已作废，可退数量已释放`,
      )
      setVoidReturnTarget(null)
      setVoidReturnReason('')
      refresh()
    },
  })

  const generateMutation = useMutation({
    mutationFn: async () => {
      const dueOf = (row: { due: Date | null }) => calendarDayOrToday(row.due)
      // **整份计划一次提交**（第九批问题 ⑥）。
      //
      // 从前是"先 POST 生成（后端只有前两期的名称/日期槽位）→ 再逐条 PATCH
      // 补第 3 期起"。中途任何一条被拒，就会留下**占位名 + 第一期日期**的
      // 半成品，而重试又撞"该订单已有应收计划，请先删除再重新生成" ——
      // 用户卡在中间没有出路。
      //
      // 现在 `POST /receivables/generate` 支持按期的 `names` / `due_dates`
      // （长度与 ratios 对齐），由后端在**同一个事务**里校验并落库：
      // 要么整份成功，要么整份回滚，不会留下半成品。
      const created = await generateReceivables(orderId, {
        ratios: generateRows.map((row) => (row.percent ?? 0) / 100),
        first_due_date: dueOf(generateRows[0]),
        names: generateRows.map((row, index) => row.name.trim() || `第 ${index + 1} 期`),
        due_dates: generateRows.map((row) => dueOf(row)),
      })
      return { count: created.length }
    },
    onSuccess: ({ count }) => {
      Toast.success(`已生成 ${count} 期应收计划。客户实际打款后，在对应期登记回款。`)
      setGenerateVisible(false)
      refresh()
      milestonesRefresh()
    },
    onError: () => {
      void queryClient.invalidateQueries({ queryKey: ['order-receivables', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-finance', orderId] })
      milestonesRefresh()
    },
  })

  const addReceivableMutation = useMutation({
    mutationFn: (payload: { plan_name: string; due_date: string; amount: string }) => createReceivable(orderId, payload),
    onSuccess: () => {
      setNewReceivable(null)
      Toast.success('已新增应收期')
      refresh()
      milestonesRefresh()
    },
  })

  const dueMutation = useMutation({
    mutationFn: ({ planId, day }: { planId: number; day: string }) =>
      updateReceivable(planId, { due_date: day }),
    onSuccess: () => {
      setDueEdit(null)
      Toast.success('应收到期日已更新')
      refresh()
      milestonesRefresh()
    },
  })

  const paymentMutation = useMutation({
    mutationFn: ({ payload }: { storageKey: string; payload: PaymentAttempt; retry: boolean }) => createPayment(payload),
    onSuccess: (payment, { storageKey, payload }) => {
      clearPaymentAttempt(storageKey, payload.request_key)
      setPaymentRetryRequired(false)
      Toast.success(payment.status === 'pending' ? '回款已登记，待财务确认。可在「回款记录」跟进。' : '可在「回款记录」查看这笔款项的最新状态。')
      setPaymentTarget(null)
      setActiveKey('payments')
      setPaymentForm({ amount: '', date: new Date(), method: '银行转账' })
      refresh()
    },
    onError: (error: Error, { storageKey, payload, retry }) => {
      // 明确的参数拒绝可以修改后再提交。超时、在处理中或未知结果时保留原单。
      if (error instanceof ApiError && (
        error.status === 400 || error.status === 422 ||
        (!retry && [401, 403, 404].includes(error.status ?? 0))
      )) {
        clearPaymentAttempt(storageKey, payload.request_key)
        setPaymentRetryRequired(false)
        Toast.error(error.message)
      } else {
        setPaymentRetryRequired(true)
        Toast.warning('暂未确认这笔回款是否登记成功。请重试本次登记。')
      }
    },
  })


  // 作废已确认回款（2026-11-25 主人拍板 A 方案）：钱确实到过账，记录/分配/凭证
  // 全留；只是不再计入已收。作废后订单若已无已确认回款，就可以走取消。
  const voidMutation = useMutation({
    mutationFn: ({ id, reason }: { id: number; reason: string }) => voidPayment(id, reason),
    onSuccess: (payment) => {
      Toast.success(
        `${formatMoney(payment.received_amount_exact ?? payment.received_amount, payment.currency ?? 'CNY')} 的回款已作废，已收金额与应收期状态已回退。`,
      )
      setVoidTarget(null)
      setVoidReason('')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 删应收节点（2026-10-13）：解开"自动生成的全款删不掉 → 生成按钮不出现 → 分期进不去"。
  // 后端带锁、并拦"已有回款记录"的节点；前端把这类节点的入口先藏起来（点了必然失败的东西不该给）。
  const deleteReceivableMutation = useMutation({
    mutationFn: (id: number) => deleteReceivable(id),
    onSuccess: () => {
      Toast.success('应收节点已删除；跟单节点会按剩余应收自动同步')
      refresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // ---- 发货批次（§3.5/场景13）----
  const [createShipmentVisible, setCreateShipmentVisible] = useState(false)
  const [shipmentPlanDate, setShipmentPlanDate] = useState<string | null>(null)
  const [plannedQtys, setPlannedQtys] = useState<Record<number, string>>({})
  const plannedShipmentRows = (shipmentsQuery.data?.items ?? []).flatMap((item) => {
    const raw = plannedQtys[item.order_item_id]?.trim()
    if (!raw) return []
    try {
      return [{ order_item_id: item.order_item_id, planned_qty: requiredQuantityText(raw), error: '' }]
    } catch (error) {
      return [{ order_item_id: item.order_item_id, planned_qty: raw, error: (error as Error).message }]
    }
  })
  const invalidPlannedRow = plannedShipmentRows.find((row) => row.error)
  const [shipTarget, setShipTarget] = useState<ShipmentBatchRow | null>(null)
  // 改「计划中」批次的计划发货日（交期变更后人工校准）
  const [rescheduleTarget, setRescheduleTarget] = useState<ShipmentBatchRow | null>(null)
  const [rescheduleForm, setRescheduleForm] = useState<{ date: string | null; reason: string }>({
    date: null,
    reason: '',
  })
  const [shipForm, setShipForm] = useState<{ date: string | null; company: string; tracking: string; freightPayer: ShipmentFreightPayer | null; freightAmount: string; quantities: Record<number, string> }>({
    date: null,
    company: '',
    tracking: '',
    freightPayer: null, freightAmount: '',
    quantities: {},
  })
  const [freightTarget, setFreightTarget] = useState<ShipmentBatchRow | null>(null)
  const [freightInput, setFreightInput] = useState('')
  const [selectedFreightPayer, setFreightPayer] = useState<ShipmentFreightPayer | null>(null)
  const orderFreightPayer = orderQuery.data?.freight_payer
  const orderFreightPayerLabel = SHIPMENT_FREIGHT_PAYERS.find(({ value }) => value === orderFreightPayer)?.label
  const freightPayer = orderFreightPayer ?? selectedFreightPayer
  const freightAmount = freightInput.trim()
  const freightAmountPattern = /^\d{1,14}(?:\.\d{1,2})?$/
  const freightInputInvalid = freightAmount !== '' && !freightAmountPattern.test(freightAmount)
  const shipFreightAmount = shipForm.freightAmount.trim()
  const shipFreightPayer = orderFreightPayer ?? shipForm.freightPayer
  const shipFreightInvalid = (Boolean(shipFreightAmount) || (!orderFreightPayer && Boolean(shipFreightPayer)))
    && !freightAmountPattern.test(shipFreightAmount)
  const actualShipmentRows = (shipTarget?.items ?? []).map((item) => {
    const planned = shipmentQuantity(item.planned_qty_exact ?? item.planned_qty)
    const raw = shipForm.quantities[item.order_item_id] ?? ''
    try {
      const quantity = requiredQuantityText(raw, '实发数量', true)
      return { item, planned, raw, quantity, difference: shipmentDifference(planned, quantity), error: '' }
    } catch (error) {
      return { item, planned, raw, quantity: '', difference: '', error: (error as Error).message }
    }
  })
  const openShipment = (batch: ShipmentBatchRow) => {
    const quantities = Object.fromEntries(batch.items.map((item) => [
      item.order_item_id,
      shipmentQuantity(item.planned_qty_exact ?? item.planned_qty),
    ]))
    setShipForm({ date: calendarDay(new Date()), company: '', tracking: '', freightPayer: null, freightAmount: '', quantities })
    setShipTarget(batch)
  }
  const closeShipment = () => {
    setShipTarget(null)
    setShipForm({ date: null, company: '', tracking: '', freightPayer: null, freightAmount: '', quantities: {} })
  }

  const shipmentsRefresh = () => {
    milestonesRefresh()
    void queryClient.invalidateQueries({ queryKey: ['order-shipments', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
    void queryClient.invalidateQueries({ queryKey: ['order-status', orderId] })
  }
  const createShipmentMutation = useMutation({
    mutationFn: () => {
      if (invalidPlannedRow) throw new Error('请先改正标红的发货数量')
      if (!plannedShipmentRows.length) throw new Error('请至少填写一项本批发货数量')
      return createOrderShipment(orderId, {
        planned_date: shipmentPlanDate,
        items: plannedShipmentRows.map(({ order_item_id, planned_qty }) => ({ order_item_id, planned_qty })),
      })
    },
    onSuccess: () => {
      Toast.success('发货批次已排')
      setCreateShipmentVisible(false)
      setPlannedQtys({})
      setShipmentPlanDate(null)
    },
    onError: (error: Error) => Toast.error(error.message),
    onSettled: shipmentsRefresh,
  })
  const shipShipmentMutation = useMutation({
    mutationFn: (batchId: number) => {
      if (actualShipmentRows.some((row) => row.error)) throw new Error('请先改正标红的实发数量')
      if (!actualShipmentRows.some((row) => shipmentQuantityUnits(row.quantity) > 0n)) {
        throw new Error('本批至少要有一项实际发出')
      }
      return shipOrderShipment(orderId, batchId, {
        actual_ship_date: shipForm.date,
        logistics_company: shipForm.company || null,
        tracking_no: shipForm.tracking || null,
        company_freight_amount: shipFreightPayer === 'company' ? shipFreightAmount || null : null,
        customer_freight_amount: shipFreightPayer === 'customer' ? shipFreightAmount || null : null,
        items: actualShipmentRows.map(({ item, quantity }) => ({
          order_item_id: item.order_item_id,
          shipped_qty: quantity,
        })),
      })
    },
    onSuccess: (result) => {
      Toast.success(
        result.summary.all_shipped
          ? '已全部发完，财务确认全部回款后即可完成订单'
          : `已登记发货，剩余未发 ${shipmentQuantity(result.summary.remaining_exact ?? result.summary.remaining)}`,
      )
      closeShipment()
      shipmentsRefresh()
      void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
      void queryClient.invalidateQueries({ queryKey: ['dashboard-freight-details'] })
      void queryClient.invalidateQueries({ queryKey: ['analytics-freight-details'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const cancelShipmentMutation = useMutation({
    mutationFn: (batchId: number) => cancelOrderShipment(orderId, batchId),
    onSuccess: () => {
      Toast.success('批次已取消，计划数量可以重新安排')
      shipmentsRefresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const recordFreightMutation = useMutation({
    mutationFn: ({ batchId, payer, amount }: { batchId: number; payer: ShipmentFreightPayer; amount: string }) =>
      recordShipmentFreight(orderId, batchId, payer, amount),
    onSuccess: () => {
      Toast.success('运费已登记')
      setFreightTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-shipments', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
      void queryClient.invalidateQueries({ queryKey: ['dashboard-freight-details'] })
      void queryClient.invalidateQueries({ queryKey: ['analytics-freight-details'] })
    },
    onError: (error: Error) => {
      if (error instanceof ApiError && error.status === 409) {
        setFreightTarget(null)
        void queryClient.invalidateQueries({ queryKey: ['order-shipments', orderId] })
        void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
        void queryClient.invalidateQueries({ queryKey: ['dashboard-freight-details'] })
      }
      Toast.error(error.message)
    },
  })
  const rescheduleShipmentMutation = useMutation({
    mutationFn: () => {
      if (!rescheduleTarget) throw new Error('请选择要调整的批次')
      if (!rescheduleForm.date) throw new Error('请选择新的计划发货日')
      const reason = rescheduleForm.reason.trim()
      if (!reason) throw new Error('请填写调整原因')
      return rescheduleOrderShipment(orderId, rescheduleTarget.id, {
        planned_date: rescheduleForm.date,
        reason,
      })
    },
    onSuccess: (result) => {
      Toast.success(
        `第 ${result.batch_no} 批计划发货日已改为 ${result.planned_date}`,
      )
      setRescheduleTarget(null)
      setRescheduleForm({ date: null, reason: '' })
      shipmentsRefresh()
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  // 推送 ERP/MES 是**写外部系统**的动作（配置齐全时真的在对方系统建单，
  // 本系统撤回不了）。后端不带 confirm 返回 42206 + 订单号/客户/金额说明，
  // 这里弹出来，用户确认后带 confirm 重发。
  const [erpGate, setErpGate] = useState('')

  const syncMutation = useMutation({
    mutationFn: (confirm: boolean) => syncErp(orderId, confirm),
    onSuccess: (data) => {
      // already_synced 是幂等命中：订单早就推过了，不是失败
      if (data.already_synced) {
        Toast.info(data.message ?? '该订单已推送过，未重复建单')
      } else {
        Toast.success(data.message ?? '已推送到 ERP/MES')
      }
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
    },
    onError: (error: Error) => {
      if (isConfirmRequired(error)) setErpGate(confirmMessageOf(error))
      else Toast.error(error.message)
    },
  })

  const statusSyncMutation = useMutation({
    mutationFn: () => refreshStatus(orderId),    onSuccess: (data) => {
      if (data.changed) {
        Toast.success(`履约状态已更新为「${data.status_label}」`)
      } else {
        Toast.info(
          data.raw_status
            ? `状态没有变化（对方回传：${data.raw_status}）`
            : '状态没有变化',
        )
      }
      void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['order-status-history', orderId] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const repurchaseMutation = useMutation({
    mutationFn: () => repurchase(orderId),
    onSuccess: (data) => {
      Toast.success('已生成复购商机')
      navigate(`/opportunities/${data.opportunity_id}`)
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  const order = orderQuery.data
  const erpReadiness = useQuery({
    queryKey: ['erp-readiness'],
    queryFn: getErpReadiness,
    enabled: canManage && Boolean(order),
    staleTime: 30_000,
  })
  const erpUnavailable = erpReadiness.data?.configured === false
  const erpUnavailableHint = '当前还未接入 ERP/MES。请联系管理员确认接入状态。'

  // 节点范围是否被改过：保存按钮只在有变化时可用；已发生节点由后端强制保留。
  const orderScopeKeys = scheduleScopeFromOffsets(order?.plan_offsets)
  const scheduleScopeDirty =
    orderScopeKeys.length !== scheduleForm.included_nodes.length
    || orderScopeKeys.some((key) => !scheduleForm.included_nodes.includes(key))

  // 同步失败前先说明缺接入还是缺单号，按钮使用同一个判据。
  const statusSyncReasons = erpUnavailable
    ? [erpUnavailableHint]
    : order?.erp_order_id
    ? []
    : ['要先有 ERP/MES 单号：点「推送 ERP/MES」等对方回单号']

  /**
   * 「交期与跟单计划」里「提交待确认计划」的受阻原因。
   *
   * 与「从来源建立订单草稿」完全同型：7 个数字框（运输天数 + 6 个节点提前天数）
   * 只要有一个被清空就变成 NaN → 按钮直接灰掉，而**不说是哪一个**；客户要求日期
   * 取自订单的计划交期，那是个可空列 —— 历史订单没排过期，弹窗一打开按钮就是灰的，
   * 而按钮在 720px 弹窗的页脚、出问题的字段在正文里，视线根本扫不到。
   * 所以这里逐项点名，写完贴在页脚正上方。
   */
  // 历史变更单里可能存着旧节点名，展示时优先用当前节点表，避免新旧文案混用。
  const scheduleNodeLabel = (key: string, fallback?: string) =>
    SCHEDULE_NODE_DEFS.find((node) => node.key === key)?.label ?? fallback ?? key

  const planOffsetLabels: Record<string, string> = { contract: '签订合同', deposit: '付定金', pre_sample_sent: '样品寄出', pre_sample_confirmed: '客户确认样品', first_shipment: '首批发货', payment: '收款' }
  const selectedOffsetEntries = scheduleForm.included_nodes.map((key) => [key, scheduleForm.plan_offsets[key]] as const)
  const scheduleBlocked = [
    { ok: Boolean(scheduleForm.new_delivery_date), reason: '请先填「客户要求日期」，这是倒排已勾选节点的基准。' },
    { ok: scheduleForm.delivery_kind !== 'arrival' || Number.isFinite(scheduleForm.transit_days), reason: '请填「预计运输天数」（客户要求的是到货日，必须知道路上几天）。' },
    { ok: selectedOffsetEntries.every(([, v]) => Number.isFinite(v)), reason: '下面这些「提前天数」不能空着：' + selectedOffsetEntries.filter(([, v]) => !Number.isFinite(v)).map(([key]) => planOffsetLabels[key] ?? key).join('、') + '（可以填 0，但不能空）。' },
  ]
  const scheduleBlockedReasons = blockedReasons(scheduleBlocked)
  // 不再要求用户先点一个独立的「预览受影响面」：点「提交待确认计划」时
  // 第一次只做预览，预览出现后同一个按钮变成「确认提交」，第二次才落库。
  // 这样按钮只有一个，且不会跳过影响面直接提交。
  const scheduleFooterHint = schedulePreview
    ? '预览已生成，确认影响面后点「确认提交」'
    : '提交前会先预览受影响的节点'

  // 交期倒排的“实时算账”视图：只显示本单勾选的节点，每个数字旁边直接出日期。
  // 这样用户不用先点预览、再对照一张只有“受影响节点”的表格去猜 36 天是什么。
  const scheduleBaseDate = scheduleForm.new_delivery_date
    ? scheduleForm.delivery_kind === 'arrival'
      ? (Number.isFinite(scheduleForm.transit_days)
        ? shiftCalendarDay(scheduleForm.new_delivery_date, -scheduleForm.transit_days)
        : null)
      : scheduleForm.new_delivery_date
    : null
  const milestoneByNode = new Map((milestonesQuery.data ?? []).map((row) => [row.node, row]))
  const previewNodeByNode = new Map((schedulePreview?.nodes ?? []).map((row) => [row.node, row]))
  const scheduleRows = SCHEDULE_NODE_DEFS.filter(
    ({ key }) => key === 'first_shipment' || scheduleForm.included_nodes.includes(key),
  ).map(({ key, label }) => {
    const existing = milestoneByNode.get(key)
    const current = existing?.planned_date ?? null
    const offset = scheduleForm.plan_offsets[key]
    const computed = Number.isFinite(offset) && scheduleBaseDate
      ? shiftCalendarDay(scheduleBaseDate, -offset)
      : null
    // 预览结果优先；还没预览时按当前参数实时算，用户改天数就能立刻看到日期。
    const after = previewNodeByNode.get(key)?.after ?? computed
    const actual = existing?.actual_date ?? null
    const skipped = existing?.status === 'skipped'
    const locked = Boolean(actual) || skipped
    const state: 'new' | 'change' | 'same' | 'locked' | 'waiting' = locked
      ? 'locked'
      : !scheduleBaseDate || !Number.isFinite(offset)
        ? 'waiting'
        : !current
          ? 'new'
          : after === current
            ? 'same'
            : 'change'
    return {
      key,
      label,
      offset,
      current,
      actual,
      skipped,
      after: locked ? current : after,
      locked,
      state,
    }
  })
  const hasExistingPlan = scheduleRows.some((row) => Boolean(row.current))
  const scheduleChangedCount = schedulePreview
    ? schedulePreview.nodes.length
    : scheduleRows.filter((row) => row.state === 'new' || row.state === 'change').length
  const extraPreviewNodes = (schedulePreview?.nodes ?? []).filter(
    (node) => !scheduleRows.some((row) => row.key === node.node),
  )
  const shiftCopy = !schedulePreview
    ? null
    : schedulePreview.shift_days == null
      ? '原交期没有可换算的发货日，相关批次需要人工改计划日。'
      : schedulePreview.shift_days === 0
        ? '客户交期没有变化，本次只调整节点提前天数。'
        : `客户交期整体${schedulePreview.shift_days > 0 ? '顺延' : '提前'} ${Math.abs(schedulePreview.shift_days)} 天。`

  if (orderQuery.isLoading) return <PageLoading />
  if (!order) {
    const status = orderQuery.error instanceof ApiError ? orderQuery.error.status : undefined
    const unavailable = status === 403 || status === 404
    return (
      <div className="page-container">
        <EmptyState
          title={unavailable ? '订单不存在或无权查看' : '订单加载失败'}
          hint={unavailable ? '请返回订单列表重新选择。' : '请重试加载这张订单。'}
        />
        <div style={{ display: 'flex', justifyContent: 'center', gap: 8, paddingBottom: 24 }}>
          {!unavailable && (
            <Button type="primary" theme="solid" loading={orderQuery.isFetching} onClick={() => void orderQuery.refetch()}>重试</Button>
          )}
          <Button type="primary" theme={unavailable ? 'solid' : 'borderless'} onClick={() => navigate('/orders')}>返回订单列表</Button>
        </div>
      </div>
    )
  }

  const summary = summaryQuery.data
  const receivables = receivablesQuery.data
  const payments = paymentsQuery.data
  const pendingPayments = payments?.filter((payment) => payment.status === 'pending').length ?? 0
  const confirmedPayments = payments?.filter((payment) => payment.status === 'confirmed').length ?? 0
  const cancellationBlocked = confirmedPayments > 0
    ? `有 ${confirmedPayments} 笔已确认回款。请财务先在「回款记录」作废，再回来取消订单。`
    : ''
  //: 已完成订单回退为已取消，后端要求必须留理由（进状态变更留痕）。
  const cancelReasonRequired = order.status === 'completed'
  const cancelReasonMissing = cancelReasonRequired && cancelReason.trim().length < 2
  const cancelPlanCount = receivables?.filter((plan) => !['paid', 'cancelled'].includes(plan.status)).length
  const orderCancelled = order.status === 'cancelled'
  const unreceivedAmount = order.unreceived_amount_exact ?? order.unreceived_amount
  const registrationExcess = (() => {
    try {
      const outstanding = unreceivedAmount.toString().startsWith('-') ? 0n : paymentCents(unreceivedAmount)
      const amount = paymentCents(paymentForm.amount)
      return amount > outstanding ? paymentMoney(amount - outstanding) : null
    } catch {
      return null
    }
  })()
  const hasUnreceived = Number(unreceivedAmount) > 0
  const waitingForPayment = `待收款 ${formatMoney(unreceivedAmount, order.currency)}`
  const canRegisterPayment = canManage || canPayment
  const receivableTotal = order.total_amount_exact ?? order.total_amount
  const generateBlocked = planBlockedReasons('installments', generateRows, receivableTotal)
  const generationError = generateMutation.error
  const generationRejected = generationError instanceof ApiError
    && (generationError.status === 400 || generationError.status === 422)
  const generationUnconfirmed = generationError?.message.startsWith('暂未确认这次保存的结果。')
  const hasReceivablePlan = Boolean(receivables?.length)
  const canGenerateReceivables = canPayment && !orderCancelled && receivablesQuery.isSuccess && !receivables?.length
  const unplannedReceivableCents = (() => {
    try {
      return paymentCents(receivableTotal) - (receivables ?? []).reduce(
        (total, plan) => plan.status === 'cancelled' ? total : total + paymentCents(plan.amount_exact ?? plan.amount), 0n,
      )
    } catch {
      return 0n
    }
  })()
  const canAddReceivable = canPayment && !orderCancelled && receivablesQuery.isSuccess
    && Boolean(receivables?.length) && unplannedReceivableCents > 0n
  const newReceivableDay = calendarDay(newReceivable?.date)
  const newReceivableAmount = newReceivable?.amount.trim() ?? ''
  const validNewReceivableAmount = /^\d+(?:\.\d{1,2})?$/.test(newReceivableAmount)
    && paymentCents(newReceivableAmount) > 0n && paymentCents(newReceivableAmount) <= unplannedReceivableCents
  const hasOpenReceivables = receivables?.some((plan) => !['paid', 'cancelled'].includes(plan.status))
  const showPaymentRetry = !orderCancelled && canRegisterPayment && pendingPayments === 0 &&
    payments?.some((payment) => payment.status === 'rejected' && receivables?.some((plan) =>
      plan.id === payment.receivable_plan_id && !['paid', 'cancelled'].includes(plan.status)))
  const shipment = shipmentsQuery.data
  const returns = returnsQuery.data ?? []
  const returnable = returnableQuery.data
  // 退货只按订单明细（产品/规格）汇总，前端不再拆发货批次，也不让业务员看批次。
  const returnableRows: ReturnableItem[] = returnable?.items ?? []
  const returnReviewingCount = returns.filter((row) => row.status === 'reviewing').length
  const returnPendingCount = returns.filter((row) => row.status === 'pending').length
  const returnReceivingPendingCount = returns.filter((row) => row.status === 'receiving_pending').length
  const returnRefundPendingCount = returns.filter((row) => row.status === 'completed').length
  const returnFinanceReturnedCount = returns.filter((row) => row.status === 'finance_returned').length
  const returnRequestedItems = returnableRows.flatMap((row) => {
    const qty = Number(returnQty[row.order_item_id] || 0)
    if (!Number.isFinite(qty) || qty <= 0) return []
    return [{ order_item_id: row.order_item_id, quantity: Number(qty.toFixed(3)) }]
  })
  // 登记参考金额：只用来提示业务员“按单价大概是多少”，最终退货总额以上方手填为准。
  const returnReferenceTotal = returnableRows.reduce((sum, row) => {
    const qty = Number(returnQty[row.order_item_id] || 0)
    const unit = Number(row.unit_price_exact ?? row.unit_price ?? 0)
    if (!Number.isFinite(qty) || qty <= 0 || !Number.isFinite(unit)) return sum
    return sum + qty * unit
  }, 0)
  const overReturnRow = returnableRows.find(
    (row) => Number(returnQty[row.order_item_id] || 0) > Number(row.remaining_quantity_exact),
  )
  const returnGoodsValid = /^\d+(?:\.\d{1,2})?$/.test(returnGoodsAmount.trim())
  const returnAdjustmentValid = /^-?\d+(?:\.\d{1,2})?$/.test(returnAdjustmentAmount.trim() || '0')
  const returnTotal = returnGoodsValid && returnAdjustmentValid
    ? refundTotalCents(returnGoodsAmount, returnAdjustmentAmount)
    : null
  const returnTotalValid = returnTotal !== null && returnTotal > 0n
  const returnSubmitBlocked = returnReason.trim().length < 2
    ? '请填写售后原因（至少 2 个字）'
    : !returnGoodsValid || !returnAdjustmentValid
      ? '退款金额只能填数字，货款不能为负，调整可正可负，最多两位小数'
      : !returnTotalValid
        ? '退款总额必须大于 0（货款 + 调整）'
        : !returnApplicationFile
            ? '请上传退款登记表'
            : overReturnRow
              ? `${overReturnRow.sku || '该明细'} 本次最多还能退 ${overReturnRow.remaining_quantity_exact}`
              : returnRequestedItems.length === 0
                ? '请至少填一项本次退货数量'
                : ''
  const amountDraftValid = /^\d+(?:\.\d{1,2})?$/.test(amountDraft.trim())
    && Number(amountDraft) > 0
  const revisionGoodsValid = /^\d+(?:\.\d{1,2})?$/.test(revisionGoodsAmount.trim())
  const revisionAdjustmentValid = /^-?\d+(?:\.\d{1,2})?$/.test(revisionAdjustmentAmount.trim() || '0')
  const revisionTotal = revisionGoodsValid && revisionAdjustmentValid
    ? refundTotalCents(revisionGoodsAmount, revisionAdjustmentAmount)
    : null
  const revisionTotalValid = revisionTotal !== null && revisionTotal > 0n
  const revisionBlockedReason = !revisionGoodsValid || !revisionAdjustmentValid
    ? '退款金额只能填数字，货款不能为负，调整可正可负，最多两位小数'
    : !revisionTotalValid
      ? '退款总额必须大于 0（货款 + 调整）'
      : ''
  const financeReturnReasonValid = financeReturnReason.trim().length >= 2
  const reviewNoteValid = reviewDecision === 'approve' || reviewNote.trim().length >= 2
  const refundReferenceValid = refundReference.trim().length >= 2
    && refundReference.trim().length <= 128
  const settlePaymentMethodValid = settlePaymentMethod.trim().length >= 2
  const settleReceivingAccountValid = settleReceivingAccount.trim().length >= 2
  // 财务确认：金额、抵扣都由系统按审核后的售后单和订单欠款自动算；收款信息由财务填写。
  const refundIsLegacyOffset = Boolean(refundTarget && Number(refundTarget.offset_amount_exact) > 0)
  const settlementPreview = settlementPreviewQuery.isError ? undefined : settlementPreviewQuery.data
  const settleExpectedCash = Number(settlementPreview?.cash_exact ?? 0)
  const settlementHasGap = Number(settlementPreview?.receivable_gap_exact ?? 0) > 0
  const settleBlockedReason = !refundTarget
    ? ''
    : refundIsLegacyOffset
      ? (Number(refundTarget.refund_amount_exact) > 0 && !refundReferenceValid
          ? '请填写退款流水/凭证说明（至少 2 个字）'
          : '')
      : settlementPreviewQuery.isFetching
        ? '正在读取退款结算金额'
        : settlementPreviewQuery.isError || !settlementPreview
          ? '请先读取退款结算金额'
          : settlementHasGap
            ? '应收计划金额不足，请先补齐抵扣所需金额'
            : settleExpectedCash > 0 && !refundReferenceValid
              ? '有现金退还时，请填写退款流水/凭证说明（至少 2 个字）'
              : settleExpectedCash > 0 && !settlePaymentMethodValid
                ? '有现金退还时，请选择打款方式'
                : settleExpectedCash > 0 && !settleReceivingAccountValid
                  ? '有现金退还时，请填写收款账户（客户收款用的账号）'
                  : ''
  const refundAttachmentBusy = uploadRefundAttachmentMutation.isPending
    || deleteRefundAttachmentMutation.isPending
  const cancelReturnReasonValid = cancelReturnReason.trim().length >= 2
  const voidReturnReasonValid = voidReturnReason.trim().length >= 2
  const remainingToShip = shipment?.summary.remaining_exact ?? shipment?.summary.remaining
  const completingDelivery = targetStatus === 'completed'
  const completionBlocked = completingDelivery && remainingToShip != null && Number(remainingToShip) > 0
    ? `还有 ${shipmentQuantity(remainingToShip)} 件未发。请先登记发货，再完成订单。`
    : ''
  const confirmingReceipt = targetStatus === 'delivered' && order.status !== 'delivered'
  const correctingReceipt = order.status === 'delivered'
    && (targetStatus === 'pending' || targetStatus === 'in_production' || targetStatus === 'shipped')
  const receiptBlocked = confirmingReceipt && shipment && !shipment.summary.all_shipped
    ? '还有商品未发齐，请先到「发货批次」登记剩余数量。'
    : ''
  const needsShipment = targetStatus === 'shipped' || confirmingReceipt
  const shippedAmount = shipment?.summary.shipped_exact ?? shipment?.summary.shipped
  const shipmentBlocked = needsShipment && shippedAmount != null && Number(shippedAmount) <= 0
    ? '请先到「发货批次」登记实际发货，再更新状态。' : ''
  const completionPaymentBlocked = completingDelivery && hasUnreceived
    ? `${waitingForPayment}，财务确认全部回款后才能完成订单。`
    : ''
  const statusBlocked = targetStatus
    ? completionBlocked || shipmentBlocked || receiptBlocked || completionPaymentBlocked
      || (correctingReceipt && !receiptCorrectionReason.trim() ? '请填写更正原因。' : '')
    : '先选择要更新的履约状态。'
  // 后端兜底拒绝时也可能带“去回款/去发货”的去处；能判断出类型就给按钮，
  // 不让用户只看到一句红字、还得自己找页签。
  const statusErrorJump = !statusMutation.error
    ? null
    : /未收款|回款/.test(statusMutation.error.message)
      ? { tab: 'payments', label: '去回款记录' }
      : /未发|发货/.test(statusMutation.error.message)
        ? { tab: 'shipments', label: '去发货批次' }
        : null
  const shipmentPlanBlocked = orderCancelled
    ? '订单已取消，不能再排发货批次。'
    : shipment?.summary.all_shipped
      ? '这张订单已全部发完。'
      : shipment?.items.length && shipment.items.every((item) => Number(item.unplanned_exact ?? item.unplanned) <= 0)
        ? '剩余数量已安排到待发批次。实际发出后，请在对应批次点「登记发货」。'
        : ''
  const financeNext = !orderCancelled && !receivablesQuery.isError && !paymentsQuery.isError && receivables && payments
    ? pendingPayments > 0
      ? { tab: 'payments', label: '打开回款记录', hint: `有 ${pendingPayments} 笔回款待财务确认。确认后才计入已回款。` }
      : !receivables.length
        ? { tab: 'receivables', label: '查看应收计划', hint: canPayment
            ? '还没有应收计划。先按约定的收款时间和比例生成各期应收。'
            : '还没有应收计划。请财务先按约定的收款时间建立应收计划。' }
        : unplannedReceivableCents > 0n
          ? { tab: 'receivables', label: '查看应收计划',
              hint: `还有 ${formatMoney(paymentMoney(unplannedReceivableCents), order.currency)} 未安排应收期。` }
          : hasOpenReceivables
            ? { tab: 'receivables', label: '查看应收计划', hint: canRegisterPayment
                ? '客户实际打款后，到「应收计划」的对应期登记回款。'
                : '可在「应收计划」查看各期金额、到期日和已收金额。' }
            : null
    : null

  // §9.9 复审：详情页原来只取"币种前缀"再自己拼，币种为空（历史订单）时就成了
  // 一个**裸金额** —— 而列表页早就用 `formatMoney`（空币种会写「币种待核实」）。
  // 同一个数在两个页面口径不同，这里统一成 formatMoney。
  const itemColumns = [
    /* 1024 下六列合计 787 > 卡内 699，订单明细一进来就顶出横向滚动条、
       「金额」被切掉半截（2026-11-19 实拍）。首列改成吃剩余宽度，
       其余五列按"够用"收窄：规格 170 / 数量 64 / 单价 104 / 金额 124 / 备注 120，
       1440 下首列自然变宽，两档都不再需要横向滚动。 */
    { title: '产品名称 / 需求', dataIndex: 'sku_code', width: '100%', render: (code: string | null, row: OrderItem) => <div>{displayName(row.sku_snapshot) || code || row.inquiry_no_snapshot || '未命名产品'}<div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{row.sku_snapshot ? code || row.inquiry_no_snapshot : ''}</div></div> },
    { title: '规格', dataIndex: 'specification', width: 170, render: (v: string | null) => v ?? '-' },
    { title: '数量', dataIndex: 'quantity', width: 64, render: (v: number) => v.toLocaleString('zh-CN') },
    // 单价走 formatUnitPrice：保真（最多 4 位）、最少两位、尾零去掉。
     // 曾经在这里截成两位，结果 33.3333 变成 33.33，"单价×数量" 和金额对不上，
     // CI 的 confirmation_browser_smoke 直接红了（2026-11-17）。
    {
      title: '单价',
      dataIndex: 'unit_price',
      width: 104,
      className: 'cell-right',
      render: (v: number, row: OrderItem) => formatUnitPrice(row.unit_price_exact ?? v, order.currency),
    },
    {
      title: '金额',
      dataIndex: 'amount',
      width: 124,
      className: 'cell-right',
      render: (v: number, row: OrderItem) => formatMoney(row.amount_exact ?? v, order.currency),
    },
    /* 120 时表宽 700、卡内 699 —— 差这 1px 就够弹出横向滚动条，收到 116。 */
    { title: '备注', dataIndex: 'remark', width: 116, render: (v: string | null) => v ?? '-' },
  ]

  // 应收计划属于「要跟财务对账」的单据数据 → 金额一律两位小数（主人 2026-11-17 口径）。
  // formatMoney 只做千分位，不补位，所以先过 toTwoDecimals。
  const pendingPaymentPlanIds = new Set(
    (payments ?? []).filter((payment) => payment.status === 'pending').map((payment) => payment.receivable_plan_id),
  )

  const receivableColumns = [
    { title: '节点', dataIndex: 'plan_name', width: 110 },
    {
      title: '应收日期',
      dataIndex: 'due_date',
      width: 130,
      render: (day: string | null, plan: Receivable) => (
        <div>
          {day ?? '未填写'}
          {canPayment && !orderCancelled && plan.status !== 'cancelled' && (
            <div>
              <Button size="small" theme="borderless" onClick={() => {
                dueMutation.reset()
                setDueEdit({ plan, date: day ? new Date(`${day}T00:00:00`) : null })
              }}>修改到期日</Button>
            </div>
          )}
        </div>
      ),
    },
    // 行自带币种就优先用它（历史数据里可能与订单币种不一致），没有才退回订单币种
    { title: '应收金额', dataIndex: 'amount', width: 130, className: 'cell-right', render: (v: number, r: Receivable) => formatMoney(toTwoDecimals(r.amount_exact ?? v), r.currency ?? order.currency) },
    { title: '已收', dataIndex: 'received_amount', width: 130, className: 'cell-right cell-money', render: (v: number, r: Receivable) => formatMoney(toTwoDecimals(r.received_amount_exact ?? v), r.currency ?? order.currency) },
    { title: '未收', dataIndex: 'remaining_amount', width: 130, className: 'cell-right cell-money', render: (v: number, r: Receivable) => formatMoney(toTwoDecimals(r.remaining_amount_exact ?? v), r.currency ?? order.currency) },
    {
      title: '状态',
      dataIndex: 'status_label',
      width: 110,
      render: (value: string, record: Receivable) =>
        record.status === 'pending' && pendingPaymentPlanIds.has(record.id)
          ? <Tag color="orange">回款待确认</Tag>
          : <Tag color={PLAN_TONE[record.status] ?? 'grey'}>{value}</Tag>,
    },
    {
      title: '操作',
      width: 190,
      render: (_: unknown, record: Receivable) => {
        // ⚠️ 「登记回款」还要看**生命周期**（2026-10-14 审查修）：
        // 订单取消时后端只把**非 paid** 的节点置 `cancelled`
        // （`order/router.py` 的 cancel_order），而这些行仍以「已取消（随订单）」
        // 渲染，`status !== 'paid'` 成立 —— 于是入口照旧露出，点开填完必得 422
        // 「该应收节点已随订单取消，不能再登记回款」（`assert_plan_accepts_payment`）。
        // 同文件对"取消是终态、失败入口不给"已经处理过（隐藏「更新履约状态/取消订单」），
        // 这一列漏了。
        const planCancelled = record.status === 'cancelled' || order.status === 'cancelled'
        const pending = readPaymentAttempt(paymentStorageKey(record.id))
        const canRegister = canRegisterPayment && (Boolean(pending) || (record.status !== 'paid' && !planCancelled))
        const hasPayment = Boolean(record.has_payment_record)
        const paymentRecordHint = (
          <span style={{ fontSize: 12, color: 'var(--crm-text-3)', lineHeight: 1.5, whiteSpace: 'normal' }}>
            {pendingPaymentPlanIds.has(record.id) ? '本期有回款待确认' : '本期有回款记录'}，不能删除。
            <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>
              查看回款记录
            </button>
          </span>
        )
        const canDelete = canPayment && !hasPayment && !planCancelled
        // 点不了就得说清为什么（主人反复提过的口径）：一个都不给时不留空白，
        // 而是给出原因，别让用户对着空操作列猜。
        if (!canRegister && !canDelete) {
          if (planCancelled) {
            return (
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                订单已取消，这一期不再收款或删除
              </span>
            )
          }
          // 已收齐的行本来就有回款记录，原来先命中下面的 hasPayment 分支，
          // 于是「已回款」的行上写着「请先处理回款」—— 自相矛盾（2026-11-20 截图）。
          // 先判 paid：收齐了就只说收齐，让用户去「回款记录」页签看明细。
          if (record.status === 'paid') {
            return (
              <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                本期已收齐{hasPayment ? '，明细见「回款记录」' : ''}
              </span>
            )
          }
          if (hasPayment) return paymentRecordHint
          return '请由订单负责人或财务登记'
        }
        return (
          <div style={{ display: 'grid', gap: 4, justifyItems: 'center', textAlign: 'center' }}>
            <div style={{ display: 'flex', gap: 10, justifyContent: 'center', flexWrap: 'wrap' }}>
              {canRegister && (
                <Button size="small" theme="borderless"
                  onClick={() => {
                    setPaymentTarget(record)
                    setPaymentRetryRequired(Boolean(pending))
                    setPaymentForm(pending ? {
                      amount: pending.received_amount,
                      date: new Date(`${pending.received_date}T00:00:00`),
                      method: pending.payment_method,
                    } : {
                      amount: record.remaining_amount_exact ?? String(record.remaining_amount),
                      date: new Date(),
                      method: '银行转账',
                    })
                  }}
                >
                  {pending ? '继续登记回款' : '登记回款'}
                </Button>
              )}
              {canDelete && (
                <Popconfirm
                  title={`删除「${record.plan_name ?? '这一期'}」这个应收节点？`}
                  content="删除后这期应收消失、订单应收合计随之变小，「收款」跟单节点会按剩余应收自动同步。有关联回款记录的节点不能删。"
                  onConfirm={() => deleteReceivableMutation.mutate(record.id)}
                >
                  <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error, #ba1a1a)' }}>删除</button>
                </Popconfirm>
              )}
            </div>
            {hasPayment && paymentRecordHint}
          </div>
        )
      },
    },
  ]

  const openSettlementModal = (row: SalesReturn) => {
    settleReturnMutation.reset()
    refundReturnMutation.reset()
    setRefundReference('')
    setRefundTarget(row)
    setSettlePaymentMethod(row.payment_method?.trim() || '线下转账')
    setSettleReceivingAccount(row.receiving_account ?? '')
    setSettleNote(row.settlement_note ?? '')
  }

  const returnColumns = [
    {
      title: '退货单',
      width: 190,
      render: (_: unknown, row: SalesReturn) => (
        <div>
          <div className="order-return-heading">
            <strong>{row.return_no}</strong>
            <span className="order-return-count">共 {row.items.length} 项</span>
          </div>
          <div className="order-return-meta">
            <span>{row.application_date || row.return_date} · {row.applicant_name || '—'}</span>
          </div>
          {row.application_attachment_file_id && (
            <Button
              theme="borderless"
              size="small"
              style={{ padding: 0, height: 'auto', fontSize: 12 }}
              onClick={() => {
                void downloadFile(
                  row.application_attachment_file_id as number,
                  row.application_attachment_file_name ?? `退款登记表-${row.return_no}`,
                ).catch((error: Error) => Toast.error(error.message || '退款登记表下载失败'))
              }}
            >
              退款登记表
            </Button>
          )}
        </div>
      ),
    },
    {
      title: '退货金额',
      width: 190,
      className: 'cell-right',
      render: (_: unknown, row: SalesReturn) => {
        return (
          <div className="order-return-amount">
            <div className="order-return-amount-total">
              {row.total_amount_exact
                ? formatMoney(row.total_amount_exact, row.currency)
                : '待填'}
            </div>
            <div className="order-return-amount-part">
              <span>货款</span>
              <b>{formatMoney(row.goods_refund_amount_exact, row.currency)}</b>
            </div>
            {Number(row.freight_refund_amount_exact) !== 0 && (
              <div className="order-return-amount-part">
                <span>历史运费项</span>
                <b>{formatMoney(row.freight_refund_amount_exact, row.currency)}</b>
              </div>
            )}
            <div className="order-return-amount-part">
              <span>调整</span>
              <b>{formatMoney(row.adjustment_amount_exact, row.currency)}</b>
            </div>
            {row.adjustment_note && (
              <div className="order-return-amount-note">{row.adjustment_note}</div>
            )}
          </div>
        )
      },
    },
    {
      title: '结算',
      width: 230,
      render: (_: unknown, row: SalesReturn) => {
        const offset = Number(row.offset_amount_exact)
        const cash = Number(row.refund_amount_exact)
        let main = '—'
        if (row.status === 'settled') {
          main = `已抵扣未付款 ${formatMoney(row.offset_amount_exact, row.currency)}`
        } else if (row.status === 'refunded') {
          main = offset > 0
            ? `抵扣 ${formatMoney(row.offset_amount_exact, row.currency)} · 现金退 ${formatMoney(row.refund_amount_exact, row.currency)}`
            : `已退现 ${formatMoney(row.refund_amount_exact, row.currency)}`
        } else if (row.status === 'completed') {
          main = offset > 0
            ? `已抵扣 ${formatMoney(row.offset_amount_exact, row.currency)} · 待登记现金退款 ${formatMoney(row.refund_amount_exact, row.currency)}`
            : '待财务确认，打开后查看结算金额'
        } else if (row.status === 'receiving_pending') {
          main = '待确认收到退货'
        } else if (row.status === 'finance_returned') {
          main = '财务退回修改'
        } else if (row.status === 'reviewing') {
          main = row.received_at && row.finance_return_reason ? '财务退回后待主管复审' : '待主管审核'
        }
        return (
          <div>
            <div>{main}</div>
            {row.status === 'completed' && offset === 0 && (
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                系统按当前欠款自动抵扣，财务不改金额
              </div>
            )}
            {row.status === 'refunded' && cash > 0 && row.refund_reference && (
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                流水：{row.refund_reference}
              </div>
            )}
            {row.status === 'settled' && (
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>无现金退款</div>
            )}
            {(row.status === 'finance_returned' || (row.status === 'reviewing' && row.received_at)) && row.finance_return_reason && (
              <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                财务打回：{row.finance_return_reason}
              </div>
            )}
            {row.refund_attachment_file_id && canViewPayment && (
              <Button
                theme="borderless"
                size="small"
                style={{ padding: 0, height: 'auto', fontSize: 12 }}
                title={row.refund_attachment_file_name ?? '退款附件'}
                onClick={() => {
                  void downloadReturnRefundAttachment(
                    row.id,
                    row.refund_attachment_file_name ?? `退款附件-${row.return_no}`,
                  ).catch((error: Error) => Toast.error(error.message || '退款附件下载失败'))
                }}
              >
                {row.refund_attachment_file_name ?? '退款附件'}
              </Button>
            )}
          </div>
        )
      },
    },
    {
      title: '状态',
      dataIndex: 'status_label',
      width: 140,
      render: (value: string, row: SalesReturn) => (
        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
          <Tag color={RETURN_TONE[row.status] ?? 'grey'}>{value}</Tag>
          {row.self_reviewed && <Tag color="orange">本人审核</Tag>}
          {row.received_at && <Tag color="cyan">已确认收货</Tag>}
        </div>
      ),
    },
    {
      title: '原因',
      dataIndex: 'reason',
      width: 150,
      render: (value: string, row: SalesReturn) => (
        <div>
          <div>{row.reason_label}</div>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{value}</div>
        </div>
      ),
    },
    {
      title: '操作',
      width: 230,
      render: (_: unknown, row: SalesReturn) => {
        const actions: ReactNode[] = []
        // 主管/管理员有 order:assign 就能审核；自己登记的也允许，靠「本人审核」留痕。
        // 业务员没有 order:assign，前端不会出现审核按钮，后端也会再挡一次。
        const mayReviewThis = canReviewReturn
        const mayRejectThis = mayReviewThis && !row.received_at
        if (row.status === 'reviewing' && mayReviewThis) {
          actions.push(
            <Button key="approve" size="small" onClick={() => {
              reviewReturnMutation.reset()
              setReviewDecision('approve')
              setReviewNote('')
              setReviewTarget(row)
            }}>{row.received_at ? '通过复审' : '通过审核'}</Button>,
            ...(mayRejectThis ? [
              <Button key="reject" size="small" theme="borderless" onClick={() => {
                reviewReturnMutation.reset()
                setReviewDecision('reject')
                setReviewNote('')
                setReviewTarget(row)
              }}>驳回</Button>,
            ] : []),
          )
        }
        if (row.status === 'reviewing' && canManage && !row.received_at) {
          actions.push(
            <Button key="cancel" size="small" theme="borderless" onClick={() => {
              cancelReturnMutation.reset()
              setCancelReturnReason('')
              setCancelReturnTarget(row)
            }}>取消申请</Button>,
          )
        }
        if (row.status === 'reviewing' && !mayReviewThis) {
          actions.push(
            <span key="review-wait" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {row.received_at ? '等主管复审' : '等主管审核'}
            </span>,
          )
        }
        if (row.status === 'reviewing' && row.received_at && mayReviewThis) {
          actions.push(
            <span key="reapprove-note" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              货已收到，复审通过后直接待财务退款
            </span>,
          )
        }
        if (row.status === 'reviewing' && row.received_at && canPayment) {
          actions.push(
            <Button key="void-revision" size="small" theme="borderless" onClick={() => {
              voidReturnMutation.reset()
              setVoidReturnReason('')
              setVoidReturnTarget(row)
            }}>作废</Button>,
          )
        }
        if (row.status === 'pending' && canManage) {
          actions.push(
            <Button key="cancel" size="small" theme="borderless" onClick={() => {
              cancelReturnMutation.reset()
              setCancelReturnReason('')
              setCancelReturnTarget(row)
            }}>取消申请</Button>,
          )
        }
        if (row.status === 'pending' && canPayment) {
          actions.push(
            <Button key="amount" size="small" onClick={() => {
              updateReturnAmountMutation.reset()
              setAmountDraft(row.settled_goods_amount_exact ?? row.goods_amount_exact)
              setAmountNote('')
              setAmountTarget(row)
            }}>补退款总额</Button>,
          )
        }
        if (row.status === 'receiving_pending' && canConfirmReceipt) {
          actions.push(
            <Button key="receive" size="small" onClick={() => {
              confirmReceiveMutation.reset()
              setReceiveNote('')
              setReceiveTrackingNo(row.return_tracking_no ?? '')
              setReceiveTarget(row)
            }}>确认收到退货</Button>,
          )
        }
        if (row.status === 'receiving_pending' && !canConfirmReceipt) {
          actions.push(
            <span key="receive-wait" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              等业务员/主管确认收到退货
            </span>,
          )
        }
        if (row.status === 'completed' && canPayment) {
          const legacyOffset = Number(row.offset_amount_exact) > 0
          if (legacyOffset && Number(row.refund_amount_exact) > 0) {
            actions.push(
              <Button key="refund" size="small" theme="outline" onClick={() => openSettlementModal(row)}>
                登记退款
              </Button>,
            )
          } else if (Number(row.freight_refund_amount_exact) !== 0) {
            actions.push(<span key="legacy-freight">含历史运费，请退回修改</span>)
          } else {
            actions.push(
              <Button key="settle" size="small" onClick={() => openSettlementModal(row)}>
                确认退款
              </Button>,
            )
          }
          actions.push(
            <Button key="finance-return" size="small" theme="borderless" onClick={() => {
              financeReturnMutation.reset()
              setFinanceReturnReason('')
              setFinanceReturnTarget(row)
            }}>退回修改</Button>,
            <Button key="void" size="small" theme="borderless" onClick={() => {
              voidReturnMutation.reset()
              setVoidReturnReason('')
              setVoidReturnTarget(row)
            }}>作废</Button>,
          )
        }
        if (row.status === 'completed' && !canPayment) {
          actions.push(
            <span key="refund-wait" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {Number(row.offset_amount_exact) > 0 ? '待财务登记现金退款' : '待财务确认退款'}
            </span>,
          )
        }
        if (row.status === 'finance_returned') {
          const mayReviseThis = canManage && (row.created_by === currentUser?.id || canReviewReturn)
          if (mayReviseThis) {
            actions.push(
              <Button key="revise" size="small" onClick={() => {
                reviseReturnAmountMutation.reset()
                setRevisionGoodsAmount(row.goods_refund_amount_exact)
                setRevisionAdjustmentAmount(row.adjustment_amount_exact)
                setRevisionAdjustmentNote(row.adjustment_note ?? '')
                setRevisionNote('')
                setRevisionTarget(row)
              }}>修改退款金额</Button>,
            )
          }
          if (canPayment) {
            actions.push(
              <Button key="void-returned" size="small" theme="borderless" onClick={() => {
                voidReturnMutation.reset()
                setVoidReturnReason('')
                setVoidReturnTarget(row)
              }}>作废</Button>,
            )
          }
          if (!mayReviseThis && !canPayment) {
            actions.push(
              <span key="revision-wait" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                等申请人或主管修改金额
              </span>,
            )
          }
        }
        if (row.status === 'rejected') {
          actions.push(
            <span key="review-note" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {row.review_note || '主管已驳回'}
            </span>,
          )
        }
        if (row.status === 'cancelled' || row.status === 'voided') {
          actions.push(
            <span key="reason" style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {row.void_reason || row.cancel_reason || '已结束'}
            </span>,
          )
        }
        return actions.length ? <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>{actions}</div> : '-'
      },
    },
  ]

  // 指标卡数据（放在 return 之前，好让上面的 <KpiStrip> 按张数选列数）。
  // 「有异常才有意义」的三张只在有值时出现：0 的时候摆出来就是几张 ¥0.00 的空卡。
  const orderKpis: KpiItem[] = [
    { label: '订单金额', value: formatMoney(toTwoDecimals(order.total_amount_exact ?? order.total_amount), order.currency) },
    {
      label: '客户已付款（财务已确认）',
      value: formatMoney(toTwoDecimals(order.received_amount_exact ?? order.received_amount), order.currency),
      /* 2026-11-20：这枚 tone 原来是写死的 success —— 一分钱没收到时
         那张卡也是一个绿色的「¥0.00」，绿色在这里等于说"收到钱了"。
         改成收到钱才绿。 */
      tone: Number(order.received_amount_exact ?? order.received_amount ?? 0) > 0 ? 'success' : 'default',
      hintVariant: 'link' as const,
      hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>查看回款记录</button>,
    },
    {
      label: '客户未付款余额',
      value: formatMoney(toTwoDecimals(order.unreceived_amount_exact ?? order.unreceived_amount), order.currency),
      /* 2026-11-20：尚未到账不是异常 —— 刚下的单本来就一分钱没收。
         原来只要 >0 就染橙，等于每张新订单都亮一个橙灯，警告用滥了。
         真正的逾期由「回款中心」的逾期红字承担。 */
      tone: 'default',
      hintVariant: 'link' as const,
      hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>去确认回款</button>,
    },
    ...(Number(order.overpayment_amount_exact ?? order.overpayment_amount ?? 0) > 0
      ? [{
          label: '超额到账',
          value: formatMoney(toTwoDecimals(order.overpayment_amount_exact ?? order.overpayment_amount ?? 0), order.currency),
          tone: 'warning' as const,
        }]
      : []),
    ...((summary?.returned_amount ?? 0) > 0
      ? [
          {
            label: '已退货金额',
            help: '已审核的退款总额（货款和价款调整）；财务确认时系统自动先冲客户未付款，剩余才现金退。明细见「退货记录」。',
            value: formatMoney(
              toTwoDecimals(summary?.returned_amount_exact ?? summary?.returned_amount ?? 0),
              order.currency,
            ),
            tone: 'warning' as const,
            hintVariant: 'link' as const,
            hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('returns')}>查看退货记录</button>,
          },
        ]
      : []),
    ...(Number(summary?.unallocated_amount_exact ?? summary?.unallocated_amount ?? 0) > 0
      ? [
          {
            label: '已到账待分配',
            help: '客户已经付款、但还没分到具体收款期的钱。分配后才能抵掉对应期客户欠款。',
            value: formatMoney(
              summary?.unallocated_amount_exact ?? summary?.unallocated_amount ?? 0,
              order.currency,
            ),
            tone: 'warning' as const,
            hintVariant: 'link' as const,
            hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>去调整分配</button>,
          },
        ]
      : []),
    ...((summary?.pending_confirm_amount ?? 0) > 0
      ? [
          {
            label: '待确认回款',
            value: formatMoney(
              summary?.pending_confirm_amount_exact ?? summary?.pending_confirm_amount ?? 0,
              order.currency,
            ),
            hintVariant: 'link' as const,
            hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>去确认回款</button>,
          },
        ]
      : []),
    // 逾期是「异常指标」：没有逾期时这张卡永远是 0，白占一个位置，
    // 还让 7 张卡排成 4+3 的第二行只剩三张。只有真逾期了才显示。
    ...(summary?.overdue_count
      ? [
          {
            label: '逾期应收节点',
            // 这一张是「几个节点」不是金额。只写一个「1」跟旁边四张 ¥ 金额
            // 并排，会被读成 ¥1（2026-11-16 订单详情巡检）。
            value: `${summary.overdue_count} 个`,
            tone: 'error' as const,
            hintVariant: 'link' as const,
            hint: <button type="button" className="crm-text-action" onClick={() => jumpToTab('receivables')}>查看逾期应收</button>,
          },
        ]
      : []),
  ]

  // 页签角标只报“数量”，不抢主标题；加载完成前不占位，避免先闪一个 0。
  const tabCounts: Record<string, number | undefined> = {
    items: itemsQuery.data?.length,
    shipments: shipmentsQuery.data?.batches?.length,
    returns: returnsQuery.data?.length,
    receivables: receivablesQuery.data?.length,
    payments: paymentsQuery.data?.length,
  }
  const hasOverdueReceivable = Boolean(
    receivablesQuery.data?.some((plan) => plan.status === 'overdue'),
  )
  const orderTabList = TABS.map(({ tab, itemKey }) => {
    const count = tabCounts[itemKey]
    return {
      itemKey,
      tab: (
        <span className="order-tab-label">
          <span>{tab}</span>
          {count !== undefined && (
            <span className={`order-tab-count${count === 0 ? ' is-zero' : ''}`}>{count}</span>
          )}
          {itemKey === 'receivables' && hasOverdueReceivable && (
            <span className="order-tab-alert" title="有逾期应收" />
          )}
        </span>
      ),
    }
  })

  return (
    <div className="page-container">
      <ConfirmRequiredModal
        visible={Boolean(erpGate)}
        message={erpGate}
        onCancel={() => setErpGate('')}
        onConfirm={() => {
          setErpGate('')
          syncMutation.mutate(true)
        }}
        confirmText="确认推送"
      />
      {/* 与客户/商机/报价详情页同排布：标题 + 标签一行，关键信息行在标题下方左对齐 */}
      <DetailHeader
        title={order.order_no}
        tags={
          <>
            <Tag color={STATUS_TONE[order.status] ?? 'grey'}>{order.status_label}</Tag>
            {order.status === 'completed' && (
              <Tag color={hasUnreceived ? 'orange' : 'green'}>
                {hasUnreceived ? `历史遗留${waitingForPayment.replace('待收款 ', '未收 ')}` : '回款已确认'}
              </Tag>
            )}
            {order.erp_order_id ? <Tag color="blue">ERP/MES：{order.erp_order_id}</Tag> : <Tag>未推送 ERP/MES</Tag>}
          </>
        }
        metaFull
        meta={
          <>
            <span>
              客户：
              <Link to={`/customers/${order.customer_id}`} style={{ color: 'var(--crm-primary)' }}>
                {order.customer_name}
              </Link>
            </span>
            <span>负责人：{order.owner_name ?? '-'}</span>
            {/* 交接过的单子：当前负责人与签单人不是同一个，得写清楚业绩算谁
                （文档 :61「交接后保留历史业绩归属」） */}
            {order.sales_owner_name && order.sales_owner_name !== order.owner_name && (
              <span style={{ color: 'var(--crm-text-3)' }}>
                业绩归属：{order.sales_owner_name}（签单时的负责人，交接不改）
              </span>
            )}
            {/* 原来 delivery_kind 没填时会渲染成「交期（类型待确认）」——
                "类型"指的是"发货日还是到货日"，是内部字段状态，摆在客户名旁边
                没人看得懂。分不清是哪种就一律叫「交期」，只在有明确类型时才细分。 */}
            <span>客户要求{order.delivery_kind === 'arrival' ? '到货日' : order.delivery_kind === 'shipping' ? '发货日' : '交期'}：{order.delivery_date ?? '-'}</span>
            {order.shipment_date && <span>计划发货日：{order.shipment_date}{order.delivery_kind === 'arrival' ? `（运输 ${order.transit_days} 天）` : ''}</span>}
            <span>付款条件：{order.payment_terms ?? '-'}</span>
            <span>
              聚水潭接号：{order.jst_o_id || '未接'}
              {canManage && (
                <Button
                  size="small"
                  theme="borderless"
                  style={{ marginLeft: 4 }}
                  onClick={() => { setJstLinkValue(order.jst_o_id ?? ''); setJstLinkVisible(true) }}
                >
                  改
                </Button>
              )}
            </span>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              聚水潭写回：
              {wbSuccess ? (
                <Tag color="green" size="small">已写回 {wbSuccess.jst_o_id}</Tag>
              ) : wbLatest?.status === 'pending' ? (
                <Tag color="blue" size="small">排队中</Tag>
              ) : wbLatest?.status === 'failed' ? (
                <>
                  <span title={wbLatest.last_error ?? undefined}><Tag color="orange" size="small">失败</Tag></span>
                  {canManage && (
                    <Button size="small" theme="borderless" loading={wbRetryMutation.isPending}
                      onClick={() => wbRetryMutation.mutate(wbLatest.id)}>重试</Button>
                  )}
                </>
              ) : (
                <Tag size="small">未写回</Tag>
              )}
            </span>
            {order.quote_id ? (
              <span>
                来源报价：
                <Link
                  to={`/quotes/${order.quote_id}?version=${order.quote_version_id}`}
                  style={{ color: 'var(--crm-primary)' }}
                >
                  查看
                </Link>
              </span>
            ) : (
              // 手工建单没有报价来源。以前整项静默不渲染，看着像"数据丢了"。
              <span style={{ color: 'var(--crm-text-3)' }}>来源报价：手工建单（无报价单）</span>
            )}
          </>
        }
        extra={
          canManage && (
            <>
              {/* 主按钮随履约阶段走（2026-11-17 视觉审视 D-02）：原来 5 个按钮一样大、
                  一样显眼，其中「取消订单」是不可逆的，却和「推送 ERP/MES」并排站。
                  现在按状态只突出一个，其余进「更多操作」；每个按钮原来的权限判据一个字没动。 */}
              {(() => {
                const stage = order.status
                // 该做的那一件事
                const primary =
                  stage === 'cancelled'
                    ? null
                    : !order.erp_order_id && !erpUnavailable
                      ? 'push_erp'
                      : stage === 'pending' || stage === 'in_production'
                        ? 'update_status'
                        : stage === 'shipped'
                          ? 'update_status'
                          : 'repurchase'

                // 「更多」里的长尾动作（顺序即展示顺序）
                const more: { key: string; label: string; node: ReactNode }[] = []

                if (!primary || primary !== 'push_erp') {
                  more.push({
                    key: 'push_erp',
                    label: '推送 ERP/MES',
                    node: (
                      <Button onClick={() => syncMutation.mutate(false)} loading={syncMutation.isPending}>
                        推送 ERP/MES
                      </Button>
                    ),
                  })
                }
                if (primary !== 'update_status' && stage !== 'cancelled') {
                  more.push({
                    key: 'update_status',
                    label: '更新履约状态',
                    node: <Button onClick={() => openStatusEditor()}>更新</Button>,
                  })
                }
                more.push({
                  key: 'sync_erp',
                  label: '从 ERP 同步',
                  node: (
                    <GuardedButton
                      onClick={() => statusSyncMutation.mutate()}
                      loading={statusSyncMutation.isPending}
                      disabled={statusSyncReasons.length > 0}
                      blockedReasons={statusSyncReasons}
                      action="从 ERP 同步"
                    >
                      从 ERP 同步
                    </GuardedButton>
                  ),
                })
                if (primary !== 'repurchase') {
                  more.push({
                    key: 'repurchase',
                    label: '复购开新商机',
                    node: (
                      <Popconfirm
                        title="确认创建复购商机？"
                        content="将按本订单生成一条新的商机记录，避免误点造成重复商机。"
                        disabled={repurchaseMutation.isPending}
                        onConfirm={() => repurchaseMutation.mutate()}
                      >
                        <Button loading={repurchaseMutation.isPending}>复购开新商机</Button>
                      </Popconfirm>
                    ),
                  })
                }
                if (stage === 'cancelled' && canManage) {
                  more.push({
                    key: 'restore',
                    label: '恢复订单',
                    node: (
                      <Popconfirm
                        title="恢复这张已取消的订单？"
                        content="恢复后订单编号与明细保留；原应收计划与发货批次仍为已取消，需要重新生成或重排。已发生发货或已有已确认回款的订单不能恢复。"
                        onConfirm={() => restoreMutation.mutate()}
                      >
                        <Button loading={restoreMutation.isPending}>恢复订单</Button>
                      </Popconfirm>
                    ),
                  })
                }
                if (stage !== 'cancelled') {
                  more.push({
                    key: 'cancel',
                    label: '取消订单',
                    node: (
                      <Button type="danger" onClick={() => {
                        setOrderMoreVisible(false)
                        cancelMutation.reset()
                        setCancelReason('')
                        setCancelVisible(true)
                      }}>
                        取消订单
                      </Button>
                    ),
                  })
                }

                return (
                  <>
                    {canManage && !wbSuccess && (order.status === 'pending' || order.status === 'in_production') && (
                      <Button type="primary" theme="light" onClick={() => setWbVisible(true)}>
                        写回聚水潭
                      </Button>
                    )}
                    {primary === 'push_erp' && (
                      <Button type="primary" theme="solid" onClick={() => syncMutation.mutate(false)}
                        loading={syncMutation.isPending}>
                        推送 ERP/MES
                      </Button>
                    )}
                    {primary === 'update_status' && (
                      <Button type="primary" theme="solid" onClick={() => openStatusEditor()}>
                        更新履约状态
                      </Button>
                    )}
                    {primary === 'repurchase' && (
                      <Popconfirm
                        title="确认创建复购商机？"
                        content="将按本订单生成一条新的商机记录，避免误点造成重复商机。"
                        disabled={repurchaseMutation.isPending}
                        onConfirm={() => repurchaseMutation.mutate()}
                      >
                        <Button type="primary" theme="solid" loading={repurchaseMutation.isPending}>
                          复购开新商机
                        </Button>
                      </Popconfirm>
                    )}
                    {more.length > 0 && (
                      <Dropdown
                        trigger="click"
                        position="bottomRight"
                        visible={orderMoreVisible}
                        onVisibleChange={setOrderMoreVisible}
                        clickToHide
                        render={
                          <Dropdown.Menu>
                            {more.map((item) => (
                              <Dropdown.Item key={item.key}>
                                <div onClick={(e) => e.stopPropagation()}>{item.node}</div>
                              </Dropdown.Item>
                            ))}
                          </Dropdown.Menu>
                        }
                      >
                        <Button type="tertiary" style={{ marginLeft: 8 }}>
                          更多操作 ▾
                        </Button>
                      </Dropdown>
                    )}
                  </>
                )
              })()}
            </>
          )
        }
      >
        {/* 订单上已经有 ERP/MES 单号（历史导入或人工录入）时，再说"当前还未接入"
            自相矛盾：头部徽标写着 ERP-00000013，下面却说没接入。
            有单号就只提示"可手动更新履约进度"，没单号才说缺接入。 */}
        {canManage && order.status !== 'cancelled' && erpUnavailable && !order.erp_order_id && (
          <div className="detail-hint">{erpUnavailableHint} 履约进度可在本页手动更新。</div>
        )}
        {canManage && order.status !== 'cancelled' && erpUnavailable && order.erp_order_id && (
          <div className="detail-hint">ERP/MES 目前是手动同步：单号 {order.erp_order_id} 由人工登记，履约进度可在本页手动更新。</div>
        )}
        {!erpUnavailable && !order.erp_order_id && canManage && order.status !== 'cancelled' && (
          <div className="detail-hint">
            本单还没有 ERP/MES 单号：先点「推送 ERP/MES」，等对方回单号后才能同步状态。
          </div>
        )}
        <KpiStrip
          // kpi-grid 的最小卡宽是 240px，1130 可用宽度下只排得下 4 列 ——
          // 5 张时第 5 张被甩到第二行、右边空出四分之三（2026-11-17 巡检）。
          // 5 张走 kpi-cols-5、6 张走 kpi-cols-6；7 张仍按 4+3，再挤数字就认不出来了。
          // 这两个类自带窄屏断点：≤1370 按 3 列，≤1000 按 230/240px 最小卡宽自动收列，
          // 5 张的末张在窄屏横跨整行（2+2+整行），不会剩半行空白。
          className={`kpi-grid${orderKpis.length === 5 ? ' kpi-cols-5' : orderKpis.length === 6 ? ' kpi-cols-6' : ''}`}
          style={{ marginTop: 16, marginBottom: 0 }}
          items={orderKpis}
        />
        {financeNext && activeKey !== financeNext.tab && (
          <div className="workflow-next" style={{ marginTop: 12 }}>
            <strong>收款下一步</strong>
            <p className="workflow-guide">{financeNext.hint}</p>
            {/* 原来是默认 primary 的浅蓝实底药丸 —— 主人不喜欢蓝色整块填充，
                这里推进到主按钮语言：白底 + 主色描边 + 主色字。 */}
            <Button size="small" type="primary" theme="outline" onClick={() => jumpToTab(financeNext.tab)}>{financeNext.label}</Button>
          </div>
        )}
        {/* 订单应付包括向客户代收的运费，实际运费在发货批次登记。 */}
        {order.goods_amount != null ? (
          <div
            style={{
              marginTop: 12,
              display: 'flex',
              flexWrap: 'wrap',
              gap: 16,
              fontSize: 13,
              color: 'var(--crm-text-3)',
            }}
          >
            <span>金额组成：</span>
            <span>产品货款 {formatMoney(order.goods_amount_exact ?? order.goods_amount, order.currency)}</span>
            <span>+ 向客户代收运费 {formatMoney(order.logistics_amount_exact ?? order.logistics_amount ?? 0, order.currency)}</span>
            <span>+ 其他费用 {formatMoney(order.other_charge_amount_exact ?? order.other_charge_amount ?? 0, order.currency)}</span>
            <span>+ 优惠 {formatMoney(order.discount_amount_exact ?? order.discount_amount ?? 0, order.currency)}</span>
            <span style={{ color: 'var(--crm-text)' }}>
              = {formatMoney(order.total_amount_exact ?? order.total_amount, order.currency)}
            </span>
          </div>
        ) : (
          // 历史订单没有留存组成：如实说"待核实"，不回查报价拿今天的数冒充当时那一单
          <div style={{ marginTop: 12, fontSize: 13, color: 'var(--crm-text-3)' }}>
            金额组成：待核实（该订单转单时未留存货款/运费/其他费用的拆分）
          </div>
        )}
      </DetailHeader>

      <Modal
        title="聚水潭接号"
        visible={jstLinkVisible}
        okText="保存"
        cancelText="取消"
        confirmLoading={jstLinkMutation.isPending}
        onOk={() => jstLinkMutation.mutate()}
        onCancel={() => setJstLinkVisible(false)}
      >
        <p style={{ color: 'var(--crm-text-3)' }}>
          填聚水潭内部订单号（o_id，纯数字）。系统会按它把出库单挂到本单；
          面单没写业务员时，按本单客户与签单人兜底归属。留空保存＝清除接号。
        </p>
        <Input
          aria-label="聚水潭内部订单号"
          value={jstLinkValue}
          onChange={setJstLinkValue}
          placeholder="如 7155032"
        />
      </Modal>

      <OrderJstWritebackModal
        order={order}
        visible={wbVisible}
        onClose={() => setWbVisible(false)}
        onDone={() => {
          setWbVisible(false)
          void queryClient.invalidateQueries({ queryKey: ['order-jst-writeback', orderId] })
          void queryClient.invalidateQueries({ queryKey: ['order', orderId] })
        }}
      />

      <SectionCard>
        <div ref={orderTabsRef} tabIndex={-1} className="order-detail-tabs">
          <Tabs type="line" activeKey={activeKey} onChange={setActiveKey} tabList={orderTabList} />
        </div>

        <div style={{ marginTop: 18 }}>
          {activeKey === 'items' && (
            <Table<OrderItem>
              columns={itemColumns}
              dataSource={itemsQuery.data ?? []}
              loading={itemsQuery.isLoading}
              rowKey="id"
              pagination={false}
            />
          )}

          {activeKey === 'bizdocs' && (
            /* 一份都没生成过时不画那张 9 列空表头（列表头 + 一行"还没有生成过"
               就占 90px、信息量为零），只留一行说明 */
            <BizDocPanel
              docType="order_sheet"
              orderId={orderId}
              canManage={canManage}
              compact
              emptyInline
              compactEmptyText="还没有生成过对外单据 —— 点右上「生成一份」，按当前订单内容出一份 PDF。"
            />
          )}

          {activeKey === 'status' && (
            <Table<OrderStatusRow>
              columns={[
                { title: '变更', width: 240, render: (_: unknown, r: OrderStatusRow) =>
                    `${r.old_status_label ?? '新建'} → ${r.new_status_label}` },
                { title: '来源', dataIndex: 'source', width: 110 },
                { title: '操作人', dataIndex: 'operator_name', width: 110, render: (v: string | null) => v ?? '系统' },
                { title: '备注', dataIndex: 'remark', render: (v: string | null) => v ?? '-' },
                {
                  title: '变更时间',
                  dataIndex: 'created_at',
                  width: 190,
                  render: (v: string) => formatBeijingTime(v),
                },
              ]}
              dataSource={statusQuery.data ?? []}
              loading={statusQuery.isLoading}
              rowKey="id"
              pagination={false}
            />
          )}

          {activeKey === 'receivables' && (
            <>
              <div className="toolbar">
                <p className="workflow-guide">
                  {orderCancelled ? '订单已取消，不能新增应收或登记回款。'
                    : !receivablesQuery.isSuccess ? '应收计划记录每期应收多少钱、什么时候收。'
                      : !receivables?.length ? (canPayment ? '先按客户约定生成各期应收。' : '请财务先建立应收计划。')
                        : '客户打款后，在对应期点「登记回款」。同一期可以分多次收，财务确认后才计入已收金额。'}
                </p>
                <div style={{ flex: 1 }} />
                {canAddReceivable && (
                  <Button type="primary" theme="outline" onClick={() => {
                    addReceivableMutation.reset()
                    setNewReceivable({ name: '', amount: paymentMoney(unplannedReceivableCents), date: null })
                  }}>
                    新增应收期
                  </Button>
                )}
                {canGenerateReceivables && (
                  <Button type="primary"
                    theme="outline"
                    onClick={() => {
                      setGenerateRows(defaultPlanRows())
                      generateMutation.reset()
                      setGenerateVisible(true)
                    }}
                  >
                    生成应收计划
                  </Button>
                )}
              </div>
              <Table<Receivable>
                columns={receivableColumns}
                scroll={{ x: 'max(100%, 890px)' }}
                dataSource={receivablesQuery.data ?? []}
                loading={receivablesQuery.isLoading}
                rowKey="id"
                pagination={false}
                empty={emptyText(receivablesQuery, '还没有应收计划')}
              />
            </>
          )}

          {activeKey === 'payments' && (
            <>
            {paymentsQuery.isSuccess && (showPaymentRetry ? (
              <div className="workflow-next" style={{ marginBottom: 12 }}>
                <strong>已驳回的回款</strong>
                <p className="workflow-guide">驳回的记录不计入已收金额。如需重新登记，请先核对到账金额和凭证。</p>
                <Button size="small" type="primary" theme="outline" onClick={() => setActiveKey('receivables')}>
                  去应收计划
                </Button>
              </div>
            ) : <p className="workflow-guide">
              {orderCancelled ? '订单已取消，这里保留原回款记录。' : pendingPayments > 0
                ? canPayment ? '请核对银行到账和凭证，再确认待处理的回款。' : '待确认的回款由财务核对，确认后计入已收金额。需要补凭证时，请交给财务处理。'
                : '已确认的款项计入已收金额。要查看客户还欠哪一期，可切到「应收计划」。'}
            </p>)}
            <Table<Payment>
              className="order-tab-table"
              scroll={{ x: 'max(100%, 1050px)' }}
              columns={[
                /* 这一排列宽原来加起来 1150，卡片只有 1130 —— 最后一列「操作」
                   （调整分配）被右边缘直接切掉一半（2026-11-20 截图）。
                   同时「应收节点」110 放不下「尾款（70%）」，一律截成「尾款（70%…」。
                   现在按 1440 实际内容宽 1115 重分：节点 140、日期 120、凭证 150；
                   方式列在 1440 先让位（col-hide-medium），保证「操作」完整露出。 */
                { title: '应收节点', dataIndex: 'plan_name', width: narrowScreen ? 130 : 140 },
                { title: '收款日期', dataIndex: 'received_date', width: narrowScreen ? 112 : 120 },
                { title: '整笔到账', dataIndex: 'received_amount', width: narrowScreen ? 112 : 110, className: 'cell-money', render: (v: number, r: Payment) => formatMoney(r.received_amount_exact ?? v, r.currency ?? order.currency) },
                /* 108：¥94,500.00 是这里最长的一档金额，100 宽会被截成「¥94,500.…」 */
                { title: '已分配', dataIndex: 'allocated_amount', width: 108, className: 'cell-right cell-money', render: (v: number, r: Payment) => r.status === 'confirmed' ? formatMoney(r.allocated_amount_exact ?? v, r.currency ?? order.currency) : '-' },
                { title: '待分配', dataIndex: 'unallocated_amount', width: 108, className: 'cell-right cell-money', render: (v: number, r: Payment) => r.status === 'confirmed' ? formatMoney(r.unallocated_amount_exact ?? v, r.currency ?? order.currency) : '-' },
                { title: '方式', dataIndex: 'payment_method', width: 90, className: 'col-hide-narrow col-hide-medium', onHeaderCell: () => ({ className: 'col-hide-narrow col-hide-medium' }), render: (v: string | null) => v ?? '-' },
                {
                  title: '回款凭证',
                  width: narrowScreen ? 130 : 150,
                  render: (_: unknown, record: Payment) => (
                    <PaymentVoucherControl
                      payment={record}
                      onChanged={() => {
                        void queryClient.invalidateQueries({ queryKey: ['order-payments', orderId] })
                        void queryClient.invalidateQueries({ queryKey: ['payments'] })
                      }}
                    />
                  ),
                },
                {
                  title: '状态',
                  dataIndex: 'status_label',
                  width: narrowScreen ? 110 : 120,
                  render: (value: string, record: Payment) => (
                    <div>
                      <Tag color={value === '已确认' ? 'green' : value === '已驳回' ? 'red' : value === '已作废' ? 'grey' : 'orange'}>{value}</Tag>
                      {record.status === 'voided' && (
                        <div
                          title={record.void_reason ?? ''}
                          style={{ fontSize: 11, color: 'var(--crm-text-3)', marginTop: 4, maxWidth: 120, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                        >
                          {record.void_reason ?? '未填写原因'}
                        </div>
                      )}
                    </div>
                  ),
                },
                /* 全部回款都没有确认人时这一列整列挂「-」，白占 90 宽 ——
                   按「整列全空就不渲染」的口径收掉；有数据时原样出现。 */
                ...((paymentsQuery.data ?? []).some((p) => p.confirmed_by_name)
                  ? [
                      {
                        title: '确认人',
                        dataIndex: 'confirmed_by_name',
                        width: 90,
                        className: 'col-hide-narrow',
                        onHeaderCell: () => ({ className: 'col-hide-narrow' }),
                        render: (v: string | null) => v ?? '-',
                      },
                    ]
                  : []),
                {
                  title: '操作',
                  width: narrowScreen ? 120 : 160,
                  render: (_: unknown, record: Payment) => (
                    <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                      {record.status === 'pending' && canPayment && !orderCancelled && (
                        <PaymentConfirmButton payment={record} label="确认回款" onChanged={refresh} />
                      )}
                      {record.status === 'confirmed' && canPayment && (
                        <>
                          {/* 只有已确认的回款才谈得上"这笔钱分到哪几期"。
                              列表上把**实际分配**也带出来（超收时与登记的期不同），
                              所以入口旁边直接写出"分了 N 期"，不用点开才知道。 */}
                          <button type="button" className="crm-text-action" onClick={() => setAllocationPayment(record)}>
                            调整分配
                            {(record.allocations?.length ?? 0) > 1
                              ? `（${record.allocations!.length} 期）`
                              : ''}
                          </button>
                          {/* 钱已入账后客户退单/我方放弃：作废是唯一"能把已收金额退回去"的入口。
                              不删记录、不删凭证，原因必填。 */}
                          <button
                            type="button"
                            className="crm-text-action"
                            style={{ color: 'var(--crm-danger, #c0392b)' }}
                            onClick={() => { setVoidReason(''); setVoidTarget(record) }}
                          >
                            作废回款
                          </button>
                        </>
                      )}
                      {record.status !== 'pending' && record.status !== 'confirmed' && '-'}
                    </div>
                  ),
                },
              ]}
              dataSource={paymentsQuery.data ?? []}
              loading={paymentsQuery.isLoading}
              rowKey="id"
              pagination={false}
              empty={emptyText(paymentsQuery, '还没有回款记录', orderCancelled ? undefined : '客户打款后，可在「应收计划」找到对应期登记。')}
            />
            </>
          )}

          {activeKey === 'milestones' && (
            <>
              <div className="toolbar" style={{ marginBottom: 10 }}>
                <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                  通过「交期与计划」预览自然日倒排建议，责任人确认后生效。实际完成另行登记。
                </span>
                <div style={{ flex: 1 }} />
                {can('order:manage') && (
                  <Button type="primary"
                    size="small"
                    theme="outline"
                    style={{ marginLeft: 8 }}
                    onClick={() => {
                      // 已发生/已跳过的节点不能被“取消勾选”抹掉：它们是历史事实，
                      // 打开弹窗时先并回范围，后端保存时也会再强制并一次。
                      const configured = scheduleScopeFromOffsets(order?.plan_offsets)
                      const locked = (milestonesQuery.data ?? [])
                        .filter((row) => ALL_SCHEDULE_NODE_KEYS.includes(row.node)
                          && (Boolean(row.actual_date) || row.status === 'skipped'))
                        .map((row) => row.node)
                      setScheduleForm({
                        new_delivery_date: order?.delivery_date ?? '', reason: '',
                        delivery_kind: order.delivery_kind ?? 'shipping', transit_days: order.transit_days ?? 0,
                        plan_offsets: { ...DEFAULT_PLAN_OFFSETS, ...(order?.plan_offsets ?? {}) },
                        included_nodes: Array.from(new Set([...configured, ...locked])),
                      })
                      setSchedulePreview(null)
                      setScheduleVisible(true)
                    }}
                  >
                    交期与计划
                  </Button>
                )}
              </div>
              {/* 交期变更历史（方案 :105「展示受影响节点及批次」「保留修改前后版本」）：
                  原来把审计快照直接铺成几行文字，提交/确认两份重复、账号名也裸露。
                  现在默认只留摘要，展开后按“节点 / 原计划 / 新计划”看差异。 */}
              {(scheduleChangesQuery.data?.length ?? 0) > 0 && (
                <div className="order-schedule-history">
                  <div className="order-schedule-history-title">
                    交期变更记录 <span>最新在上</span>
                  </div>
                  {scheduleChangesQuery.data!.map((row) => {
                    const affected = row.affected
                    const applied = affected?.applied
                    const nodes = (affected?.nodes ?? []).map((node) => {
                      const appliedNode = applied?.nodes?.find((item) => item.node === node.node)
                      return { ...node, appliedAfter: appliedNode?.after ?? node.after }
                    })
                    const batches = (affected?.batches ?? []).map((batch) => {
                      const appliedBatch = applied?.batches?.find((item) => item.batch_id === batch.batch_id)
                      return { ...batch, appliedAfter: appliedBatch?.after ?? batch.after }
                    })
                    const appliedDiff =
                      nodes.some((node) => node.appliedAfter !== node.after) ||
                      batches.some((batch) => batch.appliedAfter !== batch.after)
                    const statusColor =
                      row.status === 'confirmed' ? 'green' : row.status === 'cancelled' ? 'grey' : 'orange'
                    const confirmer = scheduleActorLabel(row.confirmed_by_name, row.confirmed_by)
                    return (
                      <div
                        key={row.id}
                        className={`order-schedule-change${row.status === 'pending' ? ' is-pending' : ''}`}
                      >
                        <div className="order-schedule-change-head">
                          <div className="order-schedule-change-title">
                            <Tag color={statusColor}>{row.status_label}</Tag>
                            <span className="order-schedule-change-date">
                              客户交期 <span>{row.old_delivery_date ?? '未设'}</span>
                              <span className="order-schedule-change-arrow">→</span>
                              <strong>{row.new_delivery_date ?? '未设'}</strong>
                            </span>
                          </div>
                          {row.status === 'pending' && can('order:manage') && (
                            <div className="order-schedule-change-actions">
                              {/* 重排会真的改计划交期，同排的「作废」早有确认，这个也该有 */}
                              <Popconfirm
                                title="确认并重排交期？"
                                content="确认后这张变更单会生效，相关批次的计划日期会被改写。"
                                onConfirm={() => confirmScheduleMutation.mutate(row.id)}
                              >
                                <Button
                                  type="primary"
                                  size="small"
                                  theme="outline"
                                  loading={confirmScheduleMutation.isPending}
                                >
                                  确认并重排
                                </Button>
                              </Popconfirm>
                              {/* 作废出口：库上"一单只允许一张待确认"，
                                  没有它这张单会永久堵死该订单之后的交期变更 */}
                              <Popconfirm
                                title="作废这张交期变更单？"
                                content="不会改动任何计划日期，之后可以重新发起。"
                                onConfirm={() => cancelScheduleMutation.mutate(row.id)}
                              >
                                <button type="button" className="crm-text-action">作废</button>
                              </Popconfirm>
                            </div>
                          )}
                        </div>

                        <div className="order-schedule-change-meta">
                          <span>
                            影响 <b>{affected?.nodes?.length ?? 0}</b> 个节点
                            <i>·</i>
                            <b>{affected?.batches?.length ?? 0}</b> 个批次
                          </span>
                          {affected?.planning && (
                            <span>
                              {affected.planning.after.delivery_kind === 'arrival' ? '到货日' : '发货日'}
                              <i>·</i>
                              运输 <b>{affected.planning.after.transit_days}</b> 天
                              <i>·</i>
                              建议发货 <b>{affected.new_shipment_date}</b>
                            </span>
                          )}
                          {row.confirmed_at && (
                            <span>
                              确认人 {confirmer}
                              <i>·</i>
                              {formatBeijingTime(row.confirmed_at)}
                            </span>
                          )}
                        </div>

                        {row.reason && <div className="order-schedule-change-reason">原因：{row.reason}</div>}
                        {row.confirm_remark && (
                          <div className="order-schedule-change-reason">确认备注：{row.confirm_remark}</div>
                        )}

                        <details className="order-schedule-change-detail">
                          <summary>查看计划变更（{nodes.length} 个节点）</summary>
                          {nodes.length > 0 && (
                            <div className="order-schedule-change-table">
                              <table>
                                <thead>
                                  <tr>
                                    <th>节点</th>
                                    <th>原计划</th>
                                    <th>新计划</th>
                                    {appliedDiff && <th>实际生效</th>}
                                  </tr>
                                </thead>
                                <tbody>
                                  {nodes.map((node) => (
                                    <tr key={node.node}>
                                      <td>{scheduleNodeLabel(node.node, node.label)}</td>
                                      <td className="is-muted">{node.before ?? '未排期'}</td>
                                      <td>{node.after ?? '未排期'}</td>
                                      {appliedDiff && <td>{node.appliedAfter ?? '未排期'}</td>}
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          )}
                          {batches.length > 0 && (
                            <div className="order-schedule-change-table">
                              <table>
                                <thead>
                                  <tr>
                                    <th>发货批次</th>
                                    <th>原计划</th>
                                    <th>新计划</th>
                                    {appliedDiff && <th>实际生效</th>}
                                  </tr>
                                </thead>
                                <tbody>
                                  {batches.map((batch) => (
                                    <tr key={batch.batch_id}>
                                      <td>第 {batch.batch_no} 批</td>
                                      <td className="is-muted">{batch.before ?? '未排期'}</td>
                                      <td>{batch.after ?? '未排期'}</td>
                                      {appliedDiff && <td>{batch.appliedAfter ?? '未排期'}</td>}
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          )}
                          {(affected?.batches_to_confirm?.length ?? 0) > 0 && (
                            <div className="order-schedule-change-note">
                              {affected!.batches_to_confirm!.map((batch) => (
                                <div key={`confirm-${batch.batch_id}`}>
                                  第 {batch.batch_no} 批：计划 {batch.planned_date}，系统未自动调整，需要人工改计划日。
                                </div>
                              ))}
                            </div>
                          )}
                          {appliedDiff && (
                            <div className="order-schedule-change-note">
                              确认时计划被调整过，实际生效日期以上表为准。
                            </div>
                          )}
                        </details>
                      </div>
                    )
                  })}
                </div>
              )}
              <Table<OrderMilestoneRow>
                /* 八列在 1024 装不下（卡内 699，实测顶出横向滚动条、「操作」整列被切）。
                   fixed 布局 + 窄屏隐藏「责任人」「逾期原因」两列（.col-hide-narrow），
                   「备注 / 跳过原因」吃剩余宽度。 */
                className="order-tab-table"
                columns={[
                  { title: '节点', dataIndex: 'label', width: 140 },
                  {
                    title: '计划日期',
                    dataIndex: 'planned_date',
                    width: 130,
                    render: (v: string | null) => v ?? '-',
                  },
                  {
                    title: '实际日期',
                    dataIndex: 'actual_date',
                    width: 130,
                    render: (v: string | null) => v ?? '-',
                  },
                  {
                    title: '状态',
                    dataIndex: 'status',
                    width: 100,
                    render: (v: string, record: OrderMilestoneRow) => (
                      <Tag color={MILESTONE_TONE[v] ?? 'grey'}>{record.status_label}</Tag>
                    ),
                  },
                  // 这三列一直是打横杠的：备注/责任人/逾期原因在多数订单里根本没填，
                  // 全空还占掉 280px，把「节点 / 计划 / 实际 / 状态」挤得很紧（2026-11-20 截图）。
                  // 整列都没值就不画这一列，有值时自动回来。
                  ...((milestonesQuery.data ?? []).some((row) => (row.status === 'skipped' ? row.skip_reason : row.remark))
                    ? [{ title: '备注 / 跳过原因', dataIndex: 'remark', render: (v: string | null, row: OrderMilestoneRow) => (row.status === 'skipped' ? row.skip_reason : v ?? '-') }]
                    : []),
                  ...((milestonesQuery.data ?? []).some((row) => row.owner_id)
                    ? [{
                        // 方案 :103：责任人 / 来源证据 / 逾期原因要能被看到，否则填了也没人用
                        title: '责任人',
                        dataIndex: 'owner_id',
                        width: 100,
                        className: 'col-hide-narrow',
                        onHeaderCell: () => ({ className: 'col-hide-narrow' }),
                        render: (v: number | null, row: OrderMilestoneRow) =>
                          v ? (row.owner_name ?? '-') : '-',
                      }]
                    : []),
                  ...((milestonesQuery.data ?? []).some((row) => row.overdue_reason)
                    ? [{
                        title: '逾期原因',
                        dataIndex: 'overdue_reason',
                        width: 180,
                        className: 'col-hide-narrow',
                        onHeaderCell: () => ({ className: 'col-hide-narrow' }),
                        render: (v: string | null) => v ?? '-',
                      }]
                    : []),
                  ...(canManage
                    ? [
                        {
                          title: '操作',
                          width: 80,
                          render: (_: unknown, record: OrderMilestoneRow) => (
                            <button type="button" className="crm-text-action" onClick={() => openMilestoneEdit(record)}>登记</button>
                          ),
                        },
                      ]
                    : []),
                ]}
                dataSource={milestonesQuery.data ?? []}
                loading={milestonesQuery.isLoading}
                rowKey="id"
                pagination={false}
                empty="暂无里程碑"
              />
            </>
          )}

          {activeKey === 'jstShipments' && (
            <OrderJstShipmentsPanel orderId={orderId} jstOId={order?.jst_o_id}
              orderAmount={order?.total_amount_exact ?? order?.total_amount} />
          )}

          {activeKey === 'shipments' && (
            <>
              <div className="toolbar order-shipment-toolbar">
                <span className="order-shipment-quantities">
                  订购 {shipmentQuantity(shipmentsQuery.data?.summary.ordered_exact ?? shipmentsQuery.data?.summary.ordered ?? 0)} ｜ 已发 {shipmentQuantity(shipmentsQuery.data?.summary.shipped_exact ?? shipmentsQuery.data?.summary.shipped ?? 0)} ｜
                  {' '}未发 <strong>{shipmentQuantity(shipmentsQuery.data?.summary.remaining_exact ?? shipmentsQuery.data?.summary.remaining ?? 0)}</strong>
                </span>
                {canManage && (
                  <Button type="primary" size="small" theme="outline" disabled={Boolean(shipmentPlanBlocked)} onClick={() => {
                    setPlannedQtys({})
                    setShipmentPlanDate(null)
                    setCreateShipmentVisible(true)
                  }}>
                    排发货批次
                  </Button>
                )}
              </div>
              {canManage && shipmentPlanBlocked && <p className="workflow-guide">{shipmentPlanBlocked}</p>}
              {/* 整单交期结论（§9.8 复审）：发完才给最终数字；没发完如实说"未完成 · 还剩几件" */}
              {(!orderCancelled || shipment?.summary.all_shipped) && <ShipmentVerdict summary={shipment?.summary} />}
              {canManage && shipment?.summary.all_shipped && !orderCancelled && order.status !== 'completed' && (
                <div className="workflow-next" style={{ marginBottom: 12 }}>
                  <strong>发货已登记完毕</strong>
                  <p className="workflow-guide">
                    {hasUnreceived
                      ? `${waitingForPayment}。财务确认全部回款后，才能完成订单。`
                      : '全部回款已由财务确认，可以完成订单。'}
                  </p>
                  <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
                    {order.status !== 'delivered' && (
                      <Button size="small" theme="outline" onClick={() => openStatusEditor('delivered')}>登记整单签收</Button>
                    )}
                    <Button size="small" theme="outline" disabled={hasUnreceived} onClick={() => openStatusEditor('completed')}>完成订单</Button>
                    {hasUnreceived && (
                      <button type="button" className="crm-text-action" onClick={() => jumpToTab('payments')}>
                        去「回款记录」确认
                      </button>
                    )}
                  </div>
                </div>
              )}
              <Table<ShipmentBatchRow>
                className="order-tab-table"
                columns={[
                  { title: '批次', dataIndex: 'batch_no', width: 80, render: (v: number) => `第 ${v} 批` },
                  {
                    title: '状态',
                    dataIndex: 'status_label',
                    width: 100,
                    render: (v: string, record: ShipmentBatchRow) => (
                      <Tag color={record.status === 'shipped' ? 'green' : record.status === 'cancelled' ? 'grey' : 'orange'}>{v}</Tag>
                    ),
                  },
                  { title: '计划发货', dataIndex: 'planned_date', width: 120, render: (v: string | null) => v ?? '-' },
                  { title: '实际发货', dataIndex: 'actual_ship_date', width: 120, render: (v: string | null) => v ?? '-' },
                  {
                    title: '物流',
                    width: 150,
                    className: 'col-hide-narrow order-shipment-logistics',
                    onHeaderCell: () => ({ className: 'col-hide-narrow' }),
                    render: (_: unknown, record: ShipmentBatchRow) =>
                      record.tracking_no ? `${record.logistics_company ?? ''} ${record.tracking_no}` : '-',
                  },
                  {
                    title: '实际运费',
                    width: 115,
                    className: 'order-shipment-freight-cell',
                    render: (_: unknown, record: ShipmentBatchRow) => {
                      if (record.status !== 'shipped') return '—'
                      if (record.customer_freight_amount != null) {
                        const amount = formatMoney(record.customer_freight_amount, order.currency)
                        return (
                          <span className="order-shipment-freight" title={`客户承担 ${amount}`}>
                            <span className="order-shipment-freight__payer">客户承担</span>
                            <span className="order-shipment-freight__amount">{amount}</span>
                          </span>
                        )
                      }
                      if (record.company_freight_amount != null) {
                        const amount = formatMoney(record.company_freight_amount, order.currency)
                        return (
                          <span className="order-shipment-freight" title={`公司承担 ${amount}`}>
                            <span className="order-shipment-freight__payer">公司承担</span>
                            <span className="order-shipment-freight__amount">{amount}</span>
                          </span>
                        )
                      }
                      if (!can('order:manage') || order.status === 'cancelled') return '未登记'
                      return (
                        <button type="button" className="crm-text-action" onClick={() => {
                          setFreightInput('')
                          setFreightPayer(null)
                          setFreightTarget(record)
                        }}>填写运费</button>
                      )
                    },
                  },
                  {
                    title: '本批偏差',
                    width: 100,
                    className: 'col-hide-narrow',
                    onHeaderCell: () => ({ className: 'col-hide-narrow' }),
                    render: (_: unknown, record: ShipmentBatchRow) => {
                      const d = record.deviation_days
                      if (d === null || d === undefined) return '-'
                      // 这是**批次自己的**偏差，和上面的"整单结论"不是一回事：
                      // 未发的批次按"今天 − 计划"算已拖几天，也算在这里。
                      return (
                        <span style={{ color: record.late ? 'var(--crm-danger, #d45)' : undefined }}>
                          {d > 0 ? `晚 ${d} 天` : d < 0 ? `早 ${Math.abs(d)} 天` : '准时'}
                        </span>
                      )
                    },
                  },
                  {
                    title: '本批明细',
                    width: 130,
                    className: 'order-shipment-items',
                    // 按**批次状态**选数量（C4-05 补修，2026-10-10）：
                    //
                    // 原来写的是 `item.shipped_qty ?? item.planned_qty`。
                    // 但 `shipped_qty` 后端**总是返回数字**（未发货时是 0），
                    // 而 `??` 只对 null/undefined 兜底 —— **0 不触发回退**：
                    //   待发批次  planned=10, shipped=0  → 显示「×0」❌（应为计划量 10）
                    //   已发批次  planned=10, shipped=0  → 显示「×0」✅（这一行确实没发）
                    // **同一个 0 在两种状态下意思完全相反**，所以判据只能是状态：
                    //   已发货 → 实发量（保留那个 0，它是事实）；其余（待发/在途）→ 计划量。
                    // 顺带把前缀写清是"计划"还是"实发"，免得两个数字看起来一样却含义不同。
                    render: (_: unknown, record: ShipmentBatchRow) => {
                      const shipped = record.status === 'shipped'
                      // 同一个 SKU 在一批里往往拆成两行（分两次生产/入库），
                      // 原样拼出来就是「周转箱03-1 实发 1200；周转箱03-1 实发 1800」，
                      // 而列宽只有 232，后半截被截成省略号（2026-11-20 截图）。
                      // 同 SKU 先合并再加总，一行说完。
                      // 合并按「千分之一」整数加：先 Number() 会把 9999999999999.999
                      // 变成 9999999999999.998，大数量下末位就漂了。
                      const bySku = new Map<string, bigint>()
                      record.items.forEach((item) => {
                        const qty = shipped
                          ? item.shipped_qty_exact ?? item.shipped_qty
                          : item.planned_qty_exact ?? item.planned_qty
                        const key = item.sku ?? String(item.order_item_id)
                        bySku.set(key, (bySku.get(key) ?? 0n) + shipmentQuantityUnits(String(qty ?? 0)))
                      })
                      const tag = shipped ? '实发' : '计划'
                      const text = [...bySku]
                        .map(([sku, units]) => {
                          const qty = `${units / 1000n}.${String(units % 1000n).padStart(3, '0')}`
                          return `${sku} ${tag} ${shipmentQuantity(qty)}`
                        })
                        .join('；')
                      return text ? <span title={text}>{text}</span> : '-'
                    },
                  },
                  ...(can('order:manage')
                    ? [
                        {
                          title: '操作',
                          width: 200,
                          render: (_: unknown, record: ShipmentBatchRow) =>
                            record.status === 'planned' ? (
                              <span style={{ display: 'inline-flex', gap: 8 }}>
                                <button type="button" className="crm-text-action" onClick={() => openShipment(record)}>登记发货</button>
                                <button
                                  type="button"
                                  className="crm-text-action"
                                  onClick={() => {
                                    setRescheduleTarget(record)
                                    setRescheduleForm({ date: record.planned_date ?? null, reason: '' })
                                  }}
                                >
                                  改计划日
                                </button>
                                <Popconfirm
                                  title={`取消第 ${record.batch_no} 批发货安排？`}
                                  content="这一批会从发货列表移出，计划数量可以重新安排发货。"
                                  disabled={cancelShipmentMutation.isPending}
                                  onConfirm={() => cancelShipmentMutation.mutate(record.id)}
                                >
                                  <button type="button" className="crm-text-action" style={{ color: 'var(--crm-error)' }}>取消批次</button>
                                </Popconfirm>
                              </span>
                            ) : (
                              '-'
                            ),
                        },
                      ]
                    : []),
                ]}
                dataSource={shipmentsQuery.data?.batches ?? []}
                loading={shipmentsQuery.isLoading}
                rowKey="id"
                pagination={false}
                empty={emptyText(shipmentsQuery, '还没有发货批次',
                  canManage && !shipmentPlanBlocked ? '可用「排发货批次」安排这一单。' : undefined)}
              />
            </>
          )}

          {activeKey === 'returns' && (
            <>
              <div className="toolbar">
                <p className="workflow-guide">
                  售后必须挂订单：业务员填退款金额构成（货款、改价/其他调整）和退款登记表，
                  主管审核 → 业务员或主管确认收到货 → 财务按审核后的总额退款，并由财务填写收款账户和打款方式。
                  财务不改金额，系统自动先冲客户未付款，剩余才现金退。
                  {returnReviewingCount > 0 ? ` 当前有 ${returnReviewingCount} 张待主管审核。` : ''}
                  {returnReceivingPendingCount > 0 ? ` 当前有 ${returnReceivingPendingCount} 张待确认收到退货。` : ''}
                  {returnPendingCount > 0 ? ` 当前有 ${returnPendingCount} 张历史单待补退款总额。` : ''}
                  {returnRefundPendingCount > 0 ? ` 当前有 ${returnRefundPendingCount} 张待财务确认退款。` : ''}
                  {returnFinanceReturnedCount > 0 ? ` 当前有 ${returnFinanceReturnedCount} 张被财务退回修改。` : ''}
                </p>
                <div style={{ flex: 1 }} />
                {canManage && hasPendingReturnCreate(orderId) && (
                  <Button theme="outline" loading={createReturnMutation.isPending}
                    onClick={() => createReturnMutation.mutate(null)}>核对上次售后申请</Button>
                )}
                {canManage && (
                  <Button
                    type="primary"
                    theme="outline"
                    disabled={returnableRows.length === 0 || createReturnMutation.isPending}
                    onClick={() => {
                      createReturnMutation.reset()
                      setReturnReasonCode('customer_rejected')
                      setReturnReason('')
                      setReturnRemark('')
                      setReturnGoodsAmount('')
                      setReturnAdjustmentAmount('0')
                      setReturnAdjustmentNote('')
                      setReturnTrackingNo('')
                      setReturnApplicationFile(null)
                      setReturnDate(new Date())
                      setReturnQty({})
                      setReturnVisible(true)
                    }}
                  >
                    发起售后
                  </Button>
                )}
              </div>
              {canManage && returnableQuery.isSuccess && returnableRows.length === 0 && (
                <p className="workflow-guide">
                  {returnableRows.length
                    ? '这张订单的已实发数量已经全部退完，暂无可退数量。'
                    : '这张订单还没有已发出去的产品，暂时不能登记退货。'}
                </p>
              )}
              <Table<SalesReturn>
                className="order-returns-table"
                columns={returnColumns}
                dataSource={returns}
                loading={returnsQuery.isLoading}
                rowKey="id"
                pagination={false}
                empty={emptyText(returnsQuery, '还没有退货登记',
                  canManage && returnableRows.length ? '客户拒收/退错货时，点「发起售后」走申请、审核、确认收货、财务退款。' : undefined)}
              />
            </>
          )}
        </div>
      </SectionCard>

      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={rescheduleTarget ? `改第 ${rescheduleTarget.batch_no} 批计划发货日` : '改计划发货日'}
        visible={Boolean(rescheduleTarget)}
        onCancel={() => {
          setRescheduleTarget(null)
          setRescheduleForm({ date: null, reason: '' })
        }}
        onOk={() => rescheduleShipmentMutation.mutate()}
        confirmLoading={rescheduleShipmentMutation.isPending}
        okText="保存计划日"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            只改这一批的<strong>计划</strong>发货日，不动任何已经发生的实际发货记录。
            保存后审计会保留改前、改后和原因。
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>新的计划发货日</div>
            <DatePicker
              type="date"
              format="yyyy-MM-dd"
              style={{ width: '100%' }}
              disabled={rescheduleShipmentMutation.isPending}
              value={rescheduleForm.date ? new Date(rescheduleForm.date) : undefined}
              onChange={(_, dateStr) =>
                setRescheduleForm({ ...rescheduleForm, date: (dateStr as string) || null })
              }
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>调整原因（必填）</div>
            <Input
              aria-label="调整计划日原因"
              placeholder="例如：客户改交期，批次顺延"
              disabled={rescheduleShipmentMutation.isPending}
              value={rescheduleForm.reason}
              onChange={(value) => setRescheduleForm({ ...rescheduleForm, reason: value })}
            />
          </div>
        </div>
      </Modal>

      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title="排发货批次"
        visible={createShipmentVisible}
        onCancel={() => { if (!createShipmentMutation.isPending) setCreateShipmentVisible(false) }}
        onOk={() => createShipmentMutation.mutate()}
        confirmLoading={createShipmentMutation.isPending}
        okText="保存批次"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 10 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            填本批准备发出的数量，其他产品可留空。实际发出后，再回到批次登记发货。
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>计划发货日期（选填）</div>
            <DatePicker
              aria-label="计划发货日期"
              type="date"
              format="yyyy-MM-dd"
              value={shipmentPlanDate ?? undefined}
              onChange={(_, day) => setShipmentPlanDate((day as string) || null)}
              style={{ width: '100%' }}
              placeholder="日期未定可留空"
            />
          </div>
          {(shipmentsQuery.data?.items ?? []).map((item) => {
            const error = plannedShipmentRows.find((row) => row.order_item_id === item.order_item_id)?.error
            return (
              <div key={item.order_item_id} className="order-shipment-item">
                <label htmlFor={`planned-quantity-${item.order_item_id}`}>
                  <strong>{item.sku}</strong>
                  <span>订购 {shipmentQuantity(item.ordered_exact ?? item.ordered)} · 还可安排 {shipmentQuantity(item.unplanned_exact ?? item.unplanned)}</span>
                </label>
                <Input
                  id={`planned-quantity-${item.order_item_id}`}
                  inputMode="decimal"
                  placeholder="本批数量"
                  value={plannedQtys[item.order_item_id] ?? ''}
                  validateStatus={error ? 'error' : 'default'}
                  aria-invalid={Boolean(error)}
                  aria-describedby={error ? `planned-error-${item.order_item_id}` : undefined}
                  onChange={(value) => setPlannedQtys({ ...plannedQtys, [item.order_item_id]: value })}
                />
                {error && <span id={`planned-error-${item.order_item_id}`} style={{ color: 'var(--crm-error)', gridColumn: '1 / -1' }}>{error}</span>}
              </div>
            )
          })}
        </div>
      </Modal>

      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`第 ${shipTarget?.batch_no ?? ''} 批登记发货`}
        visible={Boolean(shipTarget)}
        onCancel={() => { if (!shipShipmentMutation.isPending) closeShipment() }}
        onOk={() => {
          if (shipTarget && !shipFreightInvalid) shipShipmentMutation.mutate(shipTarget.id)
        }}
        confirmLoading={shipShipmentMutation.isPending}
        okButtonProps={{ disabled: shipFreightInvalid }}
        okText="确认发货"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
            实发数量预填计划量，请按这次实际发出的数量修改。某项没发可填 0，剩余数量可以再排下一批。
          </div>
          {actualShipmentRows.map(({ item, planned, raw, difference, error }) => (
            <div key={item.order_item_id} className="order-shipment-item">
              <label htmlFor={`shipped-quantity-${item.order_item_id}`}>
                <strong>{item.sku ?? '订单商品'}</strong>
                <span>计划 {planned}{difference ? ` · ${difference}` : ''}</span>
              </label>
              <Input
                id={`shipped-quantity-${item.order_item_id}`}
                inputMode="decimal"
                placeholder="实发数量"
                value={raw}
                aria-invalid={Boolean(error)}
                aria-describedby={error ? `shipped-error-${item.order_item_id}` : undefined}
                validateStatus={error ? 'error' : 'default'}
                onChange={(quantity) => setShipForm((form) => ({
                  ...form, quantities: { ...form.quantities, [item.order_item_id]: quantity },
                }))}
              />
              {error && <span id={`shipped-error-${item.order_item_id}`} style={{ color: 'var(--crm-error)', gridColumn: '1 / -1' }}>{error}</span>}
            </div>
          ))}
          <div>
            <div style={{ marginBottom: 4 }}>实际发货日期</div>
            <DatePicker
              aria-label="实际发货日期"
              type="date"
              // 这里原来写的是 `disabled={milestoneForm.skipped}` —— **拿错了变量**：
              // milestoneForm 是「登记里程碑」那个弹窗的状态，用户在那边勾过一次
              // 「不适用，跳过此节点」之后就一直是 true（关掉里程碑弹窗时不清），
              // 于是这个「实际发货日期」在本单后续所有批次里都点不动，而用户完全
              // 不可能联想到是另一个弹窗之前的操作（主人 2026-10-12：「点又点不了，
              // 又不给提示为什么点不了」）。实际发货日期本来就允许留空（空值落库为
              // null），所以直接放开，是正确的行为而不是放宽口径。
              format="yyyy-MM-dd"
              style={{ width: '100%' }}
              value={shipForm.date ?? undefined}
              onChange={(_, dateStr) =>
                setShipForm({ ...shipForm, date: (dateStr as string) || null })
              }
            />
          </div>
          <div>
            <label htmlFor="shipment-company" style={{ display: 'block', marginBottom: 4 }}>承运商</label>
            <Input id="shipment-company" value={shipForm.company} onChange={(v) => setShipForm({ ...shipForm, company: v })} />
          </div>
          <div>
            <label htmlFor="shipment-tracking" style={{ display: 'block', marginBottom: 4 }}>运单号</label>
            <Input id="shipment-tracking" value={shipForm.tracking} onChange={(v) => setShipForm({ ...shipForm, tracking: v })} />
          </div>
          <div>
            <FormLabel>运费承担方</FormLabel>
            {orderFreightPayer ? <div>{orderFreightPayerLabel}</div> : (
              <Select aria-label="发货运费承担方" placeholder="选承担方" showClear
                value={shipForm.freightPayer ?? undefined} optionList={SHIPMENT_FREIGHT_PAYERS}
                onChange={(value) => setShipForm({ ...shipForm, freightPayer: (value as ShipmentFreightPayer | undefined) ?? null })}
                style={{ width: '100%' }} />
            )}
            {shipFreightPayer && (
              <>
                <label htmlFor="shipment-freight-amount">实际运费（元）</label>
                <Input id="shipment-freight-amount" inputMode="decimal" value={shipForm.freightAmount}
                  validateStatus={shipFreightAmount && shipFreightInvalid ? 'error' : 'default'}
                  aria-describedby="shipment-freight-hint"
                  onChange={(value) => setShipForm({ ...shipForm, freightAmount: value })} />
              </>
            )}
            <div id="shipment-freight-hint" className="workflow-guide">
              {shipFreightPayer && !orderFreightPayer ? '填写实际支付给物流的金额，最多两位小数。' : '运费待核实时可以先登记发货，核实后从批次填写。'}
            </div>
          </div>
        </div>
      </Modal>

      <Modal
        width={440}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`第 ${freightTarget?.batch_no ?? ''} 批 · 填写运费`}
        visible={freightTarget !== null}
        onCancel={() => { if (!recordFreightMutation.isPending) setFreightTarget(null) }}
        onOk={() => {
          if (freightTarget && freightPayer && freightAmount && !freightInputInvalid) {
            recordFreightMutation.mutate({ batchId: freightTarget.id, payer: freightPayer, amount: freightAmount })
          }
        }}
        confirmLoading={recordFreightMutation.isPending}
        okButtonProps={{ disabled: !freightPayer || !freightAmount || freightInputInvalid }}
        okText="保存运费"
        cancelText="取消"
      >
        <FormLabel required={!orderFreightPayer}>运费承担方</FormLabel>
        {orderFreightPayer ? <div>{orderFreightPayerLabel}</div> : (
          <Select aria-label="补登记运费承担方" placeholder="请选择" value={freightPayer ?? undefined}
            optionList={SHIPMENT_FREIGHT_PAYERS} disabled={recordFreightMutation.isPending}
            onChange={(value) => setFreightPayer(value as ShipmentFreightPayer)} style={{ width: '100%' }} />
        )}
        <label htmlFor="record-shipment-freight">实际运费（元）</label>
        <Input
          id="record-shipment-freight"
          inputMode="decimal"
          value={freightInput}
          disabled={recordFreightMutation.isPending}
          validateStatus={freightInputInvalid ? 'error' : 'default'}
          aria-invalid={freightInputInvalid}
          aria-describedby="record-shipment-freight-hint"
          onChange={setFreightInput}
        />
        <div id="record-shipment-freight-hint" className="workflow-guide">
          {freightInputInvalid ? '请输入非负金额，最多两位小数。' : '填写已核实的金额，由所选一方承担。'}
        </div>
      </Modal>

      <Modal
        title="交期与跟单计划"
        className="order-plan-modal-shell"
        visible={scheduleVisible}
        onCancel={() => setScheduleVisible(false)}
        width={720}
        footer={
          <div className="order-plan-footer">
            <div className="order-plan-footer-hint">
              {scheduleBlockedReasons.length === 0 && scheduleFooterHint}
            </div>
            <div className="order-plan-footer-actions">
              <Button onClick={() => setScheduleVisible(false)}>取消</Button>
              <GuardedButton
                theme="solid"
                loading={schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                disabled={scheduleBlockedReasons.length > 0}
                blockedReasons={scheduleBlockedReasons}
                action={schedulePreview ? '确认提交' : '提交待确认计划'}
                onClick={submitSchedulePlan}
              >
                {schedulePreview ? '确认提交' : '提交待确认计划'}
              </GuardedButton>
            </div>
          </div>
        }
      >
        <div className="order-plan-modal">
          <div className="order-plan-intro">
            <div>
              <div className="order-plan-kicker">
                {hasExistingPlan ? '调整已有节点计划' : '首次排计划'}
              </div>
              <p>
                {hasExistingPlan
                  ? '这单已有节点计划。下面按客户新日期重算已勾选节点，先看影响面，提交后还要责任人确认才生效。'
                  : '这单还没有节点计划。下面按客户要求日期倒排已勾选节点，提交后由责任人确认，不会直接改对客承诺。'}
              </p>
            </div>
            <span className={`order-plan-mode ${hasExistingPlan ? 'is-edit' : 'is-new'}`}>
              {hasExistingPlan ? '调整' : '新排'}
            </span>
          </div>

          <div
            className="order-plan-basics"
            style={{
              gridTemplateColumns: scheduleForm.delivery_kind === 'arrival'
                ? 'minmax(0, 1.4fr) minmax(160px, .7fr) minmax(140px, .6fr)'
                : 'minmax(0, 1.4fr) minmax(180px, .7fr)',
            }}
          >
            <div className="order-plan-field">
              <label>客户要求日期</label>
              <DatePicker
                type="date"
                format="yyyy-MM-dd"
                showClear
                aria-label="客户要求日期"
                style={{ width: '100%' }}
                disabled={schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                value={scheduleForm.new_delivery_date ? new Date(scheduleForm.new_delivery_date) : undefined}
                placeholder={order?.delivery_date ?? '选择日期'}
                onChange={(_, dateStr) => {
                  setScheduleForm({ ...scheduleForm, new_delivery_date: (dateStr as string) || '' })
                  // 改了交期，之前的预览就过期了——必须重新预览，不能拿旧结果去生成单子
                  setSchedulePreview(null)
                }}
              />
            </div>
            <div className="order-plan-field">
              <label>客户要求的是</label>
              <Select
                aria-label="交期类型"
                disabled={schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                value={scheduleForm.delivery_kind}
                style={{ width: '100%' }}
                optionList={[{ value: 'shipping', label: '发货日' }, { value: 'arrival', label: '到货日' }]}
                onChange={(v) => {
                  setScheduleForm({ ...scheduleForm, delivery_kind: v as 'shipping' | 'arrival', transit_days: 0 })
                  setSchedulePreview(null)
                }}
              />
            </div>
            {scheduleForm.delivery_kind === 'arrival' && (
              <div className="order-plan-field">
                <label>预计运输天数（自然日）</label>
                <InputNumber
                  aria-label="预计运输天数"
                  disabled={schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                  min={0}
                  max={365}
                  precision={0}
                  style={{ width: '100%' }}
                  value={scheduleForm.transit_days}
                  onChange={(v) => {
                    setScheduleForm({ ...scheduleForm, transit_days: typeof v === 'number' ? v : NaN })
                    setSchedulePreview(null)
                  }}
                />
              </div>
            )}
          </div>

          <div className="order-plan-scope">
            <div className="order-plan-section-head">
              <div>
                <strong>适用节点</strong>
                <span>不勾选的不显示、不参与倒排和提醒；已发生/已跳过的节点会保留。</span>
              </div>
              <Button
                size="small"
                theme="borderless"
                loading={saveScopeMutation.isPending}
                disabled={!scheduleScopeDirty || schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                onClick={() => saveScopeMutation.mutate()}
              >
                保存节点选择
              </Button>
            </div>
            <div className="order-plan-scope-options">
              {SCHEDULE_NODE_DEFS.map(({ key, label }) => {
                const existing = milestoneByNode.get(key)
                const locked = Boolean(existing?.actual_date) || existing?.status === 'skipped'
                const required = key === 'first_shipment'
                const checked = required || locked || scheduleForm.included_nodes.includes(key)
                const suffix = required
                  ? '（必选）'
                  : existing?.actual_date
                    ? '（已发生）'
                    : existing?.status === 'skipped'
                      ? '（已跳过）'
                      : ''
                return (
                  <Checkbox
                    key={key}
                    checked={checked}
                    disabled={required || locked || saveScopeMutation.isPending
                      || schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                    onChange={(event) => {
                      const next = Boolean(event.target.checked)
                      setScheduleForm((form) => ({
                        ...form,
                        included_nodes: next
                          ? Array.from(new Set([...form.included_nodes, key]))
                          : form.included_nodes.filter((item) => item !== key),
                      }))
                      // 范围变化会让旧影响面失真，必须重新预览。
                      setSchedulePreview(null)
                    }}
                  >
                    {label}{suffix}
                  </Checkbox>
                )
              })}
            </div>
          </div>

          <div className="order-plan-section-head">
            <div>
              <strong>节点倒排</strong>
              <span>正数 = 发货前，负数 = 发货后；改完数字，右边会直接算出计划日。</span>
            </div>
            <Button
              className="order-plan-reset"
              size="small"
              theme="borderless"
              disabled={schedulePreviewMutation.isPending || createScheduleMutation.isPending}
              onClick={() => {
                setScheduleForm({ ...scheduleForm, plan_offsets: { ...DEFAULT_PLAN_OFFSETS } })
                setSchedulePreview(null)
              }}
            >
              恢复建议值
            </Button>
          </div>

          <div className="order-plan-list">
            {scheduleRows.map((row, index) => (
              <div key={row.key} className={`order-plan-row is-${row.state}`}>
                <span className="order-plan-step">{index + 1}</span>
                <div className="order-plan-node">
                  <strong>{row.label}</strong>
                  <span>
                    {row.locked
                      ? (row.actual ? '已发生，保留实际日期' : '已跳过，不参与计划')
                      : scheduleTimingText(row.offset)}
                  </span>
                </div>
                <div className="order-plan-offset">
                  <InputNumber
                    aria-label={`${row.label}相对发货日天数${row.locked ? '（已发生，只读）' : ''}`}
                    disabled={row.locked || schedulePreviewMutation.isPending || createScheduleMutation.isPending}
                    min={-365}
                    max={365}
                    precision={0}
                    value={Number.isFinite(row.offset) ? row.offset : undefined}
                    onChange={(v) => {
                      setScheduleForm({
                        ...scheduleForm,
                        plan_offsets: {
                          ...scheduleForm.plan_offsets,
                          [row.key]: typeof v === 'number' ? v : NaN,
                        },
                      })
                      setSchedulePreview(null)
                    }}
                  />
                  <span>天</span>
                </div>
                <div className="order-plan-date">
                  <span className="order-plan-date-label">
                    {row.locked && row.actual ? '实际日' : '计划日'}
                  </span>
                  <strong>
                    {row.locked
                      ? (row.actual ?? '—')
                      : (row.after ?? '待定')}
                  </strong>
                  <em>
                    {row.locked
                      ? (row.actual ? '已发生，不改' : '已跳过，不改')
                      : row.current
                        ? (row.current === row.after ? '与原计划一致' : `原 ${row.current}`)
                        : '原未排'}
                  </em>
                </div>
                <span className={`order-plan-state is-${row.state}`}>
                  {row.skipped ? '已跳过' : SCHEDULE_STATE_LABELS[row.state]}
                </span>
              </div>
            ))}
          </div>
          {scheduleRows.some((row) => row.locked) && (
            <p className="order-plan-lock-note">
              已发生或已跳过的节点只读：实际日期保留，这次计划只重算还没发生的节点。
            </p>
          )}

          <div className="order-plan-reason">
            <label>
              变更原因 <span>首次排计划可留空；改交期建议写明</span>
            </label>
            <Input
              value={scheduleForm.reason}
              placeholder={hasExistingPlan ? '例如：客户要求推迟一周 / 样品未通过 / 生产延期' : '可留空'}
              onChange={(value) => setScheduleForm({ ...scheduleForm, reason: value })}
            />
          </div>

          <div className="order-plan-note">
            提交后仍是待确认计划，责任人确认后才生效；计划不代表实际完成或对客承诺。
          </div>

          <div className="order-plan-preview" ref={schedulePreviewRef}>
            <div className="order-plan-preview-head">
              <div>
                <strong>影响预览</strong>
                <span>{schedulePreview ? '只列会变化的节点和批次' : '点「提交待确认计划」时先算影响面'}</span>
              </div>
              {schedulePreview && (
                <Tag size="small" color="blue">{scheduleChangedCount} 个节点会调整</Tag>
              )}
            </div>
            {!schedulePreview ? (
              <div className="order-plan-preview-empty">
                这一步不会改数据：点「提交待确认计划」后先列出哪些节点、批次会受影响，确认后再点「确认提交」。
              </div>
            ) : (
              <>
                <div className="order-plan-summary">
                  <div><span>倒排基准</span><strong>{schedulePreview.new_shipment_date}（发货日）</strong></div>
                  <div><span>节点</span><strong>{scheduleChangedCount} 个会调整</strong></div>
                  <div><span>批次</span><strong>{schedulePreview.batches.length} 个会调整</strong></div>
                </div>
                {shiftCopy && (
                  <div className={`order-plan-shift ${schedulePreview.shift_days === 0 ? 'is-neutral' : 'is-change'}`}>
                    {shiftCopy}
                  </div>
                )}
                {(schedulePreview.batches_to_confirm?.length ?? 0) > 0 && (
                  <div className="order-plan-warning">
                    这单原来没有可换算的交期基准，系统<strong>不猜</strong>批次该挪几天：
                    {schedulePreview.batches_to_confirm!.map((b) => `第 ${b.batch_no} 批（现计划 ${b.planned_date}）`).join('、')}
                    需要人工改计划日。
                    <button
                      type="button"
                      className="crm-text-action"
                      style={{ marginLeft: 8 }}
                      onClick={() => {
                        setScheduleVisible(false)
                        setActiveKey('shipments')
                      }}
                    >
                      去调整
                    </button>
                  </div>
                )}
                {extraPreviewNodes.length > 0 && (
                  <div className="order-plan-extra">
                    <div className="order-plan-extra-title">其他受影响节点</div>
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="node"
                      dataSource={extraPreviewNodes}
                      columns={[
                        { title: '节点', dataIndex: 'label', width: 160 },
                        { title: '原计划日', dataIndex: 'before', width: 140, render: (v: string | null) => v ?? '未排' },
                        { title: '调整后', dataIndex: 'after', width: 140 },
                      ]}
                    />
                  </div>
                )}
                {schedulePreview.batches.length > 0 && (
                  <div className="order-plan-extra">
                    <div className="order-plan-extra-title">受影响批次</div>
                    <Table
                      size="small"
                      pagination={false}
                      rowKey="batch_id"
                      dataSource={schedulePreview.batches}
                      columns={[
                        {
                          title: '批次',
                          dataIndex: 'batch_no',
                          width: 160,
                          render: (v: number) => `第 ${v} 批`,
                        },
                        { title: '原计划发货', dataIndex: 'before', width: 140 },
                        { title: '调整后', dataIndex: 'after', width: 140 },
                      ]}
                    />
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </Modal>

      <Modal
        width={520}
        title={`登记里程碑：${milestoneEdit?.label ?? ''}`}
        visible={Boolean(milestoneEdit)}
        onCancel={() => setMilestoneEdit(null)}
        onOk={() => milestoneSaveMutation.mutate()}
        confirmLoading={milestoneSaveMutation.isPending}
        okText="保存"
        cancelText="取消"
      >
        <div style={{ display: 'grid', gap: 12 }}>
          <div><div>节点适用性</div><Select aria-label="节点适用性" value={milestoneForm.skipped ? 'skip' : 'apply'}
            disabled={Boolean(milestoneEdit?.actual_date)} style={{ width: 220 }}
            optionList={[{ value: 'apply', label: '适用，继续跟进' }, { value: 'skip', label: '不适用，跳过此节点' }]}
            onChange={(v) => setMilestoneForm({ ...milestoneForm, skipped: v === 'skip' })} /></div>
          {milestoneForm.skipped && <div><FormLabel required>跳过原因</FormLabel><Input aria-label="跳过原因" value={milestoneForm.skip_reason}
            onChange={(v) => setMilestoneForm({ ...milestoneForm, skip_reason: v })} /></div>}

          <div>
            <div style={{ marginBottom: 4 }}>计划日期（交期倒推，可手工调整）</div>
            <DatePicker
              type="date"
              disabled={milestoneForm.skipped}
              format="yyyy-MM-dd"
              style={{ width: '100%' }}
              value={milestoneForm.planned_date ? new Date(milestoneForm.planned_date) : undefined}
              onChange={(_, dateStr) =>
                setMilestoneForm({ ...milestoneForm, planned_date: (dateStr as string) || null })
              }
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>实际日期（登记后该节点标记完成）</div>
            <DatePicker
              type="date"
              disabled={milestoneForm.skipped}
              format="yyyy-MM-dd"
              style={{ width: '100%' }}
              value={milestoneForm.actual_date ? new Date(milestoneForm.actual_date) : undefined}
              onChange={(_, dateStr) =>
                setMilestoneForm({ ...milestoneForm, actual_date: (dateStr as string) || null })
              }
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>备注</div>
            <Input
              value={milestoneForm.remark}
              onChange={(value) => setMilestoneForm({ ...milestoneForm, remark: value })}
              placeholder="例：分批交付、延期说明"
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>责任人</div>
            <UserSearchSelect
              queryScope="order-milestone-owner"
              enabled={Boolean(milestoneEdit)}
              placeholder="按姓名或登录账号搜索"
              value={milestoneForm.owner_id ?? undefined}
              fallbackLabel={milestoneEdit?.owner_name ?? undefined}
              onChange={(value) =>
                setMilestoneForm({ ...milestoneForm, owner_id: value ?? null })
              }
              style={{ width: '100%' }}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>计划依据</div>
            <Input
              value={milestoneForm.evidence}
              placeholder="例：客户邮件确认 2026-10-12 交货"
              onChange={(value) => setMilestoneForm({ ...milestoneForm, evidence: value })}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>逾期原因（实际晚于计划时填写）</div>
            <Input
              value={milestoneForm.overdue_reason}
              placeholder="例：客户改期、生产排产冲突或分批交付"
              onChange={(value) => setMilestoneForm({ ...milestoneForm, overdue_reason: value })}
            />
          </div>
        </div>
      </Modal>

      {/* 合同文档 + AI 回款风险：原来是两张"一句话卡"——
          每张都占一整块白卡，里面只有一行字加一个按钮，
          底下还是大片空白（2026-11-17 订单详情巡检）。
          两件事都是"这单的外部凭据 / 这单的风险怎么看"，合成一张卡：
          段间用 1px 分隔线，每段一个 13px 小标题配一枚 22px 圆角小图标，
          和报价详情「对外与归档」同一套节奏。内容一个字没减。 */}
      {/* 订单全景：这页到下面那张卡结束，底部还空三百来像素；
          而"这单几行明细、排了几期应收、收了几笔、发了几批"散在五个页签里。
          四个数字摆一条，点一下跳过去 —— 和客户/商机详情同一套做法。 */}
      <SectionCard title="订单全景" style={{ marginTop: 16 }}>
        <div className="pano-strip" style={{ gridTemplateColumns: 'repeat(4, minmax(0, 1fr))' }}>
          {([
            /* 色带：明细蓝 / 应收橙 / 回款绿 / 发货紫 —— 和业务口径对齐（钱进来了是绿） */
            { key: 'items', label: '订单明细', value: itemsQuery.data?.length, tone: 'tone-primary' },
            { key: 'receivables', label: '应收计划', value: receivablesQuery.data?.length, tone: 'tone-caution' },
            { key: 'payments', label: '回款记录', value: paymentsQuery.data?.length, tone: 'tone-success' },
            { key: 'shipments', label: '发货批次', value: shipmentsQuery.data?.batches?.length, tone: 'tone-secondary' },
          ] as const).map((tile) => (
            <button
              key={tile.label}
              type="button"
              /* 0 条不染色：四条色线（蓝橙绿紫）全亮着，等于四个业务模块都"有事发生"，
                 实际是空单。数量为 0 时退回中性灰线，有数才用语义色。 */
              className={`cust-pano-tile ${tile.value ? tile.tone : 'tone-neutral'}`}
              onClick={() => setActiveKey(tile.key)}
              title={`跳到「${TABS.find((t) => t.itemKey === tile.key)?.tab ?? tile.key}」页签`}
            >
              <span className="cust-pano-label">{tile.label}</span>
              <span className="cust-pano-value">
                {tile.value === undefined || tile.value === null ? '-' : tile.value}
                {tile.value !== undefined && tile.value !== null && (
                  <span className="cust-pano-unit">条</span>
                )}
              </span>
            </button>
          ))}
        </div>
      </SectionCard>

      {(can('order:view') || can('agent:use')) && (
        <SectionCard style={{ marginTop: 16 }}>
          {can('order:view') && (
            <>
              {/* 这单签了什么，在订单页就能看到：合同向来是照着报价/订单出的，
                  以前只有合同台账那一头能查，从订单倒着找不回去 */}
              <div className="card-sub-head">
                <span className="card-sub-icon" style={{ background: '#e6f6f2', color: '#0d9488' }}>
                  <IconFile size="small" />
                </span>
                合同文档
              </div>
              <ContractDocsPanel orderId={orderId} boxed={false} empty="这单还没有关联的合同文档" />
            </>
          )}

          {can('agent:use') && (
            <>
              {can('order:view') && <div className="card-sub-divider" />}
              <div className="card-sub-head">
                <span className="card-sub-icon" style={{ background: '#f1ecfe', color: '#7a4fd3' }}>
                  <IconAIEditLevel1 size="small" />
                </span>
                AI 回款风险
                <span style={{ marginLeft: 'auto' }}>
                  <Button
                    size="small"
                    theme="outline"
                    type="primary"
                    loading={aiMatchesOrder && aiMutation.isPending}
                    onClick={() => aiMutation.mutate(orderId)}
                  >
                    运行分析
                  </Button>
                </span>
              </div>
              <AgentInsight
                envelope={aiMatchesOrder ? aiMutation.data ?? null : null}
                empty={aiMatchesOrder && aiMutation.isError ? '加载失败，请再次点击按钮重试。'
                  : aiMatchesOrder && aiMutation.isPending ? '正在分析…'
                  : '点「运行分析」查看逾期应收和回款风险。'}
              />
            </>
          )}
        </SectionCard>
      )}

      <Modal
        width={520}
        title="更新订单状态"
        visible={statusVisible}
        onCancel={() => setStatusVisible(false)}
        footer={
          <div className="workflow-modal-actions">
            <Button onClick={() => setStatusVisible(false)}>取消</Button>
            <GuardedButton
              theme="outline"
              action={completingDelivery ? '确认完成订单' : confirmingReceipt ? '确认整单签收' : '更新状态'}
              disabled={Boolean(statusBlocked)}
              blockedReasons={statusBlocked ? [statusBlocked] : []}
              loading={statusMutation.isPending}
              onClick={() => statusMutation.mutate()}
            >
              {completingDelivery ? '确认完成订单' : confirmingReceipt ? '确认整单签收' : '更新'}
            </GuardedButton>
          </div>
        }
      >
        <div style={{ marginBottom: 12, color: 'var(--crm-text-3)', fontSize: 13 }}>
          按实际发货和客户收货情况更新订单状态。
        </div>
        <Select
          placeholder="选择状态"
          value={targetStatus ?? undefined}
          onChange={(value) => {
            statusMutation.reset()
            setTargetStatus(value as string)
          }}
          optionList={[
            { value: 'pending', label: '待生产' },
            { value: 'in_production', label: '生产中' },
            { value: 'shipped', label: '已发货' },
            { value: 'delivered', label: '已签收' },
            { value: 'completed', label: '已完成（回款已确认）' },
            // 「已取消」**故意不在这里**：取消订单是不可逆的终态动作，
            // 还要连带处理回款与应收，必须走右上角那个专门的「取消订单」。
            // 放在这个下拉里，用户看不到后果，规则也会被绕过。
          ]}
          style={{ width: '100%' }}
        />
        {confirmingReceipt && (
          <p className="workflow-guide">客户确认收齐所有批次后，再标记整单已签收。</p>
        )}
        {correctingReceipt && (
          <div style={{ marginTop: 12 }}>
            <FormLabel required><label htmlFor={`receipt-correction-${order.id}`}>更正原因</label></FormLabel>
            <TextArea
              id={`receipt-correction-${order.id}`}
              value={receiptCorrectionReason}
              onChange={setReceiptCorrectionReason}
              placeholder="例如客户只收到第一批，原状态登记有误"
              maxLength={255}
              maxCount={255}
            />
          </div>
        )}
        {completionPaymentBlocked && !completionBlocked && (
          <div style={{ display: 'grid', gap: 8, marginTop: 12 }}>
            <p className="workflow-guide" style={{ margin: 0 }}>
              {waitingForPayment}。订单要等财务确认全部回款后才能完成；请先到「回款记录」
              确认待确认的回款，确认后未收金额归零再回来完成订单。
            </p>
            <Button size="small" theme="borderless" style={{ justifyContent: 'flex-start', paddingLeft: 0 }} onClick={() => {
              setStatusVisible(false)
              jumpToTab('payments')
            }}>
              去回款记录
            </Button>
          </div>
        )}
        {(completionBlocked || shipmentBlocked || receiptBlocked) && (
          <Button size="small" theme="borderless" style={{ marginTop: 8 }} onClick={() => {
            setStatusVisible(false)
            jumpToTab('shipments')
          }}>
            去发货批次
          </Button>
        )}
        {statusMutation.error && (
          <Banner
            type="danger"
            fullMode={false}
            closeIcon={null}
            description={(
              <div>
                <p style={{ margin: 0 }}>{statusMutation.error.message}</p>
                {statusErrorJump && (
                  <Button
                    size="small"
                    theme="borderless"
                    style={{ marginTop: 6, paddingLeft: 0 }}
                    onClick={() => {
                      setStatusVisible(false)
                      jumpToTab(statusErrorJump.tab)
                    }}
                  >
                    {statusErrorJump.label}
                  </Button>
                )}
              </div>
            )}
          />
        )}
      </Modal>

      {/* 取消订单：把"取消到底会影响什么"写在确认之前 */}
      <Modal
        width={520}
        className="order-cancel-modal"
        title="取消订单"
        visible={cancelVisible}
        onCancel={() => { if (!cancelMutation.isPending) setCancelVisible(false) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={cancelMutation.isPending} onClick={() => setCancelVisible(false)}>保留订单</Button>
            <GuardedButton
              type="danger"
              theme="outline"
              action="取消订单"
              disabled={Boolean(cancellationBlocked) || cancelReasonMissing}
              blockedReasons={
                cancellationBlocked
                  ? [cancellationBlocked]
                  : cancelReasonMissing
                    ? ['请填写取消理由（至少 2 个字）：已完成订单回退属于纠错动作']
                    : []
              }
              loading={cancelMutation.isPending}
              onClick={() => cancelMutation.mutate(cancelReason.trim())}
            >
              确认取消订单
            </GuardedButton>
          </div>
        }
      >
        <div className="order-cancel-details">
          <p className="workflow-guide">
            <strong>{order.order_no}</strong>
            {order.customer_name ? ` · ${order.customer_name}` : ''}
            {' · '}{formatMoney(order.total_amount_exact ?? order.total_amount, order.currency)}
          </p>
          {cancellationBlocked ? (
            <Banner type="warning" fullMode={false} closeIcon={null} title="已有确认回款">
              <p className="workflow-guide" style={{ marginBottom: 8 }}>
                钱已经入账，不能随订单静默作废。请财务打开「回款记录」，对这笔回款点「作废回款」并填原因；作废后这里会自动放行。
              </p>
              <Button size="small" theme="borderless" onClick={() => {
                setCancelVisible(false)
                jumpToTab('payments')
              }}>查看回款记录</Button>
            </Banner>
          ) : (
            <>
              <strong>取消后无法恢复</strong>
              <dl className="order-cancel-impact">
                <div>
                  <dt>{receivablesQuery.isSuccess ? `${cancelPlanCount} 期未收清应收` : '未收清的应收计划'}</dt>
                  <dd>作废并停止催收</dd>
                </div>
                <div>
                  <dt>{paymentsQuery.isSuccess ? `${pendingPayments} 笔待确认回款` : '待确认的回款'}</dt>
                  <dd>随单驳回</dd>
                </div>
                <div>
                  <dt>{shipmentsQuery.isSuccess && shipment ? `${shipment.summary.pending_batch_count} 个待发批次` : '待发的批次'}</dt>
                  <dd>随单取消</dd>
                </div>
              </dl>
              <p className="workflow-guide">已签合同和已确认回款须先处理。未生效的交期变更会随订单作废。</p>
              {order.opportunity_id && (
                can('opportunity:view') ? (
                  <p className="workflow-guide">
                    如需撤销商机成交，请先到
                    <Link
                      to={`/opportunities/${order.opportunity_id}`}
                      style={{ margin: '0 4px' }}
                      onClick={() => setCancelVisible(false)}
                    >
                      商机详情
                    </Link>
                    核对并处理。
                  </p>
                ) : (
                  <p className="workflow-guide">如需撤销商机成交，请联系商机负责人处理。</p>
                )
              )}
              <div className="order-cancel-reason">
                <p className="workflow-guide" style={{ marginBottom: 6 }}>
                  取消原因{cancelReasonRequired ? '（已完成订单必填，会记入状态变更留痕）' : '（选填）'}
                </p>
                <TextArea
                  rows={3}
                  maxLength={255}
                  placeholder={cancelReasonRequired ? '例如：客户退单，财务已核实并作废回款' : '写清原因，方便后续查账'}
                  value={cancelReason}
                  onChange={(value) => setCancelReason(value)}
                />
              </div>
            </>
          )}
          {cancelMutation.error && !cancellationBlocked && (
            <Banner type="danger" fullMode={false} closeIcon={null} title="取消未完成" description={cancelMutation.error.message} />
          )}
        </div>
      </Modal>

      {/* 作废已确认回款：钱已经到账，不能"删掉当没发生"；只把它从已收里剔除。 */}
      <Modal
        width={520}
        title="作废这笔回款"
        visible={Boolean(voidTarget)}
        onCancel={() => { if (!voidMutation.isPending) { setVoidTarget(null); setVoidReason('') } }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={voidMutation.isPending} onClick={() => { setVoidTarget(null); setVoidReason('') }}>先不作废</Button>
            <GuardedButton
              type="danger"
              theme="outline"
              action="作废回款"
              disabled={voidReason.trim().length < 2}
              blockedReasons={voidReason.trim().length < 2 ? ['请填写作废原因（至少 2 个字）'] : []}
              loading={voidMutation.isPending}
              onClick={() => {
                if (voidTarget) voidMutation.mutate({ id: voidTarget.id, reason: voidReason.trim() })
              }}
            >
              确认作废
            </GuardedButton>
          </div>
        }
      >
        {voidTarget && (
          <div className="order-cancel-details">
            <p className="workflow-guide">
              <strong>{formatMoney(voidTarget.received_amount_exact ?? voidTarget.received_amount, voidTarget.currency ?? order.currency)}</strong>
              {' · '}{voidTarget.received_date}
              {voidTarget.plan_name ? ` · ${voidTarget.plan_name}` : ''}
            </p>
            <p className="workflow-guide">
              作废后这笔钱不再计入「已收」，对应应收期会退回未收/部分回款；
              <strong>原记录、分配和凭证都会保留</strong>，审计能查到谁在什么时候、为什么作废。
            </p>
            {voidTarget.allocations && voidTarget.allocations.length > 0 && (
              <p className="workflow-guide">
                这笔钱原本分到 {voidTarget.allocations.length} 期：
                {voidTarget.allocations
                  .map((a) => `${a.plan_name} ${formatMoney(a.amount_exact ?? a.amount, voidTarget.currency ?? order.currency)}`)
                  .join('；')}
                。作废会把已经分配出去的钱退回未分配。
              </p>
            )}
            <p className="workflow-guide">
              订单取消还要看已签合同和已发货批次，作废回款只解开"钱"这一道。
            </p>
            <TextArea
              rows={3}
              value={voidReason}
              placeholder="例：客户退单 / 金额录错，财务核实后作废"
              maxLength={200}
              onChange={setVoidReason}
            />
            {voidMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="作废未完成" description={voidMutation.error.message} />
            )}
          </div>
        )}
      </Modal>

      <Modal
        width={600}
        className="receivable-plan-modal"
        title="生成应收计划"
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        visible={generateVisible}
        onCancel={() => { if (!generateMutation.isPending) setGenerateVisible(false) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={generateMutation.isPending} onClick={() => setGenerateVisible(false)}>
              {generationError && hasReceivablePlan ? '查看应收计划' : '取消'}
            </Button>
            {!(generationRejected && hasReceivablePlan) && <GuardedButton
              theme="outline"
              action="生成应收计划"
              disabled={generateBlocked.length > 0}
              blockedReasons={generateBlocked}
              loading={generateMutation.isPending}
              onClick={() => generateMutation.mutate()}
            >
              {generationUnconfirmed ? '核对本次生成' : '生成应收计划'}
            </GuardedButton>}
          </div>
        }
      >
        <div className="receivable-picker">
          <p className="receivable-picker-guide">
            按订单总额 <strong>{formatMoney(receivableTotal, order.currency)}</strong> 划分各期应收。
            请核对每期名称、比例和到期日，确认后一次保存全部期次。
          </p>
          {generationError && (
            <Banner
              type={generationRejected ? 'danger' : 'warning'}
              fullMode={false}
              closeIcon={null}
              title={generationUnconfirmed ? '生成结果未确认' : generationRejected ? '应收计划未生成' : '请核对应收计划'}
              description={generationUnconfirmed
                ? receivablesQuery.isFetching
                  ? '正在刷新应收列表，请稍候。'
                  : receivablesQuery.isError
                    ? '应收列表刷新失败。可以用原提交编号再次核对。'
                    : '已刷新应收列表，请先确认是否已生成。再次核对会沿用原提交编号。'
                : generationError.message}
            />
          )}
          <ReceivablePlanPicker
            mode="installments"
            totalAmount={receivableTotal}
            rows={generateRows}
            onRowsChange={setGenerateRows}
            currency={order.currency}
          />
        </div>
      </Modal>

      {newReceivable && (
        <Modal
          width={460}
          title="新增应收期"
          style={{ maxWidth: 'calc(100vw - 32px)' }}
          visible
          onCancel={() => { if (!addReceivableMutation.isPending) setNewReceivable(null) }}
          onOk={() => {
            const name = newReceivable.name.trim()
            if (name && newReceivableDay && validNewReceivableAmount && !orderCancelled) {
              addReceivableMutation.mutate({
                plan_name: name,
                due_date: newReceivableDay,
                amount: paymentMoney(paymentCents(newReceivableAmount)),
              })
            }
          }}
          okText="保存应收期"
          cancelText="取消"
          confirmLoading={addReceivableMutation.isPending}
          okButtonProps={{ disabled: !newReceivable.name.trim() || !newReceivableDay || !validNewReceivableAmount || orderCancelled }}
        >
          <div className="receivable-picker">
            <p className="receivable-picker-guide">
              当前还有 <strong>{formatMoney(paymentMoney(unplannedReceivableCents > 0n ? unplannedReceivableCents : 0n), order.currency)}</strong> 未安排应收期。
            </p>
            <div>
              <FormLabel required>期次名称</FormLabel>
              <Input aria-label="期次名称" value={newReceivable.name} maxLength={64} placeholder="例如尾款"
                disabled={addReceivableMutation.isPending} onChange={(name) => setNewReceivable({ ...newReceivable, name })} />
            </div>
            <div>
              <FormLabel required>应收金额</FormLabel>
              <Input aria-label="应收金额" inputMode="decimal" value={newReceivable.amount}
                disabled={addReceivableMutation.isPending} onChange={(amount) => setNewReceivable({ ...newReceivable, amount })} />
              {newReceivableAmount && !validNewReceivableAmount && (
                <p role="alert" className="receivable-picker-guide">请填写大于 0 且不超过尚未安排金额的数值，最多两位小数。</p>
              )}
            </div>
            <div>
              <FormLabel required><span id="new-receivable-day">应收到期日</span></FormLabel>
              <DatePicker aria-labelledby="new-receivable-day" style={{ width: '100%' }}
                value={newReceivable.date ?? undefined} disabled={addReceivableMutation.isPending}
                onChange={(date) => setNewReceivable({ ...newReceivable, date: date as Date | null })} />
            </div>
            {addReceivableMutation.error && (
              <Banner type="warning" closeIcon={null} description={addReceivableMutation.error.message} />
            )}
          </div>
        </Modal>
      )}

      {dueEdit && (
        <Modal
          width={420}
          title="修改应收到期日"
          visible
          onCancel={() => { if (!dueMutation.isPending) setDueEdit(null) }}
          footer={
            <div className="workflow-modal-actions">
              <Button disabled={dueMutation.isPending} onClick={() => setDueEdit(null)}>取消</Button>
              <GuardedButton
                theme="outline"
                action="保存到期日"
                disabled={!newDueDay || newDueDay === dueEdit.plan.due_date}
                blockedReasons={[newDueDay ? '请选择不同的到期日。' : '请选择新的到期日。']}
                loading={dueMutation.isPending}
                onClick={() => { if (newDueDay) dueMutation.mutate({ planId: dueEdit.plan.id, day: newDueDay }) }}
              >
                保存到期日
              </GuardedButton>
            </div>
          }
        >
          <div className="receivable-picker">
            <p className="receivable-picker-guide">
              <strong>{dueEdit.plan.plan_name}</strong> · 原到期日 {dueEdit.plan.due_date ?? '未填写'}
            </p>
            <div>
              <FormLabel required><span id="receivable-new-due-label">新到期日</span></FormLabel>
              <DatePicker
                aria-labelledby="receivable-new-due-label"
                style={{ width: '100%' }}
                value={dueEdit.date ?? undefined}
                disabled={dueMutation.isPending}
                onChange={date => setDueEdit(current => current ? { ...current, date: date as Date | null } : current)}
              />
            </div>
            <p className="receivable-picker-guide">系统会按新日期判断是否逾期，已分到各期的回款会保留原归属。</p>
            {dueMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} description={dueMutation.error.message} />
            )}
          </div>
        </Modal>
      )}

      {/* 调整回款分配（第十批）：整份替换式提交，原因会进审计 */}
      <AllocationAdjustModal
        // ⚠️ `key` 让"每打开一次就是一次全新挂载"：弹窗内部的编辑状态用惰性初值，
        // 不必在 effect 里 setState（那会多跑一轮渲染，且触发
        // react-hooks/set-state-in-effect）。换一笔回款也会重建，不会串数据。
        key={allocationPayment?.id ?? 'none'}
        visible={allocationPayment !== null}
        payment={allocationPayment}
        plans={receivablesQuery.data ?? []}
        currency={order?.currency}
        canEdit={canPayment}
        onClose={() => setAllocationPayment(null)}
        onSaved={() => {
          paymentsQuery.refetch()
          receivablesQuery.refetch()
        }}
      />

      <Modal
        width={520}
        title={`登记回款：${paymentTarget?.plan_name ?? ''}`}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        visible={Boolean(paymentTarget)}
        onCancel={() => { if (!paymentMutation.isPending) setPaymentTarget(null) }}
        onOk={() => {
          if (!paymentTarget || paymentMutation.isPending) return
          const storageKey = paymentStorageKey(paymentTarget.id)
          if (!storageKey) {
            Toast.warning('登录信息尚未加载，请稍后重试。')
            return
          }
          const pending = readPaymentAttempt(storageKey)
          if (pending) {
            paymentMutation.mutate({ storageKey, payload: pending, retry: true })
            return
          }
          if (paymentRetryRequired) {
            Toast.warning('原提交编号暂时不可用，请先到「回款记录」核对这笔回款。')
            return
          }
          if (!paymentForm.amount.trim() || !Number.isFinite(Number(paymentForm.amount)) || Number(paymentForm.amount) <= 0) {
            Toast.warning('请填写大于 0 的实际到账金额。')
            return
          }
          const receivedDate = calendarDay(paymentForm.date)
          if (!receivedDate) {
            Toast.warning('请选择实际到账日期。')
            return
          }
          const payload: PaymentAttempt = {
            receivable_plan_id: paymentTarget.id,
            received_date: receivedDate,
            received_amount: paymentForm.amount.trim(),
            payment_method: paymentForm.method,
            request_key: newRequestKey(),
          }
          // 必须先保存编号再发请求，刷新时可能还没收到服务端响应。
          try {
            sessionStorage.setItem(storageKey, JSON.stringify(payload))
          } catch {
            Toast.error('浏览器无法保存防重复编号，本次未提交。请允许此页面使用浏览器存储后重试。')
            return
          }
          paymentMutation.mutate({ storageKey, payload, retry: false })
        }}
        confirmLoading={paymentMutation.isPending}
        okText={paymentRetryRequired ? "重试本次登记" : "提交财务确认"}
      >
        <div style={{ display: 'grid', gap: 12 }}>
          {!paymentRetryRequired && registrationExcess && <Banner type="warning" closeIcon={null}
            description={`超过整单未收 ${formatMoney(registrationExcess, order.currency)}。请核对金额，超额到账须凭证和原因才能确认。`} />}
          {paymentRetryRequired && <Banner type="warning" closeIcon={null}
            description="上次登记的结果还未确认。重试会提交原来的金额、日期和方式，已经登记成功的回款只会返回原记录。" />}
          <div style={{ color: 'var(--crm-text-2)', fontSize: 13 }}>
            该节点未收{' '}
            {formatMoney(
              paymentTarget?.remaining_amount_exact ?? paymentTarget?.remaining_amount ?? 0,
              paymentTarget?.currency ?? order.currency,
            )}
          </div>
          <div>
            <FormLabel required>实际到账金额</FormLabel>
            <Input disabled={paymentRetryRequired || paymentMutation.isPending} aria-label="实际到账金额" inputMode="decimal" value={paymentForm.amount}
              onChange={(value) => setPaymentForm({ ...paymentForm, amount: value })} />
          </div>
          <div>
            <FormLabel required>实际到账日期</FormLabel>
            <DatePicker disabled={paymentRetryRequired || paymentMutation.isPending} aria-label="实际到账日期" value={paymentForm.date}
              onChange={(date) => setPaymentForm({ ...paymentForm, date: (date as Date) ?? new Date() })}
              style={{ width: '100%' }} />
          </div>
          <div>
            <FormLabel>收款方式</FormLabel>
            <Select disabled={paymentRetryRequired || paymentMutation.isPending} aria-label="收款方式" value={methodOption.selectValue} onChange={methodOption.onSelect}
              optionList={PAYMENT_METHODS.map((value) => ({ value, label: value }))} style={{ width: '100%' }} />
          </div>
          {methodOption.showInput && (
            <Input
              disabled={paymentRetryRequired || paymentMutation.isPending}
              value={methodOption.inputValue}
              onChange={methodOption.onInput}
              placeholder="请说明是什么收款方式（可不填）"
            />
          )}
          <div style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
            请按实际到账填写。{canPayment ? '提交后可在「回款记录」补传凭证，再确认到账。' : '提交后可在「回款记录」查看进度，财务确认后才计入已收金额。'}
          </div>
        </div>
      </Modal>

      {/* 销售售后申请：业务员只填金额构成、退款登记表和退货数量；收款信息归财务。 */}
      <Modal
        width={860}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title="发起售后"
        visible={returnVisible}
        onCancel={() => { if (!createReturnMutation.isPending) setReturnVisible(false) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={createReturnMutation.isPending} onClick={() => setReturnVisible(false)}>先不提交</Button>
            <GuardedButton
              type="danger"
              theme="outline"
              action="提交售后申请"
              disabled={Boolean(returnSubmitBlocked) || uploadReturnApplicationMutation.isPending}
              blockedReasons={returnSubmitBlocked ? [returnSubmitBlocked] : []}
              loading={createReturnMutation.isPending}
              onClick={() => createReturnMutation.mutate({
                reason_code: returnReasonCode,
                reason: returnReason.trim(),
                goods_refund_amount: returnGoodsAmount.trim(),
                adjustment_amount: returnAdjustmentAmount.trim() || '0',
                adjustment_note: returnAdjustmentNote.trim() || undefined,
                application_attachment_file_id: returnApplicationFile?.id as number,
                return_tracking_no: returnTrackingNo.trim() || undefined,
                return_date: calendarDay(returnDate) ?? undefined,
                remark: returnRemark.trim() || undefined,
                items: returnRequestedItems,
              })}
            >
              提交售后申请
            </GuardedButton>
          </div>
        }
      >
        <div style={{ display: 'grid', gap: 14 }}>
          {createReturnMutation.error && (
            <Banner type="danger" fullMode={false} closeIcon={null} title="提交未完成" description={createReturnMutation.error.message} />
          )}
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 240px), 1fr))', gap: 12 }}>
            <div>
              <FormLabel>客户名称</FormLabel>
              <Input value={order.customer_name ?? '—'} disabled />
            </div>
            <div>
              <FormLabel>申请人</FormLabel>
              <Input value={currentUser?.name ?? currentUser?.username ?? '当前登录人'} disabled />
            </div>
            <div>
              <FormLabel>申请日期</FormLabel>
              <DatePicker
                type="date"
                format="yyyy-MM-dd"
                value={returnDate ?? undefined}
                onChange={(date) => setReturnDate((date as Date) ?? new Date())}
                style={{ width: '100%' }}
              />
            </div>
            <div>
              <FormLabel required>售后类型</FormLabel>
              <Select
                value={returnReasonCode}
                onChange={(value) => setReturnReasonCode(value as typeof returnReasonCode)}
                optionList={[
                  { value: 'customer_rejected', label: '客户拒收' },
                  { value: 'quality_issue', label: '质量问题' },
                  { value: 'wrong_item', label: '发错货' },
                  { value: 'other', label: '其他' },
                ]}
                style={{ width: '100%' }}
              />
            </div>
          </div>

          <div style={{ border: '1px solid var(--crm-border)', borderRadius: 8, padding: 12, display: 'grid', gap: 10 }}>
            <div style={{ fontWeight: 600 }}>退款金额构成</div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 200px), 1fr))', gap: 12 }}>
              <ReturnAmountField label="货款退款" value={returnGoodsAmount} onChange={setReturnGoodsAmount}
                valid={returnGoodsValid} required />
              <ReturnAmountField label="改价 / 其他调整" value={returnAdjustmentAmount} onChange={setReturnAdjustmentAmount}
                valid={returnAdjustmentValid} signed />
            </div>
            <div>
              <FormLabel>调整说明（调整不为 0 时建议填写）</FormLabel>
              <Input value={returnAdjustmentNote} onChange={setReturnAdjustmentNote} placeholder="例如：按双方确认的新单价调整货款" />
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: 12, flexWrap: 'wrap', paddingTop: 4 }}>
              <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                按当前退货数量折算的参考金额：{formatMoney(returnReferenceTotal.toFixed(2), order.currency)}
              </span>
              <span>
                退款总额：<strong style={{ fontSize: 18 }}>
                  {returnTotal !== null
                    ? formatMoney(refundTotalText(returnTotal), order.currency)
                    : '待核对金额'}
                </strong>
              </span>
            </div>
          </div>

          <div>
            <FormLabel>退回物流单号（选填）</FormLabel>
            <Input value={returnTrackingNo} onChange={setReturnTrackingNo} placeholder="客户寄回货物的快递单号" />
          </div>
          <p className="workflow-guide" style={{ margin: 0 }}>
            收款账户和打款方式由财务在「确认退款」时填写，售后申请阶段不用填。
          </p>

          <div>
            <FormLabel required>退款登记表附件</FormLabel>
            <input
              ref={returnApplicationInputRef}
              type="file"
              accept="image/*,.heic,.heif,.pdf,.ofd,.doc,.docx,.xls,.xlsx,.csv"
              style={{ display: 'none' }}
              onChange={(event) => {
                const file = event.target.files?.[0]
                event.target.value = ''
                if (!file) return
                if (file.size > 20 * 1024 * 1024) {
                  Toast.warning('退款登记表不能超过 20 MB')
                  return
                }
                uploadReturnApplicationMutation.mutate(file)
              }}
            />
            {returnApplicationFile ? (
              <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap', padding: '8px 10px', border: '1px solid var(--crm-border)', borderRadius: 6, background: 'var(--crm-bg-2)' }}>
                <div style={{ minWidth: 0, flex: '1 1 220px' }}>
                  <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{returnApplicationFile.file_name}</div>
                  <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{formatAttachmentSize(returnApplicationFile.size)}</div>
                </div>
                <Button size="small" theme="borderless" onClick={() => returnApplicationInputRef.current?.click()}>重新上传</Button>
                <Button size="small" theme="borderless" type="danger" onClick={() => setReturnApplicationFile(null)}>移除</Button>
              </div>
            ) : (
              <Button
                theme="outline"
                loading={uploadReturnApplicationMutation.isPending}
                onClick={() => returnApplicationInputRef.current?.click()}
              >
                选择并上传退款登记表
              </Button>
            )}
            <p className="workflow-guide" style={{ marginTop: 6 }}>
              按售后申请要求必填；支持图片、PDF、Word、Excel，单个文件不超过 20 MB。
            </p>
          </div>

          <div>
            <FormLabel required>售后原因</FormLabel>
            <TextArea
              rows={2}
              maxLength={255}
              placeholder="例如：客户验收发现外箱破损，拒收 3 件"
              value={returnReason}
              onChange={setReturnReason}
            />
          </div>
          <div>
            <FormLabel>备注（选填）</FormLabel>
            <Input value={returnRemark} onChange={setReturnRemark} placeholder="补充说明，可不填" />
          </div>
          <div>
            <FormLabel required>本次退货数量</FormLabel>
            <p className="workflow-guide" style={{ marginBottom: 6 }}>
              按实际收到的产品和数量填写本次申请。后续收到的退货可以另提申请。
              提交后先交主管审核，通过后等业务员/主管确认收到退货，最后财务按总额退款。
            </p>
            <div style={{ maxWidth: '100%', overflowX: 'auto' }}>
            <Table<ReturnableItem>
              size="small"
              pagination={false}
              rowKey="order_item_id"
              dataSource={returnableRows}
              empty="这张订单还没有可退的已发产品"
              columns={[
                {
                  title: '产品 / 规格',
                  render: (_: unknown, row: ReturnableItem) => (
                    <div>
                      {row.sku || '定制件'}
                      <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{row.specification || '-'}</div>
                    </div>
                  ),
                },
                { title: '已发', width: 78, render: (_: unknown, row: ReturnableItem) => row.shipped_quantity_exact },
                { title: '已退', width: 78, render: (_: unknown, row: ReturnableItem) => row.returned_quantity_exact },
                { title: '可退', width: 78, render: (_: unknown, row: ReturnableItem) => row.remaining_quantity_exact },
                {
                  title: '本次数量',
                  width: 130,
                  render: (_: unknown, row: ReturnableItem) => (
                    <InputNumber
                      min={0}
                      max={Number(row.remaining_quantity_exact)}
                      precision={3}
                      value={returnQty[row.order_item_id] ?? ''}
                      disabled={Number(row.remaining_quantity_exact) <= 0}
                      onChange={(value) => setReturnQty((prev) => ({
                        ...prev,
                        [row.order_item_id]: value === null || value === undefined ? '' : String(value),
                      }))}
                      style={{ width: '100%' }}
                    />
                  ),
                },
              ]}
            />
            </div>
          </div>
        </div>
      </Modal>

      {/* 主管审核售后：通过后转确认收到退货；驳回释放可退数量，申请人可改后重提。 */}
      <Modal
        width={580}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`主管审核售后：${reviewTarget?.return_no ?? ''}`}
        visible={Boolean(reviewTarget)}
        onCancel={() => { if (!reviewReturnMutation.isPending) setReviewTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={reviewReturnMutation.isPending} onClick={() => setReviewTarget(null)}>先不审核</Button>
            <GuardedButton
              type={reviewDecision === 'reject' ? 'danger' : 'primary'}
              action={reviewDecision === 'reject' ? '驳回售后' : '通过审核'}
              disabled={!reviewNoteValid}
              blockedReasons={reviewNoteValid ? [] : ['驳回必须写原因（至少 2 个字）']}
              loading={reviewReturnMutation.isPending}
              onClick={() => {
                if (!reviewTarget) return
                reviewReturnMutation.mutate({
                  id: reviewTarget.id,
                  decision: reviewDecision,
                  note: reviewNote.trim() || undefined,
                })
              }}
            >
              {reviewDecision === 'reject' ? '确认驳回' : '确认通过'}
            </GuardedButton>
          </div>
        }
      >
        {reviewTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {reviewReturnMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="审核未完成" description={reviewReturnMutation.error.message} />
            )}
            {reviewTarget.created_by != null && reviewTarget.created_by === currentUser?.id && (
              <Banner
                type="warning"
                fullMode={false}
                closeIcon={null}
                title="这是你自己申请的售后"
                description="可以自己审核；通过后列表会标「本人审核」，审计里也会记录，方便事后查。"
              />
            )}
            <div className="workflow-guide">
              这张售后单有 <strong>{reviewTarget.items.length}</strong> 项退货，
              退款总额 <strong>{formatMoney(reviewTarget.total_amount_exact, reviewTarget.currency)}</strong>
              （货款 {formatMoney(reviewTarget.goods_refund_amount_exact, reviewTarget.currency)}
              {Number(reviewTarget.freight_refund_amount_exact) !== 0
                && ` · 历史运费项 ${formatMoney(reviewTarget.freight_refund_amount_exact, reviewTarget.currency)}`}
              · 调整 {formatMoney(reviewTarget.adjustment_amount_exact, reviewTarget.currency)}）。
              收款账户和打款方式由财务在确认退款时填写。
            </div>
            <div>
              <FormLabel required>审核结果</FormLabel>
              <Select
                value={reviewDecision}
                onChange={(value) => setReviewDecision(value as 'approve' | 'reject')}
                optionList={reviewTarget.received_at ? [
                  { label: '通过复审，货已收到，转财务退款', value: 'approve' },
                ] : [
                  { label: '通过，转确认收到退货', value: 'approve' },
                  { label: '驳回，退给申请人修改', value: 'reject' },
                ]}
              />
            </div>
            <div>
              <FormLabel required={reviewDecision === 'reject'}>审核意见</FormLabel>
              <TextArea rows={2} maxLength={255} value={reviewNote} onChange={setReviewNote}
                placeholder={reviewDecision === 'reject' ? '驳回必须写原因，例如：货还没收到' : '选填，例如：已核对退货照片和金额构成'} />
            </div>
            <p className="workflow-guide">
              {reviewTarget.received_at
                ? '这张单财务已经打回过，货也确认收到了；复审通过后直接回到“待财务退款”，不再重复点收。'
                : '通过后进入“待确认收到退货”，业务员或主管点收后才轮到财务退款。财务不改金额，系统按审核后的总额自动先冲客户未付款，剩余才现金退。驳回后这张单结束，但占用的可退数量会释放，可以重新申请。'}
            </p>
          </div>
        )}
      </Modal>

      {/* 确认收到退货：业务员或主管点收后才允许财务退款。 */}
      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`确认收到退货：${receiveTarget?.return_no ?? ''}`}
        visible={Boolean(receiveTarget)}
        onCancel={() => { if (!confirmReceiveMutation.isPending) setReceiveTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={confirmReceiveMutation.isPending} onClick={() => setReceiveTarget(null)}>先不确认</Button>
            <GuardedButton
              type="primary"
              action="确认收到退货"
              disabled={false}
              blockedReasons={[]}
              loading={confirmReceiveMutation.isPending}
              onClick={() => {
                if (!receiveTarget) return
                confirmReceiveMutation.mutate({
                  id: receiveTarget.id,
                  note: receiveNote.trim() || undefined,
                  trackingNo: receiveTrackingNo.trim() || undefined,
                })
              }}
            >
              确认已收到货
            </GuardedButton>
          </div>
        }
      >
        {receiveTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {confirmReceiveMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="确认收货失败" description={confirmReceiveMutation.error.message} />
            )}
            <div className="workflow-guide">
              请核对以下产品和数量。确认后，这张售后单交财务结算。
            </div>
            <Table
              size="small"
              rowKey="id"
              pagination={false}
              dataSource={receiveTarget.items}
              columns={[
                {
                  title: '产品 / 规格',
                  render: (_, item) => (
                    <div>{item.sku || '定制件'}{item.specification && <div>{item.specification}</div>}</div>
                  ),
                },
                { title: '本次退货数量', dataIndex: 'quantity_exact', width: 130 },
              ]}
            />
            <div>
              <FormLabel>退回物流单号</FormLabel>
              <Input value={receiveTrackingNo} onChange={setReceiveTrackingNo} placeholder="客户寄回货物的快递单号" />
            </div>
            <div>
              <FormLabel>收货备注（选填）</FormLabel>
              <TextArea rows={2} maxLength={255} value={receiveNote} onChange={setReceiveNote}
                placeholder="例如：实收 3 件，外箱破损，已拍照留档" />
            </div>
          </div>
        )}
      </Modal>

      {/* 仅历史旧单：没有金额的 pending 单由财务补总额；新售后不允许财务改金额。 */}
      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`补历史退货总额：${amountTarget?.return_no ?? ''}`}
        visible={Boolean(amountTarget)}
        onCancel={() => { if (!updateReturnAmountMutation.isPending) setAmountTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={updateReturnAmountMutation.isPending} onClick={() => setAmountTarget(null)}>暂不处理</Button>
            <GuardedButton
              type="primary"
              action="保存退款总额"
              disabled={!amountDraftValid}
              blockedReasons={
                !amountDraftValid
                  ? ['请填写退款总额（大于 0，最多两位小数；历史单兼容）']
                  : []
              }
              loading={updateReturnAmountMutation.isPending}
              onClick={() => {
                if (!amountTarget) return
                updateReturnAmountMutation.mutate({
                  id: amountTarget.id,
                  amount: Number(amountDraft),
                  note: amountNote.trim() || undefined,
                })
              }}
            >
              保存退款总额
            </GuardedButton>
          </div>
        }
      >
        {amountTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {updateReturnAmountMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="金额未保存" description={updateReturnAmountMutation.error.message} />
            )}
            <div className="workflow-guide">
              当前退款总额：<strong>{formatMoney(amountTarget.settled_goods_amount_exact, amountTarget.currency)}</strong>。
              这是历史旧单的补金额入口，只适用于还没有金额的“pending”单；新售后金额由申请人填、主管审核，财务不能改。
            </div>
            <div>
              <FormLabel required>退款总额（历史单兼容）</FormLabel>
              <Input
                inputMode="decimal"
                value={amountDraft}
                onChange={setAmountDraft}
                placeholder="例如 1000.00"
                suffix="元"
              />
            </div>
            <div>
              <FormLabel>修改说明（选填）</FormLabel>
              <TextArea rows={2} maxLength={255} value={amountNote} onChange={setAmountNote}
                placeholder="例如：财务核对后按客户确认金额调整" />
            </div>
            <p className="workflow-guide">
              保存后会写审计；已退款/已结算后不能再改。新单请驳回让申请人重提，不要在这里改金额。
            </p>
          </div>
        )}
      </Modal>

      {/* 财务退回修改：财务只写原因退回，不改金额；业务员/主管改完重新交主管复审。 */}
      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`财务退回修改：${financeReturnTarget?.return_no ?? ''}`}
        visible={Boolean(financeReturnTarget)}
        onCancel={() => { if (!financeReturnMutation.isPending) setFinanceReturnTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={financeReturnMutation.isPending} onClick={() => setFinanceReturnTarget(null)}>先不退</Button>
            <GuardedButton
              type="primary"
              action="退回修改"
              disabled={!financeReturnReasonValid}
              blockedReasons={!financeReturnReasonValid ? ['请填写打回原因（至少 2 个字）'] : []}
              loading={financeReturnMutation.isPending}
              onClick={() => {
                if (!financeReturnTarget) return
                financeReturnMutation.mutate({
                  id: financeReturnTarget.id,
                  reason: financeReturnReason.trim(),
                })
              }}
            >
              确认退回修改
            </GuardedButton>
          </div>
        }
      >
        {financeReturnTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {financeReturnMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="退回未完成" description={financeReturnMutation.error.message} />
            )}
            <div className="workflow-guide">
              售后单 <strong>{financeReturnTarget.return_no}</strong>，退款总额
              <strong>{formatMoney(financeReturnTarget.total_amount_exact, financeReturnTarget.currency)}</strong>。
              退回后原单和收货记录都保留，业务员或主管只改退款金额，再交主管复审；货已收过，复审通过后不再重复确认收货。
            </div>
            <div>
              <FormLabel required>打回原因</FormLabel>
              <TextArea rows={3} maxLength={255} value={financeReturnReason} onChange={setFinanceReturnReason}
                placeholder="例如：金额与实收数量不一致 / 退款登记表金额不符" />
            </div>
            <p className="workflow-guide">
              财务不能在这里直接改金额。原因会进审计，并显示在退货记录里，业务员改完重新审核。
            </p>
          </div>
        )}
      </Modal>

      {/* 财务打回后修改退款金额：只有申请人本人或主管能改，改完重新交主管复审。 */}
      <Modal
        width={680}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`修改退款金额：${revisionTarget?.return_no ?? ''}`}
        visible={Boolean(revisionTarget)}
        onCancel={() => { if (!reviseReturnAmountMutation.isPending) setRevisionTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={reviseReturnAmountMutation.isPending} onClick={() => setRevisionTarget(null)}>先不改</Button>
            <GuardedButton
              type="primary"
              action="提交主管复审"
              disabled={Boolean(revisionBlockedReason)}
              blockedReasons={revisionBlockedReason ? [revisionBlockedReason] : []}
              loading={reviseReturnAmountMutation.isPending}
              onClick={() => {
                if (!revisionTarget) return
                reviseReturnAmountMutation.mutate({
                  id: revisionTarget.id,
                  goods: revisionGoodsAmount.trim(),
                  adjustment: revisionAdjustmentAmount.trim() || '0',
                  adjustmentNote: revisionAdjustmentNote.trim() || undefined,
                  note: revisionNote.trim() || undefined,
                })
              }}
            >
              保存并提交复审
            </GuardedButton>
          </div>
        }
      >
        {revisionTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {reviseReturnAmountMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="修改未完成" description={reviseReturnAmountMutation.error.message} />
            )}
            {Number(revisionTarget.freight_refund_amount_exact) !== 0 && (
              <Banner type="info" fullMode={false} closeIcon={null}
                title="本次重新核算退款金额"
                description={`旧申请里的历史运费项 ${formatMoney(revisionTarget.freight_refund_amount_exact, revisionTarget.currency)} 将从本次退款中剔除。`} />
            )}
            {revisionTarget.finance_return_reason && (
              <Banner
                type="warning"
                fullMode={false}
                closeIcon={null}
                title="财务打回原因"
                description={revisionTarget.finance_return_reason}
              />
            )}
            <div className="workflow-guide">
              这张单的货已经确认收到（{revisionTarget.received_at ? formatBeijingTime(revisionTarget.received_at) : '已确认'}）。
              修改金额后状态回到“待主管审核”；复审通过会直接回到“待财务退款”，不再重复点收。
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 190px), 1fr))', gap: 12 }}>
              <ReturnAmountField label="货款退款" value={revisionGoodsAmount} onChange={setRevisionGoodsAmount}
                valid={revisionGoodsValid} required />
              <ReturnAmountField label="改价 / 其他调整" value={revisionAdjustmentAmount} onChange={setRevisionAdjustmentAmount}
                valid={revisionAdjustmentValid} signed />
            </div>
            <div>
              <FormLabel>调整说明</FormLabel>
              <Input value={revisionAdjustmentNote} onChange={setRevisionAdjustmentNote} placeholder="例如：按实收 7 件重算 / 客户承担折损" />
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: 12, flexWrap: 'wrap' }}>
              <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>
                原审核金额：{formatMoney(revisionTarget.total_amount_exact, revisionTarget.currency)}
              </span>
              <span>
                修改后总额：<strong style={{ fontSize: 18 }}>
                  {revisionTotal !== null
                    ? formatMoney(refundTotalText(revisionTotal), revisionTarget.currency)
                    : '待核对金额'}
                </strong>
              </span>
            </div>
            <p className="workflow-guide" style={{ margin: 0 }}>
              收款账户和打款方式由财务在「确认退款」时填写；这里只改退款金额。
            </p>
            <div>
              <FormLabel>修改说明（选填）</FormLabel>
              <TextArea rows={2} maxLength={255} value={revisionNote} onChange={setRevisionNote}
                placeholder="例如：已按实收 7 件重算，客户确认 70 元" />
            </div>
            <p className="workflow-guide">
              保存后原金额、修改说明和财务打回原因都会进审计；财务不能自己改金额，必须由业务员或主管改完再审核。
            </p>
          </div>
        )}
      </Modal>

      {/* 财务确认退款：新单金额已审核，系统自动先冲欠款、剩余现金退；历史抵扣单只补登记现金退款。 */}
      <Modal
        width={600}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={refundIsLegacyOffset
          ? `登记现金退款：${refundTarget?.return_no ?? ''}`
          : `财务确认退款：${refundTarget?.return_no ?? ''}`}
        visible={Boolean(refundTarget)}
        onCancel={() => {
          if (!settleReturnMutation.isPending && !refundReturnMutation.isPending) setRefundTarget(null)
        }}
        footer={
          <div className="workflow-modal-actions">
            <Button
              disabled={settleReturnMutation.isPending || refundReturnMutation.isPending || refundAttachmentBusy}
              onClick={() => setRefundTarget(null)}
            >
              暂不处理
            </Button>
            {refundIsLegacyOffset ? (
              <GuardedButton
                type="danger"
                theme="outline"
                action="登记退款"
                disabled={Boolean(settleBlockedReason) || refundAttachmentBusy}
                blockedReasons={
                  settleBlockedReason
                    ? [settleBlockedReason]
                    : refundAttachmentBusy
                      ? ['退款附件正在处理，请稍候']
                      : []
                }
                loading={refundReturnMutation.isPending}
                onClick={() => {
                  if (refundTarget) {
                    refundReturnMutation.mutate({
                      id: refundTarget.id,
                      reference: refundReference.trim(),
                    })
                  }
                }}
              >
                登记实际退款
              </GuardedButton>
            ) : (
              <GuardedButton
                action="确认退款"
                disabled={Boolean(settleBlockedReason) || refundAttachmentBusy}
                blockedReasons={
                  settleBlockedReason
                    ? [settleBlockedReason]
                    : refundAttachmentBusy
                      ? ['退款附件正在处理，请稍候']
                      : []
                }
                loading={settleReturnMutation.isPending}
                onClick={() => {
                  if (!refundTarget || !settlementPreview || settleBlockedReason) return
                  settleReturnMutation.mutate({
                    id: refundTarget.id,
                    expectedOffset: settlementPreview.offset_exact,
                    expectedCash: settlementPreview.cash_exact,
                    reference: settleExpectedCash > 0 ? refundReference.trim() : undefined,
                    paymentMethod: settlePaymentMethod.trim() || undefined,
                    receivingAccount: settleReceivingAccount.trim() || undefined,
                    note: settleNote.trim() || undefined,
                  })
                }}
              >
                确认退款
              </GuardedButton>
            )}
          </div>
        }
      >
        {refundTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {refundIsLegacyOffset
              ? refundReturnMutation.error && (
                  <Banner type="danger" fullMode={false} closeIcon={null} title="登记未完成" description={refundReturnMutation.error.message} />
                )
              : settleReturnMutation.error && (
                  <Banner type="danger" fullMode={false} closeIcon={null} title="退款未完成" description={settleReturnMutation.error.message} />
                )}
            {refundIsLegacyOffset ? (
              <div className="workflow-guide">
                这张是历史“已抵扣客户未付款”的售后单：已抵扣
                <strong>{formatMoney(refundTarget.offset_amount_exact, refundTarget.currency)}</strong>，
                本次现金退款
                <strong>{formatMoney(refundTarget.refund_amount_exact, refundTarget.currency)}</strong>。
                仅在款项实际支付后登记；登记后不能再改金额，也不能作废。
              </div>
            ) : (
              <>
                {settlementPreviewQuery.isError && (
                  <div role="alert">
                    {settlementPreviewQuery.error.message}
                    <Button size="small" theme="borderless" loading={settlementPreviewQuery.isFetching}
                      onClick={() => void settlementPreviewQuery.refetch()}>重试</Button>
                  </div>
                )}
                {settlementHasGap && (
                  <div role="alert">
                    应收计划还差 {formatMoney(settlementPreview?.receivable_gap_exact, refundTarget.currency)} 才能完成本次抵扣。
                    <Button size="small" theme="borderless" onClick={() => {
                      setRefundTarget(null)
                      jumpToTab('receivables')
                    }}>查看应收计划</Button>
                  </div>
                )}
                <div style={{
                  display: 'grid',
                  gap: 8,
                  padding: 12,
                  border: '1px solid var(--crm-border)',
                  borderRadius: 8,
                  background: 'var(--crm-bg-2)',
                }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                    <span>退款总额（已审核）</span>
                    <strong>{formatMoney(settlementPreview?.total_exact ?? refundTarget.total_amount_exact, refundTarget.currency)}</strong>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, fontSize: 12, color: 'var(--crm-text-3)' }}>
                    <span>
                      货款 {formatMoney(refundTarget.goods_refund_amount_exact, refundTarget.currency)}
                      · 调整 {formatMoney(refundTarget.adjustment_amount_exact, refundTarget.currency)}
                    </span>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                    <span>客户当前未付款</span>
                    <span>{formatMoney(settlementPreview?.unreceived_exact, refundTarget.currency)}</span>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                    <span>系统自动抵扣未付款</span>
                    <strong>{formatMoney(settlementHasGap ? null : settlementPreview?.offset_exact, refundTarget.currency)}</strong>
                  </div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                    <span>剩余现金退给客户</span>
                    <strong style={{ color: settleExpectedCash > 0 ? 'var(--crm-error)' : undefined }}>
                      {formatMoney(settlementHasGap ? null : settlementPreview?.cash_exact, refundTarget.currency)}
                    </strong>
                  </div>
                </div>
                <div className="workflow-guide">
                  系统按订单当前欠款自动先冲未付款，剩余才现金退；财务不改金额、不手选抵扣。
                  收款账户和打款方式由财务在这里按实际打款填写。
                </div>
                <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 240px), 1fr))', gap: 12 }}>
                  <div>
                    <FormLabel required={settleExpectedCash > 0}>退款打款方式</FormLabel>
                    <Select
                      value={settlePaymentMethod}
                      onChange={(value) => setSettlePaymentMethod(value as string)}
                      optionList={[
                        { value: '线下转账', label: '线下转账' },
                        { value: '银行转账', label: '银行转账' },
                        { value: '支付宝', label: '支付宝' },
                        { value: '微信', label: '微信' },
                        { value: '其他', label: '其他' },
                      ]}
                      style={{ width: '100%' }}
                    />
                  </div>
                  <div>
                    <FormLabel required={settleExpectedCash > 0}>收款账户</FormLabel>
                    <Input
                      value={settleReceivingAccount}
                      onChange={setSettleReceivingAccount}
                      maxLength={128}
                      placeholder="客户收款账号 / 开户行 / 支付宝账号"
                    />
                  </div>
                </div>
              </>
            )}
            <div>
              <FormLabel required={refundIsLegacyOffset ? Number(refundTarget.refund_amount_exact) > 0 : settleExpectedCash > 0}>
                退款流水 / 凭证说明
              </FormLabel>
              <Input
                value={refundReference}
                onChange={setRefundReference}
                maxLength={128}
                placeholder="例如：银行转账 20261125001"
              />
            </div>
            {!refundIsLegacyOffset && (
              <div>
                <FormLabel>退款备注（选填）</FormLabel>
                <TextArea
                  rows={2}
                  maxLength={255}
                  value={settleNote}
                  onChange={setSettleNote}
                  placeholder="例如：客户未付尾款，退款先抵欠款"
                />
              </div>
            )}
            <div>
              <FormLabel>退款附件（选填）</FormLabel>
              <input
                ref={refundAttachmentInputRef}
                type="file"
                accept="image/*,.heic,.heif,.pdf,.ofd,.doc,.docx,.xls,.xlsx,.csv,.txt,.zip"
                style={{ display: 'none' }}
                onChange={(event) => {
                  const file = event.target.files?.[0]
                  // 清空 value：否则连续选同一个文件不会再触发 onChange。
                  event.target.value = ''
                  if (!file) return
                  if (file.size > 20 * 1024 * 1024) {
                    Toast.warning('退款附件不能超过 20 MB')
                    return
                  }
                  uploadRefundAttachmentMutation.mutate({ id: refundTarget.id, file })
                }}
              />
              {refundTarget.refund_attachment_file_id ? (
                <div style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 12,
                  flexWrap: 'wrap',
                  padding: '8px 10px',
                  border: '1px solid var(--crm-border)',
                  borderRadius: 6,
                  background: 'var(--crm-bg-2)',
                }}>
                  <div style={{ minWidth: 0, flex: '1 1 220px' }}>
                    <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {refundTarget.refund_attachment_file_name ?? '退款附件'}
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
                      {formatAttachmentSize(refundTarget.refund_attachment_file_size)}
                    </div>
                  </div>
                  <Button
                    size="small"
                    theme="borderless"
                    onClick={() => {
                      void downloadReturnRefundAttachment(
                        refundTarget.id,
                        refundTarget.refund_attachment_file_name ?? `退款附件-${refundTarget.return_no}`,
                      ).catch((error: Error) => Toast.error(error.message || '退款附件下载失败'))
                    }}
                  >
                    下载
                  </Button>
                  <Button
                    size="small"
                    theme="borderless"
                    type="danger"
                    loading={deleteRefundAttachmentMutation.isPending}
                    onClick={() => deleteRefundAttachmentMutation.mutate(refundTarget.id)}
                  >
                    删除
                  </Button>
                </div>
              ) : (
                <Button
                  theme="outline"
                  loading={uploadRefundAttachmentMutation.isPending}
                  onClick={() => refundAttachmentInputRef.current?.click()}
                >
                  选择并上传
                </Button>
              )}
              <p className="workflow-guide" style={{ marginTop: 6 }}>
                可上传银行回单、转账截图、客户签收单等；支持图片、PDF、Word、Excel，单个文件不超过 20 MB。
                附件仅用于核对，不改变退款金额。
              </p>
            </div>
          </div>
        )}
      </Modal>

      {/* 取消还没处理的退货登记：释放可退数量，不动钱。 */}
      <Modal
        width={480}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`取消退货登记：${cancelReturnTarget?.return_no ?? ''}`}
        visible={Boolean(cancelReturnTarget)}
        onCancel={() => { if (!cancelReturnMutation.isPending) setCancelReturnTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={cancelReturnMutation.isPending} onClick={() => setCancelReturnTarget(null)}>保留</Button>
            <GuardedButton
              type="danger"
              theme="outline"
              action="取消退货登记"
              disabled={!cancelReturnReasonValid}
              blockedReasons={cancelReturnReasonValid ? [] : ['请填写取消原因（至少 2 个字）']}
              loading={cancelReturnMutation.isPending}
              onClick={() => {
                if (cancelReturnTarget) cancelReturnMutation.mutate({ id: cancelReturnTarget.id, reason: cancelReturnReason.trim() })
              }}
            >
              确认取消
            </GuardedButton>
          </div>
        }
      >
        {cancelReturnTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {cancelReturnMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="取消失败" description={cancelReturnMutation.error.message} />
            )}
            <div className="workflow-guide">取消后这批数量会释放，可以重新登记；财务已处理的不能走这里，只能作废。</div>
            <div>
              <FormLabel required>取消原因</FormLabel>
              <TextArea rows={2} maxLength={255} value={cancelReturnReason} onChange={setCancelReturnReason}
                placeholder="例如：客户又把货留下了" />
            </div>
          </div>
        )}
      </Modal>

      {/* 作废已处理的退货：新流程只释放可退数量；历史抵扣单按原快照恢复应收；已退款不能作废。 */}
      <Modal
        width={520}
        style={{ maxWidth: 'calc(100vw - 32px)' }}
        title={`作废退货：${voidReturnTarget?.return_no ?? ''}`}
        visible={Boolean(voidReturnTarget)}
        onCancel={() => { if (!voidReturnMutation.isPending) setVoidReturnTarget(null) }}
        footer={
          <div className="workflow-modal-actions">
            <Button disabled={voidReturnMutation.isPending} onClick={() => setVoidReturnTarget(null)}>保留</Button>
            <GuardedButton
              type="danger"
              theme="outline"
              action="作废退货"
              disabled={!voidReturnReasonValid}
              blockedReasons={voidReturnReasonValid ? [] : ['请填写作废原因（至少 2 个字）']}
              loading={voidReturnMutation.isPending}
              onClick={() => {
                if (voidReturnTarget) voidReturnMutation.mutate({ id: voidReturnTarget.id, reason: voidReturnReason.trim() })
              }}
            >
              确认作废
            </GuardedButton>
          </div>
        }
      >
        {voidReturnTarget && (
          <div style={{ display: 'grid', gap: 12 }}>
            {voidReturnMutation.error && (
              <Banner type="danger" fullMode={false} closeIcon={null} title="作废未完成" description={voidReturnMutation.error.message} />
            )}
            <div className="workflow-guide">
              作废后释放本单占用的可退数量；历史“抵扣客户未付款”的退货单会按原记录恢复应收。若退款已实际支付，不允许作废，需线下处理。
            </div>
            <div>
              <FormLabel required>作废原因</FormLabel>
              <TextArea rows={2} maxLength={255} value={voidReturnReason} onChange={setVoidReturnReason}
                placeholder="例如：退错订单，重新登记" />
            </div>
          </div>
        )}
      </Modal>
    </div>
  )
}
