import { Banner, Button } from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../shared/api/client'

interface Plan {
  selected: number
  history: number
  buyers: number
  distributors: number
  unkeyed: number
  version: string
}

export function useCustomerClaim(ids: number[]) {
  const query = useQuery({
    queryKey: ['customer-claim-preview', ids],
    queryFn: () => api.post<Plan>('/shipments/customer-claim/preview', { ids }),
    enabled: ids.length > 0,
    retry: false,
    gcTime: 0,
    refetchOnWindowFocus: false,
  })
  const plan = query.data
  const ready = !!plan && !query.isFetching && !query.isError && ids.length > 0
  async function confirm(payload: {
    customer_id: number
    sales_owner_id: number | null
    preserve_sales_owner: boolean
  }) {
    if (!ready || !plan) throw new Error('请先核对关联范围')
    try {
      return await api.post<{ done: number; backfilled: number }>('/shipments/customer-claim/confirm',
        { ...payload, ids, version: plan.version })
    } catch (error) {
      void query.refetch()
      throw error
    }
  }
  const label = plan?.distributors && plan.buyers ? '买家或分销商' : plan?.distributors ? '分销商' : '买家'
  const notice = query.isError
    ? <Banner type="warning" closeIcon={null} description={<>{query.error.message || '无法核对关联范围'}
        <Button size="small" theme="borderless" onClick={() => void query.refetch()}>重试</Button></>} />
    : <Banner type="info" closeIcon={null} description={ready && plan ? <>
        <strong>本次关联 {plan.selected + plan.history} 批出库</strong>
        <div>已选 {plan.selected} 批，另有 {plan.history} 批未关联的历史出库。已有客户的记录保持不变</div>
        {!!(plan.buyers || plan.distributors) && <div>确认后，相同{label}编号的后续订单将自动关联到该客户</div>}
        {!!plan.unkeyed && <div>其中 {plan.unkeyed} 批缺少编号，仅关联所选记录</div>}
      </> : '正在核对历史出库数量…'} />
  const compactNotice = query.isError ? notice : (
    <div className="jst-orders-claim-scope" role="status">
      {ready && plan ? <>
        <strong>本次关联 {plan.selected + plan.history} 批出库</strong>
        {plan.history > 0 && <div>已选 {plan.selected} 批，另含 {plan.history} 批未关联客户的历史出库。已有归属不变</div>}
        {!!(plan.buyers || plan.distributors) && <div>同一{label}的后续订单将自动关联{plan.buyers > 0 && '，多人共用的账号请勿认领'}</div>}
        {!!plan.unkeyed && <div>其中 {plan.unkeyed} 批缺少编号，仅关联所选记录</div>}
      </> : '正在核对关联范围…'}
    </div>
  )
  return { ready, confirm, notice, compactNotice, version: plan?.version, refresh: query.refetch }
}
