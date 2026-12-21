// Labels describe what the caller can see. Absence never proves non-payment.
export function amountGap(row: {
  has_order_snapshot: boolean
  order_snapshot_restricted?: boolean
  unsupported_currency?: boolean
}) {
  if (row.unsupported_currency) return '仅支持人民币'
  if (row.order_snapshot_restricted) return '原单受限'
  return row.has_order_snapshot ? '缺应付金额' : '未取得原单应付'
}

export function paymentGap(issues: string[], field: 'due' | 'paid') {
  if (issues.some(i => i.includes('币种不支持'))) return '仅支持人民币'
  if (issues.some(i => i.includes('关联不明确'))) return '订单关联待核'
  if (issues.some(i => i.includes('拆单尚未核对'))) return '拆单待核对'
  if (field === 'paid' && issues.some(i => i.includes('拆单实付异常'))) return '拆单实付异常'
  return field === 'due' ? '应付金额待核' : '实付金额待核'
}

type Margin = {
  net: string | null
  product_gross?: string | null
  service_only?: boolean
  count?: number
  service_count?: number
  net_missing?: number
}

export function marginGap(row: Margin, actual: boolean) {
  if (row.service_only || (row.count != null && row.service_count === row.count)) return '—'
  if (actual && row.product_gross != null) return '待运费结算'
  if (row.net == null) return row.net_missing ? `${row.net_missing} 单净额待核` : '销售净额待核'
  return '商品成本待核'
}
