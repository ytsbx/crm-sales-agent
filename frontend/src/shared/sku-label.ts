/** 报价选项只显示 SKU 名称和编码，避免重复拼接系列名与规格。 */
export function quoteSkuLabel(sku: { name?: string | null; product_name?: string | null; sku_code?: string | null }): string {
  const name = sku.name?.trim() || sku.product_name?.trim() || '未命名产品'
  return sku.sku_code ? `${name}（${sku.sku_code}）` : name
}

/** 面向业务人员：名称、规格优先；编码仅辅助区分及搜索。 */
export function skuLabel(sku: {
  product_name?: string | null
  name?: string | null
  specification?: string | null
  sku_code?: string | null
}): string {
  const normalized = [sku.product_name, sku.name, sku.specification]
    .map((value) => value?.replace(/\s+/g, ' ').trim())
    .filter((value): value is string => Boolean(value))
  const unique = [...new Set(normalized)]
  const parts = unique
    // 产品名和规格常常已经被完整写进 SKU 名称里，再拼一遍会变成
    // 「中空板箱 · 中空板箱 · 600×400 · 600×400」。只保留更完整的那一项。
    .filter((part, index) => part.length < 3 || !unique.some((other, otherIndex) =>
      otherIndex !== index && other.length > part.length && other.includes(part)))
  const title = parts.join(' · ') || '未命名产品'
  return sku.sku_code ? `${title}（编码：${sku.sku_code}）` : title
}
