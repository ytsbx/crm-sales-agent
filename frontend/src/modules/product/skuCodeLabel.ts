import type { Sku } from '../../shared/types'

export function skuCodeLabel(sku: Pick<Sku, 'crm_code' | 'sku_code'>) {
  return (sku.crm_code === undefined ? sku.sku_code : sku.crm_code) || '未维护'
}
