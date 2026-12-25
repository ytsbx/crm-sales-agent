import { displayVolume } from './freight-volume'
import FreightInquiry, { type Trial } from './FreightInquiry'
import type { FreightSelection } from './ExpressFreightPanel'
import { useState } from 'react'
import { Button } from '@douyinfe/semi-ui'
import { IconComment, IconInbox, IconInfoCircle, IconList } from '@douyinfe/semi-icons'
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
  province: string
  city: string
  origin: string | null
  total: string
  billed_carrier: string
  billed_company?: string | null
  dispatch_carrier: string | null
  source_row: number
  mixed_items?: { sku_code: string; quantity: number }[]
}

type Projection =
  | { status: 'need_volume' | 'origin_mismatch' }
  | { status: 'outside_volume_range'; volume: number; max_volume: number }
  | { status: 'estimated'; packages_used?: number | null; origin?: string | null; volume: number; volume_source: string; route_level: string; route_samples: number
      route_volume_bounds?: [number, number] | null; outside_route_volume?: boolean | null
      packing_samples: number; amount: number; lower: number; upper: number; extrapolated: boolean }

type History = { available: boolean; records: Bill[]; companies?: string[]; projection?: Projection | null }

export default function FreightHistory({ quoteTrial, skuId, origin, province, city, quantity, userId, packedVolume, grossKg, packageCount, unit, historyAvailable = true, projectionAvailable, onApply }: {
  quoteTrial?: Trial; grossKg?: number; packageCount?: number; unit: string; historyAvailable?: boolean
  skuId?: number; origin: string; province: string; city: string; quantity: string; userId?: number; packedVolume?: number; projectionAvailable: boolean; onApply?: (selection: FreightSelection) => void
}) {
  const [companyChoice, setCompanyChoice] = useState<{ key: string; value: string }>()
  const companyKey = JSON.stringify([skuId, origin, province, city, Number(quantity)])
  const company = companyChoice?.key === companyKey ? companyChoice.value : ''
  const count = Number(quantity)
  const ready = Boolean(skuId && city && /^\d+(?:\.0{1,3})?$/.test(quantity) && count > 0 && count <= 1_000_000)
  const params = ready
    ? new URLSearchParams({ sku_id: String(skuId), origin, province, city, quantity: String(count), ...(company ? { company } : {}), ...(packedVolume && packedVolume <= 100_000 ? { volume_m3: String(packedVolume),
        ...(packageCount && packageCount <= 100_000 ? { package_count: String(packageCount) } : {}) } : {}) }).toString()
    : ''
  const debouncedParams = useDebouncedValue(params)
  const current = ready && params === debouncedParams
  const history = useQuery({
    queryKey: ['freight-history', userId, debouncedParams],
    queryFn: () => api.get<History>(`/logistics/freight-history?${debouncedParams}`),
    enabled: current && historyAvailable,
    retry: false,
  })
  const data = current ? history.data : undefined
  const companies = data?.companies ?? (company ? [company] : [])

  const singleBills = data?.records.filter(bill => !bill.mixed_items?.length) ?? []
  const matchedCarriers = [...new Set(singleBills.filter(b => b.origin === origin && b.city === city && b.province === province)
    .map(b => b.billed_company || b.billed_carrier).filter(Boolean))]
  const mixedBills = data?.records.filter(bill => bill.mixed_items?.length) ?? []

  const projection = !history.isError && !history.isFetching ? data?.projection : undefined
  const volume = packedVolume && packedVolume > 0
    ? Number(packedVolume.toFixed(6)) : undefined
  const inquiry = skuId && city && /^\d+(?:\.\d{1,3})?$/.test(quantity) && count > 0 && count <= 1_000_000 &&
    (unit !== '件' || Number.isInteger(count))
    ? <FreightInquiry quoteTrial={quoteTrial} key={JSON.stringify([userId, skuId, origin, province, city, quantity, packageCount, volume])}
        skuId={skuId} userId={userId} origin={origin} province={province} city={city} unit={unit}
        quantity={quantity} grossKg={grossKg} packages={packageCount} volume={volume && volume <= 100000 ? volume : undefined}
        reference={volume && projection?.status === 'estimated' ? [projection.lower, projection.upper] : undefined} />
    : <section className="freight-history freight-card freight-inquiry" aria-label="物流询价">
        <div className="freight-result-heading">
          <h3><span className="ds-head"><span className="ds-icon is-sm tone-purple"><IconComment size="small" /></span><span className="ds-head-title">物流询价</span></span></h3>
        </div>
        <p className="freight-hint freight-inquiry-hint">选好商品、数量和目的城市后，可选填物流询价</p>
      </section>
  if (!historyAvailable || data?.available === false) return <>
    {inquiry}
    <section className="freight-history freight-card freight-unavailable-card" aria-label="线下大件物流试算">
      <div className="freight-result-heading">
        <h3><span className="ds-head"><span className="ds-icon is-sm tone-orange"><IconInbox size="small" /></span><span className="ds-head-title">线下大件物流试算</span></span></h3>
        <span>汇馨恒辉物流对账</span>
      </div>
      <div className="freight-placeholder-body">
        <span className="ds-icon tone-gray"><IconInfoCircle size="small" /></span>
        <div>
          <strong>尚未接入汇馨恒辉物流对账表</strong>
          <p className="freight-hint">接入账单后可按体积、线路和历史样本给出整票参考区间</p>
        </div>
      </div>
    </section>
  </>
  return <>
    {projectionAvailable && ready && !history.isError && <section className="freight-history freight-projection freight-card" aria-label="线下大件物流试算">
      <div className="freight-result-heading">
        <h3><span className="ds-head"><span className="ds-icon is-sm tone-orange"><IconInbox size="small" /></span><span className="ds-head-title">线下大件物流试算</span></span></h3>
        <span>{projection?.status === 'estimated' && projection.packages_used
        ? `按体积、线路和 ${projection.packages_used} 包估算` : '按体积和线路估算'}</span></div>
      <div className="freight-projection-volume" aria-live="polite">
        <span>总体积 <strong>{packedVolume ? displayVolume(packedVolume) : '待补尺寸'}</strong></span>
        <span>总毛重 <strong>{grossKg ? grossKg + ' kg' : '—'}</strong></span>
      </div>
      {matchedCarriers.length > 0 && <span className="freight-hint">匹配账单承运商 · {matchedCarriers.join('、')}</span>}
      {(!current || history.isPending) && <p className="freight-hint" role="status">正在更新物流预估…</p>}
      {projection?.status === 'origin_mismatch' && <p className="freight-hint">缺少{origin}仓已核实的历史账单，请向物流公司询价</p>}
      {projection?.status === 'need_volume' && <p className="freight-hint">请补齐外包装尺寸</p>}
      {projection?.status === 'outside_volume_range' && <p className="freight-hint">预计 {displayVolume(projection.volume)}，超出历史账单的覆盖范围，请向物流询价</p>}
      {projection?.status === 'estimated' && <>
        <strong className="freight-projection-amount">{formatMoney(projection.lower, 'CNY')} – {formatMoney(projection.upper, 'CNY')}</strong>
        <p className="freight-hint">
          {packedVolume ? '采用本次包装体积' : `${displayVolume(projection.volume)} · ${projection.volume_source}`}
          {projection.packing_samples > 0 && `（${projection.packing_samples} 笔）`}
          {' · '}{projection.route_level}{projection.route_samples > 0 && `（${projection.route_samples} 笔）`}
        </p>
        <p className="freight-hint" role="status">
          {projection.origin ? `${projection.origin}仓发往${city}` : '发货仓未核实'} · {projection.route_samples === 0
            ? '当地样本不足，借用其他地区估算，请先询价'
            : projection.outside_route_volume && projection.route_volume_bounds
              ? `本次超出${projection.route_level === '本市样本' ? city : province}历史范围（${projection.route_volume_bounds.map(displayVolume).join('–')}），请先询价`
              : projection.extrapolated
                ? '本次方数超出历史范围，请先询价'
                : projection.route_level === '省内样本'
                  ? '本市样本不足，按省内账单估算，请核对送货条件'
                  : '整票参考区间，请核对送货条件'}
        </p>
      </>}
    </section>}
    {inquiry}
    <section className="freight-history freight-card" aria-label="历史运费">
    <div className="freight-result-heading">
      <h3><span className="ds-head"><span className="ds-icon is-sm tone-blue"><IconList size="small" /></span><span className="ds-head-title">历史运费</span></span></h3>
      <span>汇馨恒辉物流对账 · 整票金额</span>
    </div>
    {companies.length > 0 && <label className="freight-company-filter">
      <span>账单物流公司</span>
      <select value={company} onChange={event => setCompanyChoice({ key: companyKey, value: event.target.value })}>
        <option value="">全部物流公司</option>
        {companies.map(name => <option key={name} value={name}>{name}</option>)}
      </select>
    </label>}
    {!ready && <p className="freight-hint">选商品、填写数量并选择目的地，查看相近的出货账单</p>}
    {ready && (!current || history.isPending) && <p className="freight-hint" role="status">正在查找历史账单…</p>}
    {current && history.isError && <p className="freight-hint" role="status">历史账单读取失败<button type="button" className="freight-history-retry" onClick={() => void history.refetch()}>重新读取</button></p>}
    {data?.records.length === 0 && <p className="freight-hint" role="status">{company ? '该物流公司暂无匹配账单' : '暂无匹配账单'}</p>}
    {singleBills.map(bill => {
      const matches = bill.origin === origin && bill.province === province &&
        bill.city === city && bill.quantity === count
      return <BillDetails key={`${params}-${bill.source_row}`} bill={bill} city={city}
        onApply={matches ? onApply : undefined} />
    })}
    {Boolean(singleBills.length) && <p className="freight-hint">仅供报价参考。核对本次装箱、方数和送货条件后向物流确认</p>}
    {Boolean(mixedBills.length) && <section className="freight-history freight-mixed" aria-label="混装账单">
      <div className="freight-result-heading"><h3><span className="ds-head"><span className="ds-icon is-sm tone-purple"><IconComment size="small" /></span><span className="ds-head-title">混装账单</span></span></h3><span>费用为整车或整票合计</span></div>
      <p className="freight-hint">同票还发了其他商品，以下运费包含全部商品</p>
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
        <span><strong>{bill.billed_company || bill.billed_carrier || '物流公司未记录'} · {city} · {isMixed && '所选商品 ' }{bill.quantity} 件</strong><small>{bill.origin ? `${bill.origin}仓` : '发货仓未核实'} · {bill.date ?? bill.bill_date_label ?? '日期未记录'} · {bill.order_no ? `内部订单 ${bill.order_no}` : `账单第 ${bill.source_row} 行`}</small></span>
        <span className="freight-history-amount">{isMixed && '整票 '}{formatMoney(Number(bill.total).toFixed(2), 'CNY')}</span>
        <span className="freight-history-show">查看账单</span>
        <span className="freight-history-hide">收起账单</span>
      </summary>
      <dl>
        <div><dt>商品编码</dt><dd>{bill.sku_code}</dd></div>
        {isMixed && <div><dt>整票商品</dt><dd>{bill.mixed_items?.map(item =>
          <span key={item.sku_code} style={{ display: 'block' }}>{item.sku_code} · {item.quantity} 件</span>
        )}</dd></div>}
        <div><dt>整票包裹数</dt><dd>{bill.package_quantity || '未记录'}</dd></div>
        <div><dt>实际方数</dt><dd>{bill.volume ? displayVolume(bill.volume) : '未记录'}</dd></div>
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
