import { useSearchParams } from 'react-router-dom'

import PageHeader from '../../shared/components/PageHeader'
import ExpressFreightPanel from './ExpressFreightPanel'

export default function LogisticsPage() {
  const [searchParams] = useSearchParams()
  const skuId = Number(searchParams.get('sku_id'))
  const initialSkuId = Number.isSafeInteger(skuId) && skuId > 0 ? skuId : undefined

  return (
    <div className="page-container">
      <PageHeader title="物流试算" subtitle="按实际外包装比较快递参考价，最终以承运商账单为准" />
      <ExpressFreightPanel key={initialSkuId} initialSkuId={initialSkuId} initialQuantity={searchParams.get('quantity') ?? undefined} />
    </div>
  )
}
