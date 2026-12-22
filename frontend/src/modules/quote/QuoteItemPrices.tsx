import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Image, Input } from '@douyinfe/semi-ui'
import { getBusinessPrices, lookupPrice, type PricingSkuOption } from '../../shared/api/pricing'
import { formatUnitPrice } from '../../shared/components/money'
import { requiredQuantityText } from '../../shared/number-input'
import { useAuthStore } from '../../shared/store/auth'

import { quoteSkuLabel } from '../../shared/sku-label'
import { previewLine } from './quoteLinePreview'

export function LinePreview({quantity, price, cost}: {quantity: string; price: string; cost?: string}) {
  const line = previewLine(quantity, price, cost)
  if (!line) return null
  return <div className="quote-line-preview">
    <span>商品金额 <b>¥{line.amount}</b></span>
    {line.gain != null && <>
      <span>单件毛利 <b data-loss={line.loss}>¥{line.gain}</b></span>
      <span>毛利率 <b data-loss={line.loss}>{line.rate}%</b></span>
    </>}
  </div>
}

export default function QuoteItemPrices({ preview, distributionPricing, includesTax, sku, customerId, quantity, value, onChange }: {
  preview?: boolean
  distributionPricing?: boolean
  includesTax?: boolean
  sku?: PricingSkuOption
  customerId?: number
  quantity: string
  value?: string
  onChange: (value: string) => void
}) {
  const userId = useAuthStore((state) => state.user?.id)
  let validQuantity: string | undefined
  try { validQuantity = requiredQuantityText(quantity) } catch { /* 数量未填完时不查价。 */ }
  const business = useQuery({
    queryKey: ['quote-item-business-prices', userId, sku?.id],
    queryFn: () => getBusinessPrices(sku!.id),
    enabled: Boolean(sku),
  })
  const applicable = useQuery({
    queryKey: ['quote-item-applicable-price', userId, customerId, sku?.id, validQuantity],
    queryFn: () => lookupPrice({ customer_id: customerId!, sku_id: sku!.id, quantity: validQuantity! }),
    enabled: Boolean(sku && customerId && validQuantity),
  })
  const result = applicable.data
  const cny = !result?.currency || result.currency === 'CNY'
  const rawDefaultPrice = cny && result?.status === 'ok'
    ? result.unit_price_exact ?? String(result.unit_price ?? '') : ''
  const defaultPrice = rawDefaultPrice.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
  const specialPrice = result?.source === 'customer_specific' && defaultPrice !== '' ? defaultPrice : null
  const price = value?.trim() || (distributionPricing ? '' : defaultPrice)
  const cost = business.data?.cost_price_visible && !business.isError &&
    (!business.data.cost_price_currency || business.data.cost_price_currency === 'CNY')
    ? business.data.cost_price : undefined
  const displayPrice = (price: number | string | null | undefined) =>
    price == null ? '未维护' : formatUnitPrice(price, 'CNY')
  const businessText = (price: number | null | undefined, currency?: string | null) => {
    if (business.isPending) return '读取中…'
    if (business.isError) return '读取失败'
    if (currency && currency !== 'CNY') return '仅支持人民币'
    return displayPrice(price)
  }

  return <>
    <div className="qie-field qie-field-price">
      <span className="qie-field-label">{distributionPricing ? (includesTax ? '含税含运单价（元）' : '含运单价（元）') : includesTax ? '含税单价（元）' : '报价单价（元）'}</span>
      <Input aria-label={distributionPricing ? '含运单价（元）' : '报价单价（元）'} placeholder={distributionPricing ? '含基础运费' : '按适用价带入，可修改'}
        value={value ?? (distributionPricing ? '' : defaultPrice)} onChange={onChange} />
    </div>
    {sku && <div className="qie-product-preview">
      <div className="qie-product-image" key={sku.source_image_url || sku.id}>
        {sku.source_image_url
          ? <Image src={sku.source_image_url} referrerPolicy="no-referrer" alt={sku.name || sku.product_name || '产品图片'} width={68} height={68}
              style={{ objectFit: 'contain' }} />
          : <span>暂无图片</span>}
      </div>
      <div className={`qie-reference-prices${specialPrice != null ? ' has-special' : ''}`}>
        {preview && <strong className="quote-selected-product">{quoteSkuLabel(sku)}</strong>}
        <div className="qie-reference-price">
          <span>基本售价</span>
          <strong>{businessText(business.data?.factory_price, business.data?.factory_price_currency)}</strong>
        </div>
        {specialPrice != null && <div className="qie-reference-price is-special">
          <span>客户特殊价</span>
          <strong>{displayPrice(specialPrice)}</strong>
        </div>}
        {business.data?.cost_price_visible && <div className="qie-reference-price">
          <span>出厂价（成本价）</span>
          <strong>{businessText(business.data?.cost_price, business.data?.cost_price_currency)}</strong>
        </div>}
        {applicable.isError && <div role="alert">{applicable.error.message}
          {applicable.error.message.includes('冲突') && <Link to={applicable.error.message.includes('特殊价') ? '/prices?tab=customer-prices' : '/prices?tab=rules'}>查看冲突规则</Link>}
        </div>}
        <p className="qie-reference-note">
          {applicable.isError || business.isError
            ? <button type="button" className="crm-text-action" onClick={() => { void applicable.refetch(); void business.refetch() }}>重新读取价格</button>
            : !cny ? '仅支持人民币'
            : distributionPricing ? '以上价格仅供参考，请填写约定的含运单价'
            : !customerId ? '先选择客户，再匹配价格'
            : !validQuantity ? '请填写有效数量'
            : value?.trim() ? '已手动填写，清空后按适用价取价'
            : applicable.isPending ? '正在匹配价格…'
            : !defaultPrice || Number(defaultPrice) <= 0 ? '暂无适用售价，请手填给客户的报价单价'
            : (specialPrice ? '按客户特殊价' : result?.source === 'level' ? '按客户等级价' : '按基本售价') +
              (value === '' ? '取价 ¥' + defaultPrice : '自动带入，可修改')}
        </p>
        {preview && business.data?.cost_price_visible && business.data.cost_price == null &&
          <div className="quote-cost-alert">缺少出厂价，请联系产品负责人在聚水潭补齐成本价，等同步后再确认报价。</div>}
        {preview && cny && <LinePreview quantity={quantity} price={price}
          cost={cost == null || distributionPricing || includesTax ? undefined : String(cost)}/>}
      </div>
    </div>}
  </>
}
