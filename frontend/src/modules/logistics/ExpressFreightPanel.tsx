import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Banner, Button, Input, Select } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { listSkusForPricing } from '../../shared/api/pricing'
import { quoteSkuLabel } from '../../shared/sku-label'
import { optionMatcher } from '../../shared/components/optionMatch'
import { formatUnitPrice, formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { useAuthStore } from '../../shared/store/auth'
import { freightQuantityPlan, type FreightMode } from './freight-quantity'
import './express-freight.css'

type PackageReference = { id: number; name: string; source: string; bulk_dimensions?: string[]; express_dimensions?: string[]; weight_kg?: string }
type Catalog = { version: string; notice: string; origins: string[]; provinces: string[]; packages: PackageReference[] }
type Measurements = { length_cm: number | null; width_cm: number | null; height_cm: number | null; weight_kg: number | null }
type Part = { label: string; package_count: number; provider: string; amount: string | number; total: string | number; chargeable_weight: number; billed_weight: number; volumetric_weight: number; divisor: string; weight_basis: string; base_amount: number; weight_fee: number; per_kg: number; surcharge: number; pricing_mode: string; source: string; notes: string[] }
type Option = { provider: string; total: string | number; parts: Part[]; calibration?: {used:boolean;sample_count:number;baseline_total:number|string;adjustment:number|string;message:string} }
export type FreightFeedback = {
  estimate: {origin:string;province:string;city:string;packages:Record<string,unknown>[];currency:string;sku_id?:number;sku_quantity?:string;packaging_mode:FreightMode}
  provider:string;source_version:string;reason:'carrier_confirmed'|'packing_changed'|'temporary_discount'|'unknown'
  quote_version_id?:number
  baseline_total:number|string
}
export type FreightSelection = { amount:number|string; feedback:FreightFeedback }
type QuoteFreightItem = {sku_id:number;quantity:string;label:string}
type Packaging = Measurements & {unit?: string | null; carton_qty?: number | null; carton?: Measurements}
type Result = { options: Option[]; unavailable: {provider: string; reason: string}[]; notice: string; warnings: string[] }
const fields = [{key:'length_cm',label:'外包装长（cm）'}, {key:'width_cm',label:'外包装宽（cm）'}, {key:'height_cm',label:'外包装高（cm）'}, {key:'weight_kg',label:'单包毛重（kg）'}] as const
const money = (value: number | string) => formatMoney(typeof value === 'number' ? value.toFixed(2) : value, 'CNY')
const kg = (value: number) => Number(value.toFixed(3)).toLocaleString('zh-CN', {maximumFractionDigits:3})

export default function ExpressFreightPanel({ quoteItems, onApply }: {quoteItems?:QuoteFreightItem[];onApply?:(selection:FreightSelection)=>void} = {}) {
  const userId = useAuthStore(state=>state.user?.id)
  const catalog = useQuery({queryKey:['express-freight-catalog'],queryFn:()=>api.get<Catalog>('/logistics/express-catalog')})
  const skus = useQuery({queryKey:['skus-for-pricing'],queryFn:listSkusForPricing})
  const [skuId,setSkuId] = useState<number | undefined>(quoteItems?.[0]?.sku_id)
  const [referenceId,setReferenceId] = useState<number>()
  const [origin,setOrigin] = useState('金华')
  const [province,setProvince] = useState('浙江')
  const [city,setCity] = useState('')
  const [count,setCount] = useState(quoteItems?.[0]?.quantity ?? '1')
  const [mode,setMode] = useState<FreightMode>('single')
  const [cartonQtyOverride,setCartonQtyOverride] = useState<string>()
  const [tail,setTail] = useState<Partial<Record<keyof Measurements,string>>>({})
  const [overrides,setOverrides] = useState<Partial<Record<keyof Measurements,string>>>({})
  const packaging = useQuery({queryKey:['express-freight-packaging',skuId],queryFn:()=>api.get<Packaging>(`/logistics/express-packaging/${skuId}`),enabled:Boolean(skuId)})
  const selectedPackaging = mode === 'carton' ? packaging.data?.carton : packaging.data
  const measurements = Object.fromEntries(fields.map(({key})=>[key,overrides[key] ?? (selectedPackaging?.[key] == null ? '' : String(selectedPackaging[key]))])) as Record<keyof Measurements,string>
  const tailMeasurements = Object.fromEntries(fields.map(({key})=>[key,tail[key] ?? ''])) as Record<keyof Measurements,string>
  const unit = packaging.data?.unit || skus.data?.find(s=>s.id===skuId)?.unit || '件'
  const cartonQty = cartonQtyOverride ?? (packaging.data?.carton_qty == null ? '' : String(packaging.data.carton_qty))
  const plan = freightQuantityPlan(mode,count,cartonQty,unit)
  const reference = catalog.data?.packages.find(p=>p.id===referenceId)
  const invalidField = (values:Record<keyof Measurements,string>) => fields.find(({key})=>!/^\d+(?:\.\d{1,3})?$/.test(values[key]) || Number(values[key]) <= 0 || Number(values[key]) > (key === 'weight_kg' ? 10000 : 1000))
  const invalid = plan.full ? invalidField(measurements) : undefined
  const invalidTail = plan.tail ? invalidField(tailMeasurements) : undefined
  const packages = [
    ...(plan.full ? [{label:mode==='carton'?`整箱（${cartonQty}${unit}/箱）`:mode==='manual'?'手填包裹':'单件包裹',...measurements,package_count:plan.full}] : []),
    ...(plan.tail ? [{label:`尾箱（${plan.tail}${unit}）`,...tailMeasurements,package_count:1}] : []),
  ]
  const payload = {origin,province,city:city.trim(),packages,currency:'CNY',sku_id:skuId,
    sku_quantity:mode==='manual'?undefined:count,packaging_mode:mode}
  const payloadKey = JSON.stringify(payload)
  const debouncedKey = useDebouncedValue(payloadKey)
  const needsSku = mode !== 'manual' && !skuId
  const ready = !needsSku && !plan.error && !invalid && !invalidTail && Boolean(catalog.data) && !packaging.isFetching
  const current = ready && payloadKey === debouncedKey
  const calculate = useQuery({queryKey:['express-freight-batch',userId,debouncedKey],
    queryFn:()=>api.post<Result>('/logistics/express-batch-estimate',JSON.parse(debouncedKey)),
    enabled:current,retry:false,refetchOnWindowFocus:false})
  const result = current ? calculate.data : undefined
  const options = result?.options ?? []
  const inputHint = needsSku ? '请选择商品，或切换「按包手填」。' : plan.error
    || (invalid ? `请补齐${mode==='carton'?'整箱':''}${invalid.label}，最多保留三位小数。` : '')
    || (invalidTail ? `请补齐尾箱${invalidTail.label}，不能按件数比例估算尾箱包装。` : '')
    || '资料齐全后自动更新参考运费；不同外包装分别计费。'
  return <div className="freight-estimator">
    <SectionCard title="这批货怎么发">
      <div className="freight-form">
        <p className="freight-intro">选择商品、填写数量，按单件或整箱包装自动换算运费。</p>
        <label>商品 <small>读取对应发货包装资料</small></label>
        <Select placeholder="搜索商品名称或编码，也可直接填尺寸" filter={optionMatcher} showClear value={skuId}
          optionList={quoteItems?.length ? quoteItems.map(s=>({value:s.sku_id,label:s.label})) : (skus.data??[]).map(s=>({value:s.id,label:quoteSkuLabel(s)}))}
          onChange={v=>{setSkuId(v as number|undefined);setOverrides({});setTail({});setCartonQtyOverride(undefined);const item=quoteItems?.find(i=>i.sku_id===v);if(item)setCount(item.quantity)}} style={{width:'100%'}} />
        {quoteItems && quoteItems.length>1 && <p className="freight-hint">本次只试算所选商品；多商品运费请核对整单后手填，暂不自动带入整单。</p>}
        <div className="freight-locations">
          <label>发货方式<Select aria-label="发货方式" value={mode} optionList={[{value:'single',label:'单件发货（每件1包）'},{value:'carton',label:'整箱发货'},{value:'manual',label:'按包手填'}]}
            onChange={v=>{setMode(v as FreightMode);setOverrides({});setTail({})}}/></label>
          <label>{mode==='manual'?'相同包装包数':`商品数量（${unit}）`}<Input aria-label="发货数量" value={count} onChange={v=>{setCount(v);setTail({})}} inputMode="numeric"/></label>
          {mode==='carton' && <label>每箱装数（{unit}/箱）<Input aria-label="每箱装数" value={cartonQty} onChange={v=>{setCartonQtyOverride(v);setTail({})}} placeholder="读取商品箱规，缺失可补填" inputMode="numeric"/></label>}
        </div>
        {!plan.error && <div className="freight-plan">{plan.summary}</div>}
        {packaging.isFetching && <span className="freight-hint">正在读取商品快递包装…</span>}
        {packaging.isError && <Banner type="warning" description="未能读取商品包装，请重新读取或手工补填。" closeIcon={null}><Button onClick={()=>void packaging.refetch()}>重新读取</Button></Banner>}
        <label>包装尺寸表参考 <small>可选，不自动当作外包装尺寸</small></label>
        <Select placeholder="按表内产品名称查找" filter={optionMatcher} showClear value={referenceId}
          optionList={(catalog.data?.packages??[]).map(p=>({value:p.id,label:`${p.name} · ${p.source}`}))}
          onChange={v=>setReferenceId(v as number|undefined)} style={{width:'100%'}} />
        {reference && <div className="freight-reference">
          <strong>{reference.name}</strong>
          <span>快递内箱：{reference.express_dimensions?.join(' × ') || '未维护'}{reference.express_dimensions ? ' cm' : ''}</span>
          <span>大货内箱：{reference.bulk_dimensions?.join(' × ') || '未维护'}{reference.bulk_dimensions ? ' cm' : ''}</span>
          <span>标配重量：{reference.weight_kg ? `${reference.weight_kg} kg（不等同打包毛重）` : '未维护'}</span>
          <span>请核对实际外包装后填写下方，不自动加宽或加高。</span>
        </div>}
        {plan.full>0 && <><label>{mode==='carton'?'每整箱外包装与毛重':mode==='manual'?'每包实际包装与毛重':'每单件包裹外包装与毛重'}</label>
        <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label}<Input aria-label={label} value={measurements[key]} onChange={v=>setOverrides(current=>({...current,[key]:v}))} placeholder="必填" inputMode="decimal" /></label>)}</div></>}
        {plan.tail>0 && <div className="freight-tail"><strong>尾箱：{plan.tail} {unit}合装1箱</strong><p className="freight-hint">填写实际尾箱外尺寸和毛重，不自动套整箱或单件尺寸。</p>
          <div className="freight-measures">{fields.map(({key,label})=><label key={key}>{label.replace('单包','尾箱')}<Input aria-label={`尾箱${label}`} value={tailMeasurements[key]} onChange={v=>setTail(current=>({...current,[key]:v}))} placeholder="必填实际值" inputMode="decimal"/></label>)}</div>
        </div>}
        <div className="freight-locations">
          <label>发货地<Select aria-label="发货地" value={origin} optionList={(catalog.data?.origins??['金华','山东']).map(v=>({value:v,label:v}))} onChange={v=>setOrigin(String(v))}/></label>
          <label>目的省份<Select aria-label="目的省份" value={province} filter={optionMatcher} optionList={(catalog.data?.provinces??[]).map(v=>({value:v,label:v}))} onChange={v=>setProvince(String(v))}/></label>
          <label>目的城市<Input aria-label="目的城市" value={city} onChange={setCity} placeholder="如深圳，便于识别加收"/></label>

        </div>
        <Button theme="solid" type="primary" block loading={calculate.isFetching} disabled={!current} onClick={()=>void calculate.refetch()}>重新试算参考运费</Button>
        <span className="freight-hint">{inputHint}</span>
        {catalog.isError && <Banner type="danger" description="运费参考表读取失败"><Button onClick={()=>void catalog.refetch()}>重新读取</Button></Banner>}
        {current && calculate.isError && <Banner type="danger" description={calculate.error.message}/>}
      </div>
    </SectionCard>
    <div className="freight-results">
      <div className="freight-result-heading"><h3>快递参考价</h3><span>人民币 · {catalog.data?.version || '参考报价表'}</span></div>
      <Banner type="info" closeIcon={null} description="大概估算，最终以快递实际账单为准。未列明的税费、物料及超区等杂费不包含在内。"/>
      {!result && <div className="freight-empty"><strong>{current && calculate.isError ? '试算暂未完成，请重试' : ready ? '正在更新参考运费…' : '补齐商品、数量和对应包装资料'}</strong><p>按各家计泡、进位和重量档分别计算，附加费用单独列出。</p></div>}
      {result && <>
        <p className="freight-result-summary">{plan.summary}</p>
        {options.length===0 && <div className="freight-empty"><strong>这组条件没有可用的表内报价</strong><p>请检查下方限制说明，或向承运商单独询价。</p></div>}
        {options.map((option,index)=><article className={`freight-option ${index===0?'is-lowest':''}`} key={option.provider}>
          <header><div><strong>{option.provider}</strong>{index===0 && <span className="freight-lowest-label">当前参考最低</span>}</div><div className="freight-total">{money(option.total)}<small>共 {plan.totalPackages} 包，逐包计费</small></div></header>
          {option.parts.map(part=><div className="freight-weight" key={part.label}><span>{part.label} × {part.package_count} 包</span><span>{money(part.amount)} / 包 · 计费重 {kg(Number(part.billed_weight))} kg/包</span></div>)}
          {option.calibration?.used && <p className="freight-hint">原表 {money(option.calibration.baseline_total)}，历史校正 {money(option.calibration.adjustment)}。{option.calibration.message}</p>}
          {onApply && <Button size="small" theme="outline" disabled={Boolean(quoteItems && quoteItems.length>1)} onClick={()=>onApply({amount:option.total,feedback:{estimate:payload,provider:option.provider,source_version:catalog.data!.version,baseline_total:option.calibration?.baseline_total??option.total,reason:'unknown'}})}>带入待确认运费</Button>}
          <details><summary>查看计算明细</summary><div className="freight-breakdown">
            {option.parts.map(part=><div className="freight-part" key={part.label}>
              <strong>{part.label} · {part.package_count} 包合计 {money(part.total)}</strong>
              <span>{part.pricing_mode}</span><span>基础/面单费 {money(part.base_amount)} ＋ 重量费 {money(part.weight_fee)} ＋ 加收 {money(part.surcharge)} ＝ {money(part.amount)} / 包</span>
              {Number(part.per_kg)>0 && <span>重量费：{kg(Number(part.billed_weight))} kg × {formatUnitPrice(part.per_kg,'CNY')} / kg</span>}
              <span>按{part.weight_basis}计费；体积重 {kg(Number(part.volumetric_weight))} kg（长 × 宽 × 高 ÷ {part.divisor}）。</span>
              <span>依据：{part.source}</span>{part.notes.map((note,i)=><span key={i}>{note}</span>)}
            </div>)}
            {option.calibration && <span>{option.calibration.message} 当前同条件记录 {option.calibration.sample_count} 笔。</span>}
          </div></details>
        </article>)}
        {result.unavailable.length>0 && <details className="freight-unavailable"><summary>其他渠道为什么未报价（{result.unavailable.length}）</summary>{result.unavailable.map(r=><p key={r.provider}><strong>{r.provider}</strong>：{r.reason}</p>)}</details>}
        <p className="freight-hint">{result.warnings.join(' ')}</p>
      </>}
    </div>
  </div>
}
