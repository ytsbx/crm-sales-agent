import StatusDot from '../../shared/components/StatusDot'
import type { Sku } from '../../shared/types'

export default function SkuStatusDot({ sku }: { sku: Pick<Sku, 'jst_enabled' | 'status'> }) {
  switch (sku.jst_enabled) {
    case 1: return <StatusDot label="启用" tone="green" />
    case 0: return <StatusDot label="备用" tone="amber" />
    case -1: return <StatusDot label="禁用" />
    default: return sku.status === 'active'
      ? <StatusDot label="在售" tone="green" />
      : <StatusDot label="停用" />
  }
}
