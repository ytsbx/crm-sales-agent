import { useSearchParams } from 'react-router-dom'
import PageHeader from '../../shared/components/PageHeader'
import { usePermissions } from '../../shared/hooks/permissions'
import SectionCard from '../../shared/components/SectionCard'
import JstReceivables from './JstReceivables'

export default function OrderListPage() {
  const { can } = usePermissions()
  const [params] = useSearchParams()
  if (!can('payment:view')) return <p className="workflow-guide">当前账号没有查看回款的权限。</p>
  return <div className="page-container">
    <PageHeader title="回款中心" subtitle="待收按聚水潭整单应付减实付计算，分批出库只计一次。" />
    <SectionCard><JstReceivables key={params.get('order') ?? ''} canViewOrder={can('order:view')} /></SectionCard>
  </div>
}
