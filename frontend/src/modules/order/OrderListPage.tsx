import { useSearchParams } from 'react-router-dom'
import PageHeader from '../../shared/components/PageHeader'
import { usePermissions } from '../../shared/hooks/permissions'
import SectionCard from '../../shared/components/SectionCard'
import JstReceivables from './JstReceivables'

export default function OrderListPage() {
  const { can } = usePermissions()
  const [params] = useSearchParams()
  if (!can('payment:view')) return <p className="workflow-guide">当前账号没有查看回款的权限</p>
  return <div className="page-container">
    <PageHeader title="回款中心" subtitle="查看全部已出库的线下订单和报价转单（含当天），月结以财务收款标记为准" />
    <SectionCard><JstReceivables key={params.get('order') ?? ''} canViewOrder={can('order:view')} /></SectionCard>
  </div>
}
