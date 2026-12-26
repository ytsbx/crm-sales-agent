import type { QueryClient } from '@tanstack/react-query'

// 即使请求超时，服务器也可能已经完成认领。重新读取归属，不自动重提。
export function refreshClaimViews(client: QueryClient) {
  for (const key of [
    'shipment-claim-queue', 'shipment-related', 'shipment-board', 'shipment-board-drill',
    'shipment-detail', 'analysis-board', 'sales-planning', 'sales-plans', 'purchase-signals',
    'jst-orders', 'jst-distributors', 'jst-receivables', 'customers', 'customer',
    'customer-product-sales', 'customer-transaction-prices',
  ]) void client.invalidateQueries({ queryKey: [key] })
}

export function claimMessage(done: number, backfilled: number, unconfirmed: number) {
  const history = backfilled ? `，同时关联历史出库单 ${backfilled} 张` : ''
  const pending = unconfirmed ? `。另有 ${unconfirmed} 张未确认结果，请核对最新归属` : ''
  return `已认领 ${done} 张${history}${pending}`
}
