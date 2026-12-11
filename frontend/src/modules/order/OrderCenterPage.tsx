import { useSearchParams } from 'react-router-dom'

import JstOrdersPage from './JstOrdersPage'
import OrderListPage from './OrderListPage'

export default function OrderCenterPage() {
  const [params] = useSearchParams()
  const section = params.get('section')

  // 独立「出货台账 / 出货业绩」页面已取消：批次明细并进订单详情的出货记录页签，
  // 昨日业绩本来就在工作台；旧 section 参数一律回落到订单中心。
  if (section === 'crm' || params.has('tab')) return <OrderListPage />
  return <JstOrdersPage />
}
