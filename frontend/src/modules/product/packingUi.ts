import type { QueryClient } from '@tanstack/react-query'
import type { Sku } from '../../shared/types'

export function refreshPacking(cache: QueryClient) {
  return Promise.all(['packing-impact', 'sku-overview', 'product-skus', 'product-inventory',
    'product-bundles', 'product-bundle', 'express-freight-packaging']
    .map(key => cache.invalidateQueries({queryKey: [key]})))
}

export function canBatchPacking(sku: Sku) {
  return !sku.jst_bundle_code && sku.status === 'active' && (sku.jst_enabled == null || sku.jst_enabled === 1)
}

export function packingClearMessage(sku: Sku, group: 'bulk' | 'carton' | 'carton_qty') {
  const label = {bulk:'内箱', carton:'外箱', carton_qty:'装箱数'}[group]
  const source = sku.packing_sources?.[group]
  return source ? label + '已恢复跟随主品 ' + source : label + '已清空'
}

export function impactText(rows?: {bundle:boolean}[] | null) {
  if(!rows?.length) return ''
  const count = rows.filter(r=>r.bundle).length
  return [count && count+' 个组合', rows.length>count && (rows.length-count)+' 个同款单品'].filter(Boolean).join('、')
}
