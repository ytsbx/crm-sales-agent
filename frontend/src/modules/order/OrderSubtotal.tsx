import { formatMoney } from '../../shared/components/money'

type Field = 'net' | 'product_gross' | 'gross'
export type PartialTotals = Partial<Record<Field | `${Field}_known`, string | null>
  & Record<`${Field}_missing`, number>>

export function subtotal(row: PartialTotals, field: Field) {
  const known = row[`${field}_known`]
  const missing = row[`${field}_missing`]
  if (row[field] != null || known == null || !missing) return null
  return <span style={{display:'inline-grid', gap:2}}>
    <span>已核 {formatMoney(known, 'CNY')}</span>
    <small className="drp-muted">{missing} 单待核实</small>
  </span>
}
