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
    <PageHeader title="回款中心" subtitle="仅列出已核实的待收款项，输入原订单号可查询付款记录" />
    <SectionCard><JstReceivables key={params.get('order') ?? ''} canViewOrder={can('order:view')} /></SectionCard>
  </div>
}
