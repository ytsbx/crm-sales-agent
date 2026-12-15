import { Navigate, useSearchParams } from 'react-router-dom'
import JstOrdersPage from './JstOrdersPage'

export default function OrderCenterPage() {
  const [params] = useSearchParams()
  const tab = params.get('tab')
  if (tab === 'payments') return <Navigate replace to="/receivables?tab=payments" />
  if (tab === 'receivables' || tab === 'jst-receivables') return <Navigate replace to="/receivables" />
  return <JstOrdersPage />
}
