import { useSearchParams } from 'react-router-dom'

import ShipmentBoardPage from '../shipment/ShipmentBoardPage'
import ShipmentLedgerPage from '../shipment/ShipmentLedgerPage'
import JstOrdersPage from './JstOrdersPage'
import OrderListPage from './OrderListPage'

export default function OrderCenterPage() {
  const [params] = useSearchParams()
  const section = params.get('section')

  if (section === 'shipments') return <ShipmentLedgerPage />
  if (section === 'performance') return <ShipmentBoardPage />
  if (section === 'crm' || params.has('tab')) return <OrderListPage />
  return <JstOrdersPage />
}
