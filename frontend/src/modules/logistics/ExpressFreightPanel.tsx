import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Input, Select } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { listSkusForPricing } from '../../shared/api/pricing'
import { quoteSkuLabel } from '../../shared/sku-label'
import { optionMatcher } from '../../shared/components/optionMatch'
import { formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { useAuthStore } from '../../shared/store/auth'
import { freightQuantityPlan, type FreightMode } from './freight-quantity'
import FreightHistory from './FreightHistory'
import './express-freight.css'

type Catalog = { version: string; notice: string; origins: string[]; provinces: string[]; destination_cities: Record<string, string[]>; freight_history_available?: boolean; freight_projection_available?: boolean }
type Measurements = { length_cm: number | null; width_cm: number | null; height_cm: number | null; weight_kg: number | null }
type Option = { provider: string; total: string | number; calibration?: {baseline_total: number | string} }
export type FreightFeedback = {
  estimate: {origin:string;province:string;city:string;packages:Record<string,unknown>[];currency:string;sku_id?:number;sku_quantity?:string;packaging_mode:FreightMode}
  provider:string;source_version:string;reason:'carrier_confirmed'|'packing_changed'|'temporary_discount'|'unknown'
  quote_version_id?:number
  baseline_total:number|string
}
export type FreightSelection = { amount:number|string; feedback:FreightFeedback }
type QuoteFreightItem = {sku_id:number;quantity:string;label:string}
type Packaging = Measurements & {unit?: string | null; carton_qty?: number | null; carton?: Measurements}
type Result = { options: Option[] }
const fields = [{key:'length_cm',label:'外包装长（cm）'}, {key:'width_cm',label:'外包装宽（cm）'}, {key:'height_cm',label:'外包装高（cm）'}, {key:'weight_kg',label:'单包毛重（kg）'}] as const
const money = (value: number | string) => formatMoney(typeof value === 'number' ? value.toFixed(2) : value, 'CNY')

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
  const [mode,setMode] = useState<FreightMode>('single')
  const [cartonQtyOverride,setCartonQtyOverride] = useState<string>()
  const [tail,setTail] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [overrides,setOverrides] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [quoteCarrier, setQuoteCarrier] = useState<{ payloadKey: string; provider: string }>()
  const packaging = useQuery({queryKey:['express-freight-packaging',skuId],queryFn:()=>api.get<Packaging>(`/logistics/express-packaging/${skuId}`),enabled:Boolean(skuId)})
  const selectedPackaging = mode === 'carton' ? packaging.data?.carton : packaging.data
  const measurements = Object.fromEntries(fields.map(({key})=>[key,overrides[key] ?? (selectedPackaging?.[key] == null ? '' : String(selectedPackaging[key]))])) as Record<keyof Measurements,string>
  const tailMeasurements = Object.fromEntries(fields.map(({key})=>[key,tail[key] ?? ''])) as Record<keyof Measurements,string>
  const unit = packaging.data?.unit || skus.data?.find(s=>s.id===skuId)?.unit || '件'
  const cartonQty = cartonQtyOverride ?? (packaging.data?.carton_qty == null ? '' : String(packaging.data.carton_qty))
  const plan = freightQuantityPlan(mode,count,cartonQty,unit)
  const invalidField = (values:Record<keyof Measurements,string>) => fields.find(({key})=>!/^\d+(?:\.\d{1,3})?$/.test(values[key]) || Number(values[key]) <= 0 || Number(values[key]) > (key === 'weight_kg' ? 10000 : 1000))
  const invalid = plan.full ? invalidField(measurements) : undefined
  const invalidTail = plan.tail ? invalidField(tailMeasurements) : undefined
  const missingMeasurements = (values: Record<keyof Measurements, string>) =>
    fields.filter(({key}) => !values[key].trim()).map(({label}) => label)
  const missing = plan.full ? missingMeasurements(measurements) : []
  const missingTail = plan.tail ? missingMeasurements(tailMeasurements) : []
  const packages = [
    ...(plan.full ? [{label:mode==='carton'?`整箱（${cartonQty}${unit}/箱）`:mode==='manual'?'手填包裹':'单件包裹',...measurements,package_count:plan.full}] : []),
    ...(plan.tail ? [{label:`尾箱（${plan.tail}${unit}）`,...tailMeasurements,package_count:1}] : []),
  ]
  const hasPackedVolume = !plan.error && packages.length > 0 && packages.every(pkg =>
    [pkg.length_cm, pkg.width_cm, pkg.height_cm].every(value => Number(value) > 0 && Number(value) <= 1000))
  const packedVolume = hasPackedVolume ? packages.reduce((total, pkg) =>
    total + Number(pkg.length_cm) * Number(pkg.width_cm) * Number(pkg.height_cm) * pkg.package_count / 1_000_000, 0) : undefined
  const cities = catalog.data?.destination_cities?.[province] ?? []
  const destination = cities.length === 1 ? cities[0] : city
  const validDestination = cities.includes(destination)
  const payload = {origin,province,city:destination,packages,currency:'CNY',sku_id:skuId,
    sku_quantity:mode==='manual'?undefined:count,packaging_mode:mode}
  const payloadKey = JSON.stringify(payload)
  const debouncedKey = useDebouncedValue(payloadKey)
  const needsSku = mode !== 'manual' && !skuId
  const ready = validDestination && !needsSku && !plan.error && !invalid && !invalidTail && Boolean(catalog.data) && !packaging.isFetching
  const current = ready && payloadKey === debouncedKey
  const calculate = useQuery({queryKey:['express-freight-batch',userId,debouncedKey],
    queryFn:()=>api.post<Result>('/logistics/express-batch-estimate',JSON.parse(debouncedKey)),
    enabled:current,retry:false,refetchOnWindowFocus:false})
  const result = current ? calculate.data : undefined
  const options = result?.options ?? []
  const totals = options.map(option => Number(option.total))
  const minimum = Math.min(...totals)
  const maximum = Math.max(...totals)
  const selectedProvider = quoteCarrier?.payloadKey === payloadKey ? quoteCarrier.provider : undefined
  const selectedOption = options.find(option => option.provider === selectedProvider)
  const canApply = onApply && (quoteItems?.length ?? 0) <= 1
  const inputHint = !validDestination ? '请选择目的城市或地区。' : needsSku ? '请选择商品，或切换「按包手填」。' : plan.error
    || (invalid ? `请补齐${mode==='carton'?'整箱':''}${invalid.label}，最多保留三位小数。` : '')
    || (invalidTail ? `请补齐尾箱${invalidTail.label}，不能按件数比例估算尾箱包装。` : '')
    || '资料齐全后自动更新参考运费；不同外包装分别计费。'
  const isQuoteEstimate = quoteItems !== undefined
  const packagingBlocked = !needsSku && !plan.error && Boolean(invalid || invalidTail)
  const resultStatus = current && calculate.isError ? '试算失败，请重试'
    : ready ? '正在计算参考运费…'
    : catalog.isError ? '运费参考表读取失败'
    : !catalog.data || packaging.isFetching ? '正在读取发货资料…'
    : needsSku ? '请先选择商品'
    : plan.error ? plan.error
    : !validDestination ? '请选择目的城市或地区'
    : '补齐包装资料后自动试算'
  const focusPackaging = () => {
    const field = invalid ?? invalidTail
    if (field) document.getElementById(`${formId}-${invalid ? 'package' : 'tail'}-${field.key}`)?.focus()
  }
  return <div className={isQuoteEstimate ? 'freight-estimator freight-estimator-in-quote' : 'freight-estimator'}>
    <SectionCard title={isQuoteEstimate ? '发货资料' : '这批货怎么发'}>
      <div className="freight-form">
        {!isQuoteEstimate && <p className="freight-intro">选择商品、填写数量，按单件或整箱包装自动换算运费。</p>}
        <label>商品</label>
        <Select aria-label="商品" placeholder="搜索商品名称或编码" filter={optionMatcher} showClear value={skuId}
          optionList={quoteItems?.length ? quoteItems.map(s=>({value:s.sku_id,label:s.label})) : (skus.data??[]).map(s=>({value:s.id,label:quoteSkuLabel(s)}))}
          onChange={v=>{setSkuId(v as number|undefined);setOverrides({});setTail({});setCartonQtyOverride(undefined);const item=quoteItems?.find(i=>i.sku_id===v);if(item)setCount(item.quantity)}} style={{width:'100%'}} />
        {quoteItems && quoteItems.length>1 && <p className="freight-hint">本次只试算所选商品；多商品运费请核对整单后手填，暂不自动带入整单。</p>}
        <div className="freight-locations">
          <label>发货方式<Select aria-label="发货方式" value={mode} optionList={[{value:'single',label:'单件发货（每件1包）'},{value:'carton',label:'整箱发货'},{value:'manual',label:'按包手填'}]}
            onChange={v=>{setMode(v as FreightMode);setOverrides({});setTail({})}}/></label>
          <label>{mode==='manual'?'相同包装包数':`商品数量（${unit}）`}<Input aria-label="发货数量" value={count} onChange={v=>{setCount(v);setTail({})}} inputMode="numeric"/></label>
          {mode==='carton' && <label>每箱装数（{unit}/箱）<Input aria-label="每箱装数" value={cartonQty} onChange={v=>{setCartonQtyOverride(v);setTail({})}} placeholder="读取商品箱规，缺失可补填" inputMode="numeric"/></label>}
        </div>
        {!plan.error && <div className="freight-plan">{plan.summary}
          {mode === 'single' && plan.full > 1 && <p className="freight-hint">如果实际是多件装在一箱，发货方式选「整箱发货」。</p>}
        </div>}
        <div className="freight-locations freight-route">
          <div className="freight-route-field"><span>发货地</span><Select aria-label="发货地" value={origin} optionList={(catalog.data?.origins??['金华','山东']).map(v=>({value:v,label:v}))} onChange={v=>setOrigin(String(v))}/></div>
          <div className="freight-route-field"><span>目的省份</span><Select aria-label="目的省份" value={province} filter={optionMatcher} optionList={(catalog.data?.provinces??[]).map(v=>({value:v,label:v}))} onChange={v=>{setProvince(String(v));setCity('')}}/></div>
          <div className="freight-route-field"><span>目的城市 / 地区</span><Select aria-label="目的城市" value={destination || undefined}
            placeholder="选择城市或地区" filter={optionMatcher}
            optionList={cities.map(v=>({value:v,label:v}))}
            onChange={v=>setCity(typeof v === 'string' ? v : '')}/></div>
        </div>
        {packaging.isFetching && <span className="freight-hint">正在读取商品快递包装…</span>}
        {packaging.isError && <Banner type="warning" description="未能读取商品包装，请重新读取或手工补填。" closeIcon={null}><Button onClick={()=>void packaging.refetch()}>重新读取</Button></Banner>}
        {plan.full>0 && <><label>{mode==='carton'?'每整箱外包装与毛重':mode==='manual'?'每包实际包装与毛重':'每单件包裹外包装与毛重'}</label>
        <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label}<Input id={`${formId}-package-${key}`} aria-label={label} value={measurements[key]} onChange={v=>setOverrides(current=>({...current,[key]:v}))} placeholder="必填" inputMode="decimal" /></label>)}</div></>}
        {plan.tail>0 && <div className="freight-tail"><strong>尾箱：{plan.tail} {unit}合装1箱</strong><p className="freight-hint">填写实际尾箱外尺寸和毛重，不自动套整箱或单件尺寸。</p>
          <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label.replace('单包','尾箱')}<Input id={`${formId}-tail-${key}`} aria-label={`尾箱${label}`} value={tailMeasurements[key]} onChange={v=>setTail(current=>({...current,[key]:v}))} placeholder="必填实际值" inputMode="decimal"/></label>)}</div>
        </div>}
        {!isQuoteEstimate && <Button theme="solid" type="primary" block loading={calculate.isFetching} disabled={!current} onClick={()=>void calculate.refetch()}>重新试算参考运费</Button>}
        {(!isQuoteEstimate || !validDestination || needsSku || plan.error || invalid || invalidTail) && <span className="freight-hint">{inputHint}</span>}
        {catalog.isError && <Banner type="danger" description="运费参考表读取失败"><Button onClick={()=>void catalog.refetch()}>重新读取</Button></Banner>}
        {current && calculate.isError && <Banner type="danger" closeIcon={null} description={calculate.error.message}>
          {isQuoteEstimate && <Button onClick={() => void calculate.refetch()}>重新试算</Button>}
        </Banner>}
      </div>
    </SectionCard>
    <div className="freight-results">
      {catalog.data && catalog.data.freight_history_available !== false && <FreightHistory skuId={mode === 'manual' ? undefined : skuId} origin={origin} province={province}
        city={validDestination ? destination : ''} quantity={count} userId={userId} packedVolume={packedVolume}
        projectionAvailable={catalog.data.freight_projection_available !== false} />}
      <div className="freight-result-heading"><h3>快递试算</h3><span>人民币 · {catalog.data?.version || '参考报价表'}</span></div>
      {!result && <div className="freight-empty freight-next-step" role="status">
        <strong>{resultStatus}</strong>
        {validDestination && packagingBlocked && !packaging.isFetching && <>
          {missing.length > 0 && <p>{mode === 'carton' ? '整箱还缺' : '每包还缺'}{missing.join('、')}</p>}
          {missingTail.length > 0 && <p>尾箱还缺{missingTail.join('、')}</p>}
          {!missing.length && !missingTail.length && <p>{inputHint}</p>}
          <Button theme="outline" size="small" onClick={focusPackaging}>填写包装资料</Button>
        </>}
      </div>}
      {result && (options.length > 0 ? (
        <div className="freight-range-card">
          <div className="freight-range-label">本次发货总运费</div>
          <strong className="freight-range-amount">{money(minimum)}{minimum !== maximum && ` – ${money(maximum)}`}</strong>
          <p className="freight-hint">
            {options.length === 1 ? '仅 1 个渠道有参考价' : `参考 ${options.length} 个可用渠道`}，实际以快递确认为准。
          </p>
          {canApply && <div className="freight-quote-actions">
            <Select
              aria-label="带入报价的快递渠道"
              value={selectedOption?.provider}
              placeholder="选择带入报价的渠道"
              optionList={options.map(option => ({ value: option.provider, label: `${option.provider} · ${money(option.total)}` }))}
              onChange={value => {
                if (typeof value === 'string') setQuoteCarrier({ payloadKey, provider: value })
              }}
            />
            <Button
              size="small"
              theme="outline"
              disabled={!selectedOption}
              onClick={() => {
                if (!selectedOption || !catalog.data) return
                onApply?.({
                  amount: selectedOption.total,
                  feedback: {
                    estimate: payload,
                    provider: selectedOption.provider,
                    source_version: catalog.data.version,
                    baseline_total: selectedOption.calibration?.baseline_total ?? selectedOption.total,
                    reason: 'unknown',
                  },
                })
              }}
            >带入待确认运费</Button>
          </div>}
        </div>
      ) : (
        <div className="freight-empty"><strong>暂无运费参考价</strong><p>当前线路和包裹条件没有适用费率，请向快递询价。</p></div>
      ))}
    </div>
  </div>
}
