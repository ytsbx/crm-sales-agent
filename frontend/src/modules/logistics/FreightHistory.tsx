import type { FreightSelection } from './ExpressFreightPanel'
import { useState } from 'react'
import { Button, Input } from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { formatMoney } from '../../shared/components/money'
import { useDebouncedValue } from '../../shared/use-debounced-value'

type Bill = {
  order_no: string | null
  waybill_no: string | null
  date: string | null
  bill_date_label: string | null
  match_method: string | null
  sku_code: string
  quantity: number
  package_quantity: string | null
  volume: string | null
  origin: string | null
  total: string
  billed_carrier: string
  billed_company?: string | null
  dispatch_carrier: string | null
  source_row: number
  mixed_items?: { sku_code: string; quantity: number }[]
}

type Projection =
  | { status: 'need_volume' }
  | { status: 'outside_volume_range'; volume: number; max_volume: number }
  | { status: 'estimated'; volume: number; volume_source: string; route_level: string; route_samples: number
      packing_samples: number; amount: number; lower: number; upper: number; extrapolated: boolean }

type History = { available: boolean; records: Bill[]; companies?: string[]; projection?: Projection | null }

export default function FreightHistory({ skuId, origin, province, city, quantity, userId, packedVolume, projectionAvailable, onApply }: {
  skuId?: number; origin: string; province: string; city: string; quantity: string; userId?: number; packedVolume?: number; projectionAvailable: boolean; onApply?: (selection: FreightSelection) => void
}) {
  const [companyChoice, setCompanyChoice] = useState<{ key: string; value: string }>()
  const companyKey = JSON.stringify([skuId, origin, province, city, Number(quantity)])
  const company = companyChoice?.key === companyKey ? companyChoice.value : ''
  const [volumeInput, setVolumeInput] = useState<{ key: string; text: string }>()
  const volumeKey = `${skuId}-${quantity}`
  const typedVolume = volumeInput?.key === volumeKey ? volumeInput.text : ''
  const validVolume = !typedVolume || (/^\d+(?:\.\d{1,6})?$/.test(typedVolume) && Number(typedVolume) > 0 && Number(typedVolume) <= 100_000)
  const currentVolume = typedVolume && validVolume ? Number(typedVolume) : packedVolume
  const count = Number(quantity)
  const ready = Boolean(skuId && city && /^\d+(?:\.0{1,3})?$/.test(quantity) && count > 0 && count <= 1_000_000)
  const params = ready
    ? new URLSearchParams({ sku_id: String(skuId), origin, province, city, quantity: String(count), ...(company ? { company } : {}), ...(currentVolume && currentVolume <= 100_000 ? { volume_m3: String(currentVolume) } : {}) }).toString()
    : ''
  const debouncedParams = useDebouncedValue(params)
  const current = ready && params === debouncedParams
  const history = useQuery({
    queryKey: ['freight-history', userId, debouncedParams],
    queryFn: () => api.get<History>(`/logistics/freight-history?${debouncedParams}`),
    enabled: current,
    retry: false,
  })
  const data = current ? history.data : undefined
  const companies = data?.companies ?? (company ? [company] : [])
  if (data && !data.available) return <p>尚未接入汇馨恒辉物流对账表。</p>
  const singleBills = data?.records.filter(bill => !bill.mixed_items?.length) ?? []
  const mixedBills = data?.records.filter(bill => bill.mixed_items?.length) ?? []

  const projection = validVolume ? data?.projection : undefined
  return <>
    {projectionAvailable && ready && !history.isError && <section className="freight-history freight-projection" aria-label="大件物流估算">
      <div className="freight-result-heading"><h3>大件物流估算</h3><span>汇馨恒辉物流对账 · 综合估算</span></div>
      <label className="freight-projection-volume"><span>本次总方数（m³）</span>
        <Input aria-label="本次总方数" inputMode="decimal" value={typedVolume}
          onChange={text => setVolumeInput({ key: volumeKey, text })}
          placeholder={packedVolume ? `按箱规算得 ${Number(packedVolume.toFixed(6)) || '<0.000001'}` : '有实际方数可填'} />
      </label>
      {validVolume && (!current || history.isPending) && <p className="freight-hint" role="status">正在更新物流预估…</p>}
      {!validVolume && <p className="freight-hint" role="status">请输入大于 0 的总方数，最多保留六位小数。</p>}
      {projection?.status === 'need_volume' && <p className="freight-hint">这个商品缺少可用的装箱资料。填入整票总方数后，可按目的地估算。</p>}
      {projection?.status === 'outside_volume_range' && <p className="freight-hint">预计 {projection.volume} m³，超出历史账单的覆盖范围，请向物流询价。</p>}
      {projection?.status === 'estimated' && <>
        <strong className="freight-projection-amount">{formatMoney(projection.lower, 'CNY')} – {formatMoney(projection.upper, 'CNY')}</strong>
        <p className="freight-hint">
          {projection.volume} m³ · {typedVolume ? '本次填写的总方数' : packedVolume ? '按本次包装计算' : projection.volume_source}
          {projection.packing_samples > 0 && `（${projection.packing_samples} 笔）`}
          {' · '}{projection.route_level}{projection.route_samples > 0 && `（${projection.route_samples} 笔）`}
        </p>
        {onApply && !projection.extrapolated && projection.route_samples > 0 && projection.amount > 0 &&
          <Button onClick={() => onApply({ amount: projection.amount, source: '汇馨恒辉物流对账 · 综合估算' })}>
            使用估算值 {formatMoney(projection.amount, 'CNY')}
          </Button>}
        {projection.extrapolated && <p className="freight-hint">本次方数超出历史常见范围，参考范围已放宽。</p>}
        <p className="freight-hint">历史账单多未记录发货地。各物流公司的实际费用可在下方查历史账单。</p>
      </>}
    </section>}
    <section className="freight-history" aria-label="历史运费">
    <div className="freight-result-heading"><h3>历史运费</h3><span>汇馨恒辉物流对账 · 整票金额</span></div>
    {companies.length > 0 && <label className="freight-company-filter">
      <span>账单物流公司</span>
      <select value={company} onChange={event => setCompanyChoice({ key: companyKey, value: event.target.value })}>
        <option value="">全部物流公司</option>
        {companies.map(name => <option key={name} value={name}>{name}</option>)}
      </select>
    </label>}
    {!ready && <p className="freight-hint">选商品、填写数量并选择目的地，查看相近的出货账单。</p>}
    {ready && (!current || history.isPending) && <p className="freight-hint" role="status">正在查找历史账单…</p>}
    {current && history.isError && <p className="freight-hint" role="status">历史账单读取失败。<button type="button" className="freight-history-retry" onClick={() => void history.refetch()}>重新读取</button></p>}
    {data?.records.length === 0 && <p className="freight-hint" role="status">{company ? '该物流公司暂无匹配账单。' : '暂无同商品、同目的城市且数量接近的账单。'}</p>}
    {singleBills.map(bill => <BillDetails key={`${params}-${bill.source_row}`} bill={bill} city={city} onApply={onApply} />)}
    {Boolean(singleBills.length) && <p className="freight-hint">仅供报价参考。核对本次装箱、方数和送货条件后向物流确认。</p>}
    {Boolean(mixedBills.length) && <section className="freight-history" aria-label="混装账单">
      <div className="freight-result-heading"><h3>混装账单</h3><span>费用为整车或整票合计</span></div>
      <p className="freight-hint">同票还发了其他商品，以下运费包含全部商品。</p>
      {mixedBills.map(bill => <BillDetails key={`${params}-${bill.source_row}`} bill={bill} city={city} />)}
    </section>}
    </section>
  </>
}

function BillDetails({ bill, city, onApply }: { bill: Bill; city: string; onApply?: (selection: FreightSelection) => void }) {
  const isMixed = Boolean(bill.mixed_items?.length)
  return <div className="freight-bill-row">
    <details className="freight-history-bill">
      <summary>
        <span><strong>{bill.billed_company || bill.billed_carrier || '物流公司未记录'} · {city} · {isMixed && '所选商品 ' }{bill.quantity} 件</strong><small>{bill.date ?? bill.bill_date_label ?? '日期未记录'} · {bill.order_no ? `内部订单 ${bill.order_no}` : `账单第 ${bill.source_row} 行`}</small></span>
        <span className="freight-history-amount">{isMixed && '整票 '}{formatMoney(Number(bill.total).toFixed(2), 'CNY')}</span>
        <span className="freight-history-show">查看账单</span>
        <span className="freight-history-hide">收起账单</span>
      </summary>
      <dl>
        <div><dt>商品编码</dt><dd>{bill.sku_code}</dd></div>
        {isMixed && <div><dt>整票商品</dt><dd>{bill.mixed_items?.map(item =>
          <span key={item.sku_code} style={{ display: 'block' }}>{item.sku_code} · {item.quantity} 件</span>
        )}</dd></div>}
        <div><dt>账单数量</dt><dd>{bill.package_quantity || '未记录'}</dd></div>
        <div><dt>实际方数</dt><dd>{bill.volume ? `${bill.volume} m³` : '未记录'}</dd></div>
        <div><dt>发货地</dt><dd>{bill.origin || '未核实'}</dd></div>
        {bill.waybill_no && <div><dt>物流单号</dt><dd>{bill.waybill_no}</dd></div>}
        <div><dt>账单物流原文</dt><dd>{bill.billed_carrier}</dd></div>
        {bill.dispatch_carrier && bill.dispatch_carrier !== bill.billed_carrier &&
          <div><dt>发货单备注</dt><dd>{bill.dispatch_carrier}（实际承运商待核实）</dd></div>}
        {bill.match_method && <div><dt>商品匹配</dt><dd>{bill.match_method}</dd></div>}
        <div><dt>账单来源</dt><dd>汇馨恒辉物流对账 · 合并汇总第 {bill.source_row} 行</dd></div>
      </dl>
    </details>
    {onApply && !isMixed && Number(bill.total) > 0 && <Button size="small" theme="borderless"
      onClick={() => onApply({ amount: bill.total, source: `汇馨恒辉对账第 ${bill.source_row} 行 · ${bill.billed_company ?? bill.billed_carrier} · ${bill.quantity} 件` })}>
      使用此运费
    </Button>}
  </div>
}
