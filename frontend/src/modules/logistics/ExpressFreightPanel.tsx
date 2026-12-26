import { useSkuOptions } from '../../shared/components/useSkuOptions'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Input, Select } from '@douyinfe/semi-ui'
import { IconBox, IconInbox, IconMapPin, IconSend } from '@douyinfe/semi-icons'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { formatMoney } from '../../shared/components/money'
import { api } from '../../shared/api/client'
import { listSkusForPricing } from '../../shared/api/pricing'
import { optionMatcher } from '../../shared/components/optionMatch'
import SectionCard from '../../shared/components/SectionCard'
import { useAuthStore } from '../../shared/store/auth'
import { freightQuantityPlan, type FreightMode } from './freight-quantity'
import FreightHistory from './FreightHistory'
import { freightDistricts, parseFreightAddress } from './freightAddress'
import './express-freight.css'

type Catalog = { version: string; notice: string; origins: string[]; provinces: string[]; destination_cities: Record<string, string[]>; freight_history_available?: boolean; freight_projection_available?: boolean }
type Measurements = { length_cm: number | null; width_cm: number | null; height_cm: number | null; weight_kg: number | null }
export type FreightSelection = {
  amount: string | number; source: string
  feedback?: {estimate: object; provider: string; source_version: string; baseline_total: number; reason: 'estimate_only'}
}
type QuoteFreightItem = {sku_id:number;quantity:string;label:string}
type CartonOption = Omit<Measurements, 'weight_kg'> & { carton_qty: number }
type Packaging = Measurements & {
  single_size_source?: 'express' | 'inner' | null
  single_weight_source?: 'express' | 'unit' | null
  carton_options?: CartonOption[]
  parcel_contract?: {
    origin: string; provider: string; reference_kg: string; first_fee: string
    routes: Record<string, {samples: number; max_bill: string}>
  } | null
  parcel_adjustment?: {origin: string; provider?: string; route_counts?: Record<string, number>; provinces: string[]; weight_kg: number; samples: number} | null
  computed_net_kg?: number | null; sku_weight_kg?: number | null; unit?: string | null; carton_qty?: number | null; carton?: Measurements}
const fields = [{key:'length_cm',label:'外包装长（cm）'}, {key:'width_cm',label:'外包装宽（cm）'}, {key:'height_cm',label:'外包装高（cm）'}, {key:'weight_kg',label:'单包毛重（kg）'}] as const
function validMeasurement(value: string, max: number) {
  return /^\d*(?:\.\d{0,3}0*)?$/.test(value.trim()) && Number(value) > 0 && Number(value) <= max
}

const dimensions = [['length_cm','长'], ['width_cm','宽'], ['height_cm','高']] as const
function measurementText(value: number | string | null | undefined) {
  return value == null || value === '' ? '' : String(Number(value))
}
function boxSize(box?: Partial<Measurements>) {
  return box && dimensions.every(([key]) => Number(box[key]) > 0)
    ? dimensions.map(([key]) => Number(box[key])).join(' × ') + ' cm'
    : ''
}
function dimensionIssue(packages: Array<Record<keyof Measurements,string> & {label:string}>) {
  for (const pkg of packages) {
    const missing = []
    for (const [key, name] of dimensions) {
      if (!pkg[key].trim()) missing.push(name)
      else if (!validMeasurement(pkg[key], 1000)) {
        return `${pkg.label}外包装${name}须大于 0 且不超过 1000 cm，最多三位小数`
      }
    }
    if (missing.length) {
      const alternative = packages.length === 1 ? '，或全部留空按重量试算' : ''
      return `请补齐${pkg.label}外包装${missing.join('、')}${alternative}`
    }
  }
}

export default function ExpressFreightPanel({ quoteItems, onApply, initialSkuId, initialQuantity }: {quoteItems?:QuoteFreightItem[];onApply?:(selection:FreightSelection)=>void;initialSkuId?:number;initialQuantity?:string} = {}) {
  const formId = useId()
  const userId = useAuthStore(state=>state.user?.id)
  const catalog = useQuery({queryKey:['express-freight-catalog'],queryFn:()=>api.get<Catalog>('/logistics/express-catalog')})
  const skus = useQuery({queryKey:['skus-for-pricing'],queryFn:listSkusForPricing})
  const skuOptions = useSkuOptions(quoteItems?.length ? undefined : skus.data, true)
  const [skuId,setSkuId] = useState<number | undefined>(quoteItems?.[0]?.sku_id ?? initialSkuId)
  const [origin,setOrigin] = useState('金华')
  const [address, setAddress] = useState('')
  const [place, setPlace] = useState({province: '浙江', city: '', district: ''})
  const {province, city, district} = place
  const changeAddress = (text: string) => {
    setAddress(text)
    setPlace(parseFreightAddress(text))
  }
  const [count,setCount] = useState(quoteItems?.[0]?.quantity ?? initialQuantity ?? '1')
  const [manualPackages,setManualPackages] = useState('1')
  const [mode,setMode] = useState<FreightMode>('single')
  const [cartonQtyOverride,setCartonQtyOverride] = useState<string>()
  const [tail,setTail] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [overrides,setOverrides] = useState<Partial<Record<keyof Measurements,string>>>({})
  const packaging = useQuery({queryKey:['express-freight-packaging',skuId],queryFn:()=>api.get<Packaging>(`/logistics/express-packaging/${skuId}`),enabled:Boolean(skuId),staleTime:0})
  const single = packaging.data
  const useSkuWeight = mode === 'single' && Number(single?.sku_weight_kg) > 0
  const sample = single?.parcel_adjustment
  const suggestion = useSkuWeight && !Number(single?.weight_kg) && sample?.origin === origin && sample.provinces.includes(province)
    && overrides.weight_kg == null ? sample : null
  const billWeight = suggestion?.provider && suggestion.route_counts?.[province] ? suggestion.weight_kg : undefined
  const unit = single?.unit || skus.data?.find(s=>s.id===skuId)?.unit || '件'
  const cartonQty = cartonQtyOverride ?? (single?.carton_qty == null ? '' : String(single.carton_qty))
  const plan = freightQuantityPlan(mode, mode === 'manual' ? manualPackages : count, cartonQty, unit)
  const cartonOptions = single?.carton_options ?? []
  const customQty = cartonQtyOverride != null && Number(cartonQtyOverride) !== Number(single?.carton_qty)
  // 变更装箱数后原整箱毛重不再适用，单件重也不能代替整箱毛重。
  const selectedPackaging = mode === 'carton'
    ? { ...single?.carton, weight_kg: customQty ? null : single?.carton?.weight_kg }
    : mode === 'single'
      ? { ...single, weight_kg: useSkuWeight ? single?.sku_weight_kg : single?.weight_kg }
      : undefined
  const packageValues = (values: Partial<Record<keyof Measurements,string>>, defaults?: Partial<Measurements>) =>
    Object.fromEntries(fields.map(({key})=>[key,values[key] ?? measurementText(defaults?.[key])])) as Record<keyof Measurements,string>
  const measurements = packageValues(overrides, selectedPackaging)
  const tailMeasurements = packageValues(tail)
  const sizeEdited = dimensions.some(([key]) => overrides[key] != null)
  const originalWeight = selectedPackaging?.weight_kg
  const restorePacking = () => {
    setOverrides({})
    setCartonQtyOverride(undefined)
    if (customQty) setTail({})
  }
  const activeOption = cartonOptions.findIndex(option => Number(option.carton_qty) === Number(cartonQty)
    && dimensions.every(([key]) => Number(option[key]) === Number(measurements[key])))
  const chooseCarton = (index: number) => {
    const option = cartonOptions[index]
    if (!option) return
    setCartonQtyOverride(String(option.carton_qty))
    setOverrides({
      length_cm: measurementText(option.length_cm),
      width_cm: measurementText(option.width_cm),
      height_cm: measurementText(option.height_cm),
    })
    setTail({})
  }
  const canRestore = mode !== 'manual' && (sizeEdited || cartonQtyOverride != null)
  const packingHint = () => {
    if (!plan.full) {
      if (mode !== 'carton') return ''
      const size = boxSize(single?.carton)
      const weight = Number(single?.carton?.weight_kg)
      if (size) return `标准外箱 ${size}${weight > 0 ? ` · ${weight} kg/箱` : ''}`
      return canRestore ? '本次装箱方案' : ''
    }
    if (mode === 'manual') return '按实际包装填写'
    if (activeOption >= 0 && mode === 'carton') return '已带入所选方案的外箱尺寸'
    if (sizeEdited || customQty) return '自定义包装，仅本次试算有效'
    if (!skuId || packaging.isLoading || packaging.isError) return ''
    if (!boxSize(selectedPackaging)) return '缺少包装尺寸，可补填'
    if (mode === 'carton') return '整箱 · 已带入外箱尺寸'
    return single?.single_size_source === 'inner' ? '单件 · 已带入内箱尺寸' : '已带入单件包装尺寸'
  }
  const packingLabel = packingHint()
  const packages = [
    ...(plan.full ? [{label:mode==='carton'?`整箱（${cartonQty}${unit}/箱）`:mode==='manual'?'手动填写包裹':'单件包裹',...measurements,package_count:plan.full}] : []),
    ...(plan.tail ? [{label:`尾箱（${plan.tail}${unit}）`,...tailMeasurements,package_count:1}] : []),
  ]
  const sizeError = dimensionIssue(packages)
  const hasPackedVolume = !plan.error && packages.length > 0 && !sizeError
  const packedVolume = hasPackedVolume ? packages.reduce((total, pkg) =>
    total + Number(pkg.length_cm) * Number(pkg.width_cm) * Number(pkg.height_cm) * pkg.package_count / 1_000_000, 0) : undefined
  const cities = catalog.data?.destination_cities?.[province] ?? []
  const destination = cities.length === 1 ? cities[0] : city
  const validDestination = Boolean(province && cities.includes(destination) && catalog.data?.provinces.includes(province))
  const districts = freightDistricts(province, destination)
  const routeLabel = province === destination ? destination : province + ' · ' + destination
  const weightOnly = !hasPackedVolume && packages.length === 1 &&
    [packages[0].length_cm, packages[0].width_cm, packages[0].height_cm].every(v => !v.trim())
  const invalidWeight = packages.find(pkg => !validMeasurement(pkg.weight_kg, 10000))
  // 快递账单建议是计费重，不能当成大件实重。手填单包重量仍优先。
  const grossKg = !plan.error && packages.length && !invalidWeight
    ? packages.reduce((grams, pkg) =>
        grams + Math.round(Number(pkg.weight_kg) * 1000) * pkg.package_count, 0) / 1000
    : undefined
  const canEstimate = validDestination && !plan.error && packages.length > 0 &&
    (hasPackedVolume || weightOnly) && !invalidWeight
  const estimate = {
    origin, province, city: destination,
    packages: weightOnly ? packages.map(({label,weight_kg,package_count}) => ({label,weight_kg,package_count})) : packages,
    ...(mode !== 'manual' && skuId ? {sku_id: skuId, sku_quantity: count, packaging_mode: mode} : {}),
  }
  const request = canEstimate ? JSON.stringify(estimate) : ''
  const settled = useDebouncedValue(request, 350)
  const express = useQuery({
    queryKey: ['parcel-rate', userId, settled],
    enabled: !!request && request === settled,
    retry: false,
    queryFn: () => {
      type Result = { options: {provider: string; total: number; size_warning?:string; billed_weight?:number;
        calibration?: {baseline_total:number; used:boolean; message:string};
        parts?: {label:string;billed_weight:number;package_count:number}[]}[]; unavailable?: {provider: string; reason: string}[] }
      return api.post<Result>('/logistics/express-batch-estimate', estimate)
    },
  })
  // Compare only the matched carrier. Never replace gross weight or the default quote.
  const billQuote = useQuery({
    queryKey: ['parcel-bill-rate', userId, skuId, settled, suggestion?.provider, billWeight],
    enabled: Boolean(request && request === settled && billWeight && suggestion?.provider),
    retry: false,
    queryFn: async () => {
      const pack = {...packages[0], weight_kg: String(billWeight)}
      const route = {origin, province, city: destination}
      const response = await api.post<{options: {provider:string;total:number}[]}>(
        weightOnly ? '/logistics/express-estimate' : '/logistics/express-batch-estimate',
        weightOnly ? {...route, weight_kg:pack.weight_kg, package_count:pack.package_count} : {...route, packages:[pack]})
      return response.options.find(o=>o.provider===suggestion?.provider) ?? null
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
    <SectionCard title={isQuoteEstimate ? '发货资料' : (
      <span className="ds-head">
        <span className="ds-icon tone-blue"><IconBox size="small" /></span>
        <span className="ds-head-title">发货信息</span>
      </span>
    )}>
      <div className="freight-form">
        {!isQuoteEstimate && <p className="freight-intro">选择商品、数量和目的地，快递按重量估算，大件物流按体积估算</p>}
        <div className="freight-step-head"><span className="ds-icon is-sm tone-blue"><IconBox size="small" /></span><span>商品与数量</span></div>
        <label>商品</label>
        <Select aria-label="商品" placeholder="搜索商品名称或编码" filter={optionMatcher} showClear value={skuId}
          {...(quoteItems?.length ? { optionList: quoteItems.map(item => {
            const sku = skus.data?.find(s => s.id === item.sku_id)
            return {
              value: item.sku_id, sku_code: sku?.sku_code,
              label: <ProductChoice src={sku?.source_image_url} references={sku?.reference_images}>{item.label}</ProductChoice>,
            }
          }) } : skuOptions)}
          onChange={v=>{setSkuId(v as number|undefined);setOverrides({});setTail({});setCartonQtyOverride(undefined);const item=quoteItems?.find(i=>i.sku_id===v);if(item)setCount(item.quantity)}} style={{width:'100%'}} />
        {quoteItems && quoteItems.length>1 && <p className="freight-hint">仅试算所选商品，多商品订单请核对后手动填写整单运费</p>}
        <div className="freight-locations">
          <label>发货方式<Select aria-label="发货方式" value={mode} optionList={[{value:'single',label:'单件发货（每件1包）'},{value:'carton',label:'整箱发货'},{value:'manual',label:'手动填写包裹'}]}
            onChange={v=>{setMode(v as FreightMode);setOverrides({});setCartonQtyOverride(undefined);setTail({})}}/></label>
          <label>{`商品数量（${unit}）`}<Input autoComplete="off" aria-label="发货数量" value={count} onChange={v=>{setCount(v);setTail({})}} inputMode="numeric"/></label>
          {mode==='manual' && <label>相同包装包数<Input autoComplete="off" value={manualPackages} onChange={setManualPackages} inputMode="numeric" /></label>}
          {mode==='carton' && <label>每箱装数（{unit}/箱）<Input autoComplete="off" aria-label="每箱装数" value={cartonQty} onChange={v=>{setCartonQtyOverride(v);setTail({})}} placeholder="读取商品箱规，缺失可补填" inputMode="numeric"/></label>}
        </div>
        {mode === 'carton' && cartonOptions.length > 0 && <label>装箱方案
          <Select aria-label="装箱方案" placeholder="有多种装法，选择一种或手填" style={{width:'100%'}}
            value={activeOption < 0 ? undefined : activeOption} onChange={v=>chooseCarton(Number(v))}
            optionList={cartonOptions.map((option, index)=>({
              value:index, label:`${option.carton_qty} ${unit}/箱 · ${boxSize(option)}`
            }))} />
        </label>}
        {mode === 'carton' && !plan.error && <div className="freight-plan">{plan.summary}</div>}
        <section className="freight-address" aria-label="收货地区">
          <div className="freight-address-title">
            <span className="ds-icon is-sm tone-orange"><IconMapPin size="small" /></span>
            <strong>目的地</strong>
            <span>粘贴后自动识别</span>
            {address && <button type="button" onClick={() => changeAddress('')}>清空</button>}
          </div>
          <textarea aria-label="粘贴收货地址" rows={2} maxLength={500} value={address}
            autoComplete="off" placeholder="粘贴收货信息，例如浙江省义乌市国际商贸城"
            onChange={e => changeAddress(e.target.value)} />
          <div className="freight-locations">
            <div className="freight-route-field"><span>发货地</span>
              <Select aria-label="发货地" value={origin} optionList={(catalog.data?.origins??['金华','山东']).map(v=>({value:v,label:v}))} onChange={v=>setOrigin(String(v))}/>
            </div>
            <div className="freight-route-field"><span>目的省份</span>
              <Select aria-label="目的省份" placeholder="选择省份" value={province || undefined} filter={optionMatcher}
                optionList={(catalog.data?.provinces??[]).map(v=>({value:v,label:v}))}
                onChange={v=>{setAddress(''); setPlace({province:String(v),city:'',district:''})}}/>
            </div>
            <div className="freight-route-field"><span>目的城市 / 地区</span>
              <Select aria-label="目的城市" value={destination || undefined} disabled={!province}
                placeholder="选择城市或地区" filter={optionMatcher}
                optionList={cities.map(v=>({value:v,label:v}))}
                onChange={v=>{setAddress(''); setPlace({province,city:String(v),district:''})}}/>
            </div>
            <div className="freight-route-field"><span>区县 / 街道</span>
              <Select aria-label="目的区县" value={district || undefined} filter={optionMatcher} showClear
                disabled={!districts.length} placeholder={validDestination && !districts.length ? '无需选择' : '选择区县'}
                optionList={districts.map(v=>({value:v,label:v}))}
                onChange={v=>{setAddress(''); setPlace({province,city:destination,district:typeof v==='string'?v:''})}}/>
            </div>
          </div>
          <div role="status" className="freight-address-note" data-warning={!!address.trim() && !validDestination}>
            {validDestination ? <>参考线路 <b>{origin} → {routeLabel}</b> · {district ? '区县无独立报价，按所属城市参考价试算' : '按城市线路试算'}</>
              : address.trim() && !catalog.isLoading ? (province ? '请确认目的城市，当前地址未匹配到唯一线路' : '未识别到唯一目的地，请补充省市或手动选择')
              : '可直接选择地区，或粘贴含姓名、电话的收货信息'}
          </div>
        </section>
        <div className="freight-step-head"><span className="ds-icon is-sm tone-green"><IconInbox size="small" /></span><span>包装与毛重</span></div>
        {packaging.isFetching && <span className="freight-hint">正在读取商品包装…</span>}
        {packaging.isError && <Banner type="warning" description="未能读取商品包装，请重新读取或手工补填" closeIcon={null}><Button onClick={()=>void packaging.refetch()}>重新读取</Button></Banner>}
        {(packingLabel || canRestore) && <div className="freight-packing-source">
          <span>{packingLabel}</span>
          {canRestore && <Button size="small" theme="borderless" onClick={restorePacking}>恢复原值</Button>}
        </div>}
        {plan.full > 0 && <>
          <div className="freight-measures">{fields.map(({key,label})=>{
            const caption = key === 'weight_kg' && mode === 'carton' ? '整箱毛重（kg）' : label
            return <label key={key}>{caption}<Input autoComplete="off" id={`${formId}-package-${key}`} aria-label={caption}
              value={measurements[key]} onChange={v=>setOverrides(current=>({...current,[key]:v}))}
              placeholder="可补填" inputMode="decimal" /></label>
          })}</div>
          {mode !== 'manual' && <div className="freight-hint">
            {mode === 'single' && Number(single?.computed_net_kg) > 0 && <div>组合净重 {Number(single?.computed_net_kg)} kg（不含包装）</div>}
            {overrides.weight_kg != null ? <>
              手填重量仅本次有效
              {Number(originalWeight) > 0 && <Button size="small" theme="borderless"
                onClick={()=>setOverrides(({weight_kg, ...rest})=>rest)}>恢复原重 {measurementText(originalWeight)} kg</Button>}
            </> : <>
              {useSkuWeight ? `聚水潭单重 ${measurementText(single?.sku_weight_kg)} kg，可直接修改` :
                Number(originalWeight) > 0 ? (mode === 'carton' ? '已带入整箱毛重，可直接修改' : single?.single_weight_source === 'unit' ? '已带入单件毛重，可直接修改' : '已带入单包毛重，可直接修改') :
                mode === 'carton' ? '请填写实际整箱毛重' : '请填写实际单包毛重'}
              {suggestion && !suggestion.provider && <span> · 历史参考重 {suggestion.weight_kg} kg，承运商未核实，未用于计费</span>}
            </>}
          </div>}
        </>}
        {plan.tail>0 && <div className="freight-tail"><strong>尾箱：{plan.tail} {unit}合装1箱</strong><p className="freight-hint">{!plan.full && '不足一整箱，'}请填尾箱实测尺寸和毛重</p>
          <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label.replace('单包','尾箱')}<Input autoComplete="off" id={`${formId}-tail-${key}`} aria-label={`尾箱${label}`} value={tail[key] ?? ''} onChange={v=>setTail(current=>({...current,[key]:v}))} placeholder="实际值" inputMode="decimal"/></label>)}</div>
        </div>}
        {plan.error && <span className="freight-hint">{plan.error}</span>}
        {catalog.isError && <Banner type="danger" description="目的地读取失败"><Button onClick={()=>void catalog.refetch()}>重新读取</Button></Banner>}
      </div>
    </SectionCard>
    <div className="freight-results">
      {!(validDestination && !plan.error) && !isQuoteEstimate && (
        <section className="freight-history freight-projection freight-card freight-placeholder" aria-label="线上快递试算">
          <div className="freight-result-heading">
            <h3><span className="ds-head"><span className="ds-icon is-sm tone-teal"><IconSend size="small" /></span><span className="ds-head-title">线上快递试算</span></span></h3>
            <span>按重量估算 · 按包计费</span>
          </div>
          <div className="freight-placeholder-body">
            <span className="ds-icon tone-teal"><IconSend size="small" /></span>
            <div>
              <strong>选好商品、数量和目的地后自动试算</strong>
              <p className="freight-hint">支持单件、整箱和手动包裹；填好外包装尺寸后也会给出线下大件参考</p>
            </div>
          </div>
        </section>
      )}
      {validDestination && !plan.error && <section className="freight-history freight-projection freight-card" aria-label="线上快递试算">
        <div className="freight-result-heading">
          <h3><span className="ds-head"><span className="ds-icon is-sm tone-teal"><IconSend size="small" /></span><span className="ds-head-title">线上快递试算</span></span></h3>
          <span>按包计费 · 共 {plan.totalPackages} 包</span>
        </div>
        {prices.length > 0 ? <>
          <table className="freight-provider-prices">
            <thead><tr><th scope="col">快递公司</th><th scope="col">每包计费重</th><th scope="col">参考运费</th>{canApply && onApply && <th scope="col">操作</th>}</tr></thead>
            <tbody>{[...options].sort((a,b)=>Number(a.total)-Number(b.total)).map(o =>
              <tr key={o.provider}>
                <td>{o.provider.replace(/^(金华|山东)/, '') || o.provider}
                  {o.size_warning && <div style={{color:'var(--semi-color-warning)',fontSize:12}}>{o.size_warning}</div>}
                </td>
                <td>{o.parts?.map(part => <div key={part.label}>{o.parts!.length > 1 && part.label + ' '}{Number(part.billed_weight)} kg</div>) ?? (o.billed_weight != null ? `${Number(o.billed_weight)} kg` : '—')}</td>
                <td>{formatMoney(Number(o.total).toFixed(2), 'CNY')}
                  {o.calibration?.used && <div className="freight-hint">{o.calibration.message}</div>}
                  {billWeight != null && suggestion?.provider === o.provider && <div className="freight-hint">
                    同省 {suggestion.route_counts?.[province]} 笔按 {billWeight} kg 计费 · {billQuote.isError ? '参考价读取失败' :
                      billQuote.isPending ? '试算中…' : billQuote.data ? `账单重试算 ${formatMoney(Number(billQuote.data.total).toFixed(2), 'CNY')}` : '暂无对应费率'}
                  </div>}
                </td>
                {canApply && onApply && <td><Button size="small" aria-label={`带入${o.provider}运费`}
                  onClick={() => onApply({ amount: Number(o.total), source: o.provider,
                    feedback: catalog.data && mode !== 'manual' ? {
                      estimate, provider: o.provider, source_version: catalog.data.version,
                      baseline_total: Number(o.calibration?.baseline_total ?? o.total), reason: 'estimate_only',
                    } : undefined })}>带入运费</Button></td>}
              </tr>)}</tbody>
          </table>
          {options.some(o=>o.size_warning) && <p className="freight-hint" role="status">超长件仅供参考，未含超长附加费。请先确认能否承运及最终运费</p>}
          {preferred && route && <span className="freight-hint">{preferred.provider} · 同省 {route.samples} 单最高价折算 {formatMoney((Number(route.max_bill) * plan.totalPackages).toFixed(2), 'CNY')}</span>}
          <p className="freight-hint">
            整票计费
             · 按重量估算，未计泡
          </p>
        </> : <span className="freight-hint freight-inline-note">{!canEstimate
          ? invalidWeight
            ? (invalidWeight.weight_kg.trim() ? `${invalidWeight.label}毛重须大于 0 且不超过 10000 kg，最多三位小数` : `请填写${invalidWeight.label}毛重`)
            : sizeError
          : request !== settled || express.isFetching ? '试算中…'
          : express.isError ? '试算失败，请检查重量和尺寸'
          : rejectedReasons.length ? `${rejectedReasons.join('；')}。请查看线下大件物流试算或向物流公司询价`
          : '当前包装和线路没有可用快递报价'}</span>}
      </section>}
      <FreightHistory key={JSON.stringify([origin, province, destination])} quoteTrial={isQuoteEstimate ? {
        product: quoteItems?.find(item=>item.sku_id===skuId)?.label || '当前商品',
        manualWeight: overrides.weight_kg != null || tail.weight_kg != null,
        mode, packing: plan.error ? [] : packages.map(pkg=>({
          package_count: pkg.package_count,
          ...Object.fromEntries(fields.filter(({key})=>validMeasurement(pkg[key], key==='weight_kg'?10000:1000))
            .map(({key})=>[key,Number(pkg[key])])),
        })),
      } : undefined} skuId={skuId} origin={origin} province={province}
        city={validDestination ? destination : ''} quantity={count} userId={userId} unit={unit}
        grossKg={grossKg} packageCount={plan.error ? undefined : plan.totalPackages}
        historyAvailable={catalog.data?.freight_history_available !== false}
        packedVolume={packedVolume} projectionAvailable={catalog.data?.freight_projection_available !== false}
        onApply={canApply ? onApply : undefined} />
      {selectedItem && onApply && !canApply && <p className="freight-hint">请按报价单的商品和数量试算后再带入运费</p>}
    </div>
  </div>
}
