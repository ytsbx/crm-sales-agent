import type { PricingSkuOption } from '../../shared/api/pricing'

/** 选中 SKU 在输入框里显示的短标签：名称 + 编码，不带图片/价格。 */
export function skuSelectedLabel(sku: PricingSkuOption): string {
  const title = (sku.name || sku.product_name || '未命名产品').trim()
  return `${title}${sku.sku_code ? `（编码：${sku.sku_code}）` : ''}`
}
