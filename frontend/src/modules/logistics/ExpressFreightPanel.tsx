import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Input, Select } from '@douyinfe/semi-ui'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { formatMoney } from '../../shared/components/money'
import { api } from '../../shared/api/client'
import { listSkusForPricing } from '../../shared/api/pricing'
import { quoteSkuLabel } from '../../shared/sku-label'
import { optionMatcher } from '../../shared/components/optionMatch'
import SectionCard from '../../shared/components/SectionCard'
import { useAuthStore } from '../../shared/store/auth'
import { freightQuantityPlan, type FreightMode } from './freight-quantity'
import FreightHistory from './FreightHistory'
import './express-freight.css'

type Catalog = { version: string; notice: string; origins: string[]; provinces: string[]; destination_cities: Record<string, string[]>; freight_history_available?: boolean; freight_projection_available?: boolean }
type Measurements = { length_cm: number | null; width_cm: number | null; height_cm: number | null; weight_kg: number | null }
export type FreightSelection = { amount: string | number; source: string }
type QuoteFreightItem = {sku_id:number;quantity:string;label:string}
type Packaging = Measurements & {
  parcel_contract?: {
    origin: string; provider: string; reference_kg: string; first_fee: string
    routes: Record<string, {samples: number; max_bill: string}>
  } | null
  parcel_adjustment?: {origin: string; provinces: string[]; weight_kg: number; samples: number} | null
  sku_weight_kg?: number | null; unit?: string | null; carton_qty?: number | null; carton?: Measurements}
const fields = [{key:'length_cm',label:'外包装长（cm）'}, {key:'width_cm',label:'外包装宽（cm）'}, {key:'height_cm',label:'外包装高（cm）'}, {key:'weight_kg',label:'单包毛重（kg）'}] as const
function validMeasurement(value: string, max: number) {
  return /^\d*(?:\.\d{0,3}0*)?$/.test(value.trim()) && Number(value) > 0 && Number(value) <= max
}

const dimensions = [['length_cm','长'], ['width_cm','宽'], ['height_cm','高']] as const
function dimensionIssue(packages: Array<Record<keyof Measurements,string> & {label:string}>) {
  for (const pkg of packages) {
    const missing = []
    for (const [key, name] of dimensions) {
      if (!pkg[key].trim()) missing.push(name)
      else if (!validMeasurement(pkg[key], 1000)) {
        return `${pkg.label}外包装${name}须大于 0 且不超过 1000 cm，最多三位小数。`
      }
    }
    if (missing.length) {
      const alternative = packages.length === 1 ? '，或全部留空按重量试算' : ''
      return `请补齐${pkg.label}外包装${missing.join('、')}${alternative}。`
    }
  }
}

export default function ExpressFreightPanel({ quoteItems, onApply, initialSkuId, initialQuantity }: {quoteItems?:QuoteFreightItem[];onApply?:(selection:FreightSelection)=>void;initialSkuId?:number;initialQuantity?:string} = {}) {
  const formId = useId()
  const userId = useAuthStore(state=>state.user?.id)
  const catalog = useQuery({queryKey:['express-freight-catalog'],queryFn:()=>api.get<Catalog>('/logistics/express-catalog')})
  const skus = useQuery({queryKey:['skus-for-pricing'],queryFn:listSkusForPricing})
  const [skuId,setSkuId] = useState<number | undefined>(quoteItems?.[0]?.sku_id ?? initialSkuId)
  const [origin,setOrigin] = useState('金华')
  const [province,setProvince] = useState('浙江')
  const [city,setCity] = useState('')
  const [count,setCount] = useState(quoteItems?.[0]?.quantity ?? initialQuantity ?? '1')
  const [manualPackages,setManualPackages] = useState('1')
  const [mode,setMode] = useState<FreightMode>('single')
  const [cartonQtyOverride,setCartonQtyOverride] = useState<string>()
  const [tail,setTail] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [overrides,setOverrides] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [useBillWeight,setUseBillWeight] = useState(false)
  const packaging = useQuery({queryKey:['express-freight-packaging',skuId],queryFn:()=>api.get<Packaging>(`/logistics/express-packaging/${skuId}`),enabled:Boolean(skuId)})
  const single = packaging.data
  const useSkuWeight = mode === 'single' && Number(single?.sku_weight_kg) > 0
  const sample = single?.parcel_adjustment
  const suggestion = useSkuWeight && !Number(single?.weight_kg) && sample?.origin === origin && sample.provinces.includes(province)
    && overrides.weight_kg == null ? sample : null
  const billWeight = useBillWeight ? suggestion?.weight_kg : undefined
  const selectedPackaging = mode === 'carton' ? single?.carton : {
    ...single, weight_kg: useSkuWeight ? single?.sku_weight_kg : single?.weight_kg,
  }
  const measurements = Object.fromEntries(fields.map(({key})=>[key,overrides[key] ?? (selectedPackaging?.[key] == null ? '' : String(selectedPackaging[key]))])) as Record<keyof Measurements,string>
  if (billWeight != null) measurements.weight_kg = String(billWeight)
  const tailMeasurements = Object.fromEntries(fields.map(({key})=>[key,tail[key] ?? ''])) as Record<keyof Measurements,string>
  const unit = packaging.data?.unit || skus.data?.find(s=>s.id===skuId)?.unit || '件'
  const cartonQty = cartonQtyOverride ?? (packaging.data?.carton_qty == null ? '' : String(packaging.data.carton_qty))
  const plan = freightQuantityPlan(mode,mode === 'manual' ? manualPackages : count,cartonQty,unit)
  const packages = [
    ...(plan.full ? [{label:mode==='carton'?`整箱（${cartonQty}${unit}/箱）`:mode==='manual'?'手填包裹':'单件包裹',...measurements,package_count:plan.full}] : []),
    ...(plan.tail ? [{label:`尾箱（${plan.tail}${unit}）`,...tailMeasurements,package_count:1}] : []),
  ]
  const sizeError = dimensionIssue(packages)
  const hasPackedVolume = !plan.error && packages.length > 0 && !sizeError
  const packedVolume = hasPackedVolume ? packages.reduce((total, pkg) =>
    total + Number(pkg.length_cm) * Number(pkg.width_cm) * Number(pkg.height_cm) * pkg.package_count / 1_000_000, 0) : undefined
  const cities = catalog.data?.destination_cities?.[province] ?? []
  const destination = cities.length === 1 ? cities[0] : city
  const validDestination = cities.includes(destination)
  const weightOnly = !hasPackedVolume && packages.length === 1 &&
    [packages[0].length_cm, packages[0].width_cm, packages[0].height_cm].every(v => !v.trim())
  const invalidWeight = packages.find(pkg => !validMeasurement(pkg.weight_kg, 10000))
  const canEstimate = validDestination && !plan.error && packages.length > 0 &&
    (hasPackedVolume || weightOnly) && !invalidWeight
  const request = canEstimate ? JSON.stringify({origin, province, city: destination, packages}) : ''
  const settled = useDebouncedValue(request, 350)
  const express = useQuery({
    queryKey: ['parcel-rate', userId, settled],
    enabled: !!request && request === settled,
    retry: false,
    queryFn: () => {
      const route = {origin, province, city: destination}
      type Result = { options: {provider: string; total: number}[]; unavailable?: {provider: string; reason: string}[] }
      if (weightOnly) {
        const {weight_kg, package_count} = packages[0]
        return api.post<Result>('/logistics/express-estimate', {...route, weight_kg, package_count})
      }
      return api.post<Result>('/logistics/express-batch-estimate', {...route, packages})
    },
  })
  const options = request && request === settled ? express.data?.options ?? [] : []
  // 全部快递都不出价时，说明原因（超单票限重/限长），避免业务员误以为系统故障。
  const rejectedReasons = request && request === settled
    ? [...new Set((express.data?.unavailable ?? []).map(u => u.reason.replace(/^[^：]*：/, '')))] : []
  const contract = single?.parcel_contract
  const route = contract?.origin === origin && mode === 'single' ? contract.routes[province] : undefined
  const preferred = route && contract && Number(measurements.weight_kg) === Number(contract.reference_kg)
    ? options.find(o => o.provider === contract.provider &&
        Math.round(Number(o.total) * 100) === Math.round(Number(contract.first_fee) * 100) * plan.totalPackages)
    : undefined
  const prices = preferred && route
    ? [Number(preferred.total), Number(route.max_bill) * plan.totalPackages]
    : options.map(o => Number(o.total))
  const selectedItem = quoteItems?.length === 1 ? quoteItems[0] : undefined
  const canApply = selectedItem && selectedItem.sku_id === skuId && Number(selectedItem.quantity) === Number(count)
  const isQuoteEstimate = quoteItems !== undefined
  return <div className={isQuoteEstimate ? 'freight-estimator freight-estimator-in-quote' : 'freight-estimator'}>
    <SectionCard title={isQuoteEstimate ? '发货资料' : '这批货怎么发'}>
      <div className="freight-form">
        {!isQuoteEstimate && <p className="freight-intro">选择商品、数量和目的地，按包裹重量估快递，按体积估大件物流。</p>}
        <label>商品</label>
        <Select aria-label="商品" placeholder="搜索商品名称或编码" filter={optionMatcher} showClear value={skuId}
          optionList={quoteItems?.length ? quoteItems.map(s=>({value:s.sku_id,label:s.label})) : (skus.data??[]).map(s=>({value:s.id,label:quoteSkuLabel(s)}))}
          onChange={v=>{setUseBillWeight(false);setSkuId(v as number|undefined);setOverrides({});setTail({});setCartonQtyOverride(undefined);const item=quoteItems?.find(i=>i.sku_id===v);if(item)setCount(item.quantity)}} style={{width:'100%'}} />
        {quoteItems && quoteItems.length>1 && <p className="freight-hint">本次只试算所选商品；多商品运费请核对整单后手填，暂不自动带入整单。</p>}
        <div className="freight-locations">
          <label>发货方式<Select aria-label="发货方式" value={mode} optionList={[{value:'single',label:'单件发货（每件1包）'},{value:'carton',label:'整箱发货'},{value:'manual',label:'按包手填'}]}
            onChange={v=>{setUseBillWeight(false);setMode(v as FreightMode);setOverrides({});setTail({})}}/></label>
          <label>{`商品数量（${unit}）`}<Input aria-label="发货数量" value={count} onChange={v=>{setCount(v);setTail({})}} inputMode="numeric"/></label>
          {mode==='manual' && <label>相同包装包数<Input value={manualPackages} onChange={setManualPackages} inputMode="numeric" /></label>}
          {mode==='carton' && <label>每箱装数（{unit}/箱）<Input aria-label="每箱装数" value={cartonQty} onChange={v=>{setCartonQtyOverride(v);setTail({})}} placeholder="读取商品箱规，缺失可补填" inputMode="numeric"/></label>}
        </div>
        {!plan.error && <div className="freight-plan">{plan.summary}
          {mode === 'single' && plan.full > 1 && <p className="freight-hint">如果实际是多件装在一箱，发货方式选「整箱发货」。</p>}
        </div>}
        <div className="freight-locations freight-route">
          <div className="freight-route-field"><span>发货地</span><Select aria-label="发货地" value={origin} optionList={(catalog.data?.origins??['金华','山东']).map(v=>({value:v,label:v}))} onChange={v=>{setUseBillWeight(false);setOrigin(String(v))}}/></div>
          <div className="freight-route-field"><span>目的省份</span><Select aria-label="目的省份" value={province} filter={optionMatcher} optionList={(catalog.data?.provinces??[]).map(v=>({value:v,label:v}))} onChange={v=>{setUseBillWeight(false);setProvince(String(v));setCity('')}}/></div>
          <div className="freight-route-field"><span>目的城市 / 地区</span><Select aria-label="目的城市" value={destination || undefined}
            placeholder="选择城市或地区" filter={optionMatcher}
            optionList={cities.map(v=>({value:v,label:v}))}
            onChange={v=>setCity(typeof v === 'string' ? v : '')}/></div>
        </div>
        {packaging.isFetching && <span className="freight-hint">正在读取商品包装…</span>}
        {packaging.isError && <Banner type="warning" description="未能读取商品包装，请重新读取或手工补填。" closeIcon={null}><Button onClick={()=>void packaging.refetch()}>重新读取</Button></Banner>}
        {plan.full>0 && <><label>{mode==='carton'?'每整箱外包装与毛重':mode==='manual'?'每包实际包装与毛重':'每单件包裹外包装与毛重'}</label>
        <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label}<Input id={`${formId}-package-${key}`} aria-label={label} value={measurements[key]} onChange={v=>{if(key==='weight_kg')setUseBillWeight(false);setOverrides(current=>({...current,[key]:v}))}} placeholder="可补填" inputMode="decimal" /></label>)}</div>
        {mode === 'single' && <div className="freight-hint">
          {overrides.weight_kg != null || billWeight != null ? <>
            {billWeight != null ? '本次采用账单参考重' : '仅本次试算使用手填重量'}
            {Number(selectedPackaging?.weight_kg) > 0 && <Button size="small" theme="borderless"
              onClick={()=>{setUseBillWeight(false);setOverrides(({weight_kg, ...rest})=>rest)}}>恢复原重 {selectedPackaging?.weight_kg} kg</Button>}
          </> : <>
            {useSkuWeight ? `聚水潭单重 ${single?.sku_weight_kg} kg，可直接修改` :
              Number(single?.weight_kg) > 0 ? '已带入单包毛重，可直接修改' : '请填写实际单包毛重'}
            {suggestion && <Button size="small" theme="borderless"
              onClick={()=>setUseBillWeight(true)}>
              采用账单参考重 {suggestion.weight_kg} kg（{suggestion.samples} 笔）
            </Button>}
          </>}
        </div>}</>}
        {plan.tail>0 && <div className="freight-tail"><strong>尾箱：{plan.tail} {unit}合装1箱</strong><p className="freight-hint">填写实际尾箱外尺寸和毛重，不自动套整箱或单件尺寸。</p>
          <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label.replace('单包','尾箱')}<Input id={`${formId}-tail-${key}`} aria-label={`尾箱${label}`} value={tailMeasurements[key]} onChange={v=>setTail(current=>({...current,[key]:v}))} placeholder="实际值" inputMode="decimal"/></label>)}</div>
        </div>}
        {plan.error && <span className="freight-hint">{plan.error}</span>}
        {catalog.isError && <Banner type="danger" description="目的地读取失败"><Button onClick={()=>void catalog.refetch()}>重新读取</Button></Banner>}
      </div>
    </SectionCard>
    <div className="freight-results">
      {validDestination && !plan.error && <section className="freight-history freight-projection" aria-label="快递预估">
        <strong>{preferred?.provider ?? '快递预估'} · {plan.totalPackages} 包</strong>
        {preferred && route && <span className="freight-hint">聚水潭首重价 · 参考同省 {route.samples} 张账单</span>}
        {prices.length > 0 ? <>
          <strong className="freight-projection-amount">{formatMoney(Math.min(...prices), 'CNY')}
            {Math.max(...prices) > Math.min(...prices) && ' – ' + formatMoney(Math.max(...prices), 'CNY')}
          </strong>
          {weightOnly && <span className="freight-hint">仅按重量估算，补齐外包装尺寸可核算体积重。</span>}
          {canApply && onApply && Math.min(...prices) === Math.max(...prices) &&
            <Button onClick={() => onApply({amount: prices[0], source: preferred?.provider ?? '快递预估'})}>带入运费</Button>}
        </> : <span className="freight-hint">{!canEstimate
          ? invalidWeight
            ? (invalidWeight.weight_kg.trim() ? `${invalidWeight.label}毛重须大于 0 且不超过 10000 kg，最多三位小数。` : `请填写${invalidWeight.label}毛重。`)
            : sizeError
          : request !== settled || express.isFetching ? '试算中…'
          : express.isError ? '试算失败，请检查重量和尺寸。'
          : rejectedReasons.length ? `${rejectedReasons.join('；')}。这票请按下方大件物流估算。`
          : '当前包装和线路没有可用快递报价。'}</span>}
      </section>}
      {catalog.data?.freight_history_available === false
        ? <p className="freight-hint">当前环境尚未接入汇馨恒辉物流对账表。</p>
        : <FreightHistory skuId={skuId} origin={origin} province={province}
            city={validDestination ? destination : ''} quantity={count} userId={userId}
            packedVolume={packedVolume} projectionAvailable={catalog.data?.freight_projection_available !== false}
            onApply={canApply ? onApply : undefined} />}
      {selectedItem && onApply && !canApply && <p className="freight-hint">请按报价单的商品和数量试算后再带入运费。</p>}
    </div>
  </div>
}
