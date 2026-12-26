import { create } from 'zustand'
import { api, ApiError } from '../../shared/api/client'
import { currentAuthEpoch, useAuthStore } from '../../shared/store/auth'
import { queryClient } from '../../shared/query-client'
import { orderErrorMessage } from './orderValidation'

export type Receipt = {
  delivery_method?: string
  crm_label_missing?: boolean
  wms_co_id?: string
  warehouse_status?: 'matched' | 'mismatch' | 'pending'
  actual_warehouses?: string[]
  review_status?: string; observed_order_id?: string; manual_amount?: string; manual_method?: string; so_id: string; order_id?: string; carrier_mismatch?: boolean; staff_name?: string; order_name_verified?: boolean; staff_mismatch?: boolean; staff_verified?: boolean; quick?: boolean; monthly?: boolean
}

type Reference = { quoteId: number; versionId: number; quoteNo: string; path: string }
type Task = Reference & {
  epoch: number
  started: number
  stage: 'sending' | 'checking' | 'confirmed' | 'review' | 'unknown' | 'rejected'
  message: string
  orderId?: string
  onlineNo?: string
}

export const useOrderTasks = create<{ tasks: Task[] }>(() => ({ tasks: [] }))
export const inFlight = (task: Task) => task.stage === 'sending' || task.stage === 'checking'

function guardLeave(event: BeforeUnloadEvent) {
  event.preventDefault()
  event.returnValue = ''
}
useOrderTasks.subscribe(({ tasks }) => {
  if (tasks.some(inFlight)) window.addEventListener('beforeunload', guardLeave)
  else window.removeEventListener('beforeunload', guardLeave)
})
useAuthStore.subscribe((state, prev) => {
  if (state.token !== prev.token || state.user?.id !== prev.user?.id || useOrderTasks.getState().tasks.some(t => t.epoch !== currentAuthEpoch())) {
    useOrderTasks.setState({ tasks: [] })
  }
})


export function dismissOrder(task: Task) {
  if (!inFlight(task)) useOrderTasks.setState(({ tasks }) => ({ tasks: tasks.filter(t => t !== task) }))
}

function result(receipt: Receipt): Pick<Task, 'stage' | 'message' | 'orderId' | 'onlineNo'> {
  if (!receipt.order_id) return { stage: 'unknown', onlineNo: receipt.so_id, message: receipt.review_status || '尚未核实聚水潭单号，请回查原单' }
  const warnings = [
    receipt.wms_co_id && receipt.warehouse_status !== 'matched' &&
      (receipt.warehouse_status === 'mismatch' ? '发货仓库不一致' : '发货仓库待确认'),
    receipt.carrier_mismatch && '快递公司不一致',
    receipt.crm_label_missing && '未返回 CRM 标签',
    receipt.staff_mismatch ? '业务员不一致' : receipt.order_name_verified && !receipt.staff_verified && '业务员待确认',
  ].filter(Boolean)
  const verified = [receipt.monthly && '月结标签', receipt.quick && '快速支付', receipt.manual_amount && '手工付款',
    receipt.warehouse_status === 'matched' && '发货仓库'].filter(Boolean)
  return {
    stage: warnings.length ? 'review' : 'confirmed', orderId: receipt.order_id, onlineNo: receipt.so_id,
    message: warnings.length ? warnings.join('、') + '，请核对原单' : verified.length ? '已核对' + verified.join('、') : '聚水潭已接单',
  }
}

// 请求归属于当前登录会话。收货地址、电话和付款明细不进入任务列表或本地存储。
export function startOrder(ref: Reference, payload?: Record<string, unknown>, onCreated?: (id: string) => void) {
  const { quoteId, versionId, quoteNo, path } = ref
  const previous = useOrderTasks.getState().tasks.find(t => t.quoteId === quoteId)
  if (previous && (inFlight(previous) || (payload && previous.stage === 'unknown'))) return false
  const task: Task = {
    quoteId, versionId, quoteNo, path, started: Date.now(), epoch: currentAuthEpoch(),
    stage: payload ? 'sending' : 'checking',
    message: payload ? '正在提交并核对聚水潭订单' : '正在回查原单',
  }
  useOrderTasks.setState(({ tasks }) => ({ tasks: [task, ...tasks.filter(t => t.quoteId !== quoteId)] }))
  function finish(update: Partial<Task>) {
    if (task.epoch !== currentAuthEpoch() || !useOrderTasks.getState().tasks.includes(task)) return
    const done = { ...task, ...update }
    useOrderTasks.setState(({ tasks }) => ({ tasks: tasks.map(t => t === task ? done : t) }))
    for (const queryKey of [['quote-version', versionId], ['quote-versions', quoteId], ['quote-jst-orders', versionId],
      ['quote-order-submission', path], ['quotes'], ['customer-quotes']]) {
      void queryClient.invalidateQueries({ queryKey })
    }
    if (done.orderId) {
      void queryClient.invalidateQueries({ queryKey: ['jst-orders'] })
      void queryClient.invalidateQueries({ queryKey: ['jst-order-detail', String(done.orderId)] })
      if (payload) onCreated?.(String(done.orderId))
    }
  }
  // 写单只发一次。超时或回执不完整时仅允许主动回查。
  void api.post<Receipt>(payload ? path : path + '/recheck', payload ?? {}, { timeout: 120000 })
    .then(receipt => finish(result(receipt)))
    .catch(error => {
      const rejected = error instanceof ApiError && (
        (payload && [400, 422].includes(error.status ?? 0)) ||
        (!payload && error.message === '这个报价版本没有待回查的订单')
      )
      finish({
        stage: rejected ? 'rejected' : 'unknown',
        message: rejected ? (payload ? orderErrorMessage(error.message) : '未查到提交记录，请先核对报价和聚水潭原单') :
          error instanceof ApiError && error.status && error.status < 500 ? error.message : '未收到明确回执，请回查原单',
      })
    })
  return true
}
