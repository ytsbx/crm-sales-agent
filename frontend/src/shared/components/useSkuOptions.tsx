import { useMemo } from 'react'
import type { PricingSkuOption } from '../api/pricing'
import { quoteSkuLabel, skuLabel } from '../sku-label'
import { ProductChoice } from './ProductChoice'

const windowed = { itemSize: 76, height: 304 }

// 选项随目录变化，录入数量、价格或备注时无需重建几千个图片节点。
export function useSkuOptions(skus: PricingSkuOption[] | undefined, compact = false) {
  return useMemo(() => {
    const label = compact ? quoteSkuLabel : skuLabel
    const optionList = (skus ?? []).map(sku => ({
      value: sku.id,
      label: <ProductChoice src={sku.source_image_url} references={sku.reference_images}>{label(sku)}</ProductChoice>,
    }))
    return optionList.length > 100
      ? { optionList, virtualize: windowed, dropdownClassName: 'crm-sku-window' }
      : { optionList }
  }, [skus, compact])
}
