import { displayVolume } from './freight-volume'
import { useRef, useState } from 'react'
import { Button, Input, Modal } from '@douyinfe/semi-ui'
import { IconComment } from '@douyinfe/semi-icons'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { formatMoney } from '../../shared/components/money'

export type Trial = {
  product: string
  mode: string
  manualWeight: boolean
  packing: {package_count:number; length_cm?:number; width_cm?:number; height_cm?:number; weight_kg?:number}[]
}
type Props = {
  quoteTrial?: Trial
  skuId: number
  userId?: number
  origin: string
  province: string
  city: string
  quantity: string
  unit: string
  grossKg?: number
  packages?: number
  volume?: number
  reference?: [number, number]
}
type RecordItem = {
  shared?: boolean
  id: number
  date: string
  quantity: string
  gross_kg?: string | null
  packages: number | null
  volume: string | null
  amount: string
  provider: string
  reference: [number, number] | null
}
type Band = [string, string]
type Comparison = {
  provider:string; count:number; paired:number; volume:Band|null; gross_kg:Band|null
  recommended:'volume'|'gross_kg'|null; adjusted?:Band; tested:number; held:number
  mae?:{volume:string;gross_kg:string}
}

function range(band?:Band|null) {
  if (!band) return '暂无依据'
  const [low,high] = band.map(x=>formatMoney(x,'CNY'))
  return low === high ? low : `${low} – ${high}`
}

function ComparisonRows({rows, volume, grossKg}:{rows:Comparison[];volume?:number;grossKg?:number}) {
  if (!rows.length) return <p className="freight-hint">同线路暂无询价对比</p>
  return <div className="freight-comparison">
    <div className="freight-comparison-line">
      <strong>物流公司</strong><strong>按方参考</strong><strong>按重参考</strong>
    </div>
    {rows.map(r=><div className="freight-comparison-item" key={r.provider}>
      <div className="freight-comparison-line">
        <span>{r.provider}</span>
        <span>{volume ? range(r.volume) : '待填体积'}</span>
        <span>{grossKg ? range(r.gross_kg) : '待补毛重'}</span>
      </div>
      <p className="freight-hint">
        {r.count} 笔询价 · {r.paired} 笔有毛重 · {r.recommended
          ? <strong>{r.recommended === 'volume' ? '按方更接近历史询价' : '按重更接近历史询价'}</strong>
          : !r.volume || !r.gross_kg ? '数据不足或超出历史范围' : '暂不推荐计费方式'}
        {r.mae && ` · 验证 ${r.tested} 笔，平均每票相差（按方 ¥${r.mae.volume}、按重 ¥${r.mae.gross_kg}）`}
      </p>
      {r.adjusted && <p>询价修正参考 <strong>{range(r.adjusted)}</strong></p>}
    </div>)}
    <p className="freight-hint">按同商品、同仓、同目的城市的历史询价估算，实际费用请向承运商确认</p>
  </div>
}


const endpoint = '/logistics/freight-inquiries'

export default function FreightInquiry(p: Props) {
  const quick = p.quoteTrial
  const [draft, setDraft] = useState<{volume:string; packages:string; provider:string; amount:string} | null>(null)
  const [weight, setWeight] = useState<string>()
  const autoWeight = draft && Number(draft.packages) === p.packages ? p.grossKg : undefined
  const gross = weight ?? (autoWeight ? String(autoWeight) : '')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  const [saved, setSaved] = useState<RecordItem>()
  const request = useRef({body:'', id:''})
  const busy = useRef(false)
  const route = {sku_id:p.skuId, origin:p.origin, province:p.province, city:p.city}
  const params = new URLSearchParams({...route, sku_id:String(p.skuId)})
  const history = useQuery({
    queryKey:['freight-inquiries', p.userId, params.toString()],
    queryFn:()=>api.get<RecordItem[]>(endpoint+'?'+params),
    retry:false, refetchInterval:300000,
  })
  const comparisonParams = new URLSearchParams(params)
  if (p.volume && p.volume <= 100000) comparisonParams.set('volume', String(p.volume))
  if (p.grossKg) comparisonParams.set('gross_kg', String(p.grossKg))
  if (p.reference) {
    comparisonParams.set('low',String(p.reference[0]))
    comparisonParams.set('high',String(p.reference[1]))
  }
  const comparisonKey = comparisonParams.toString()
  const comparison = useQuery({
    queryKey:['freight-inquiry-comparison',p.userId,comparisonKey],
    queryFn:()=>api.get<Comparison[]>(endpoint+'/comparison?'+comparisonKey),
    retry:false, refetchInterval:300000,
  })
  const update = (field: 'provider'|'amount'|'packages'|'volume', value:string) => {
    if (draft && !busy.current) { setDraft({...draft,[field]:value}); setError('') }
  }
  const submit = async () => {
    if (!draft || busy.current) return
    const {volume, packages, provider, amount} = draft
    if (!provider.trim()) return setError('请填写物流公司')
    if (!/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount)>=1e12) return setError('运费请填非负人民币金额，最多两位小数')
    if (!quick && (!/^\d+(\.\d{1,6})?$/.test(volume) || Number(volume)<=0 || Number(volume)>100000))
      return setError('请补填整票体积（m³），大于 0 且不超过 100000，最多六位小数')
    if (!quick && (!/^\d+$/.test(packages) || Number(packages)<1 || Number(packages)>100000))
      return setError('请填写 1 至 100000 的整数包裹数')
    if (gross && (!/^\d+(\.\d{1,3})?$/.test(gross) || Number(gross) <= 0 || Number(gross) > 1e9))
      return setError('总毛重请填正数，最多三位小数，未知可留空')
    const body = { ...route, quantity:p.quantity, volume:volume || undefined, packages:packages ? Number(packages) : undefined,
      quote_trial:quick ? {mode:quick.mode, packing:quick.packing} : undefined, provider:provider.trim(),
      gross_kg:gross || undefined, weight_source:gross ? (weight == null && !quick?.manualWeight ? 'packaging' : 'manual') : undefined,
      amount, currency:'CNY', reference:Number(volume)===p.volume ? p.reference : undefined }
    busy.current = true
    setPending(true)
    setError('')
    try {
      const key = JSON.stringify(body)
      if (request.current.body !== key) request.current = {body:key,id:crypto.randomUUID()}
      const result = await api.post<RecordItem>(endpoint,{...body,request_id:request.current.id})
      setSaved(result)
      setDraft(null)
      void history.refetch()
      void comparison.refetch()
    } catch (e) {
      setError(e instanceof Error ? e.message : '保存失败，请重试')
    } finally { busy.current=false; setPending(false) }
  }
  return <section aria-label="物流询价" className="freight-history freight-card freight-inquiry">
    <div className="freight-result-heading">
      <h3><span className="ds-head"><span className="ds-icon is-sm tone-purple"><IconComment size="small" /></span><span className="ds-head-title">{quick ? '没有参考价或价格有差异？' : '物流询价'}</span></span></h3>
      <Button size="small" onClick={()=>{
        setError('')
        setWeight(undefined)
        request.current={body:'',id:''}
        setDraft({provider:'',amount:'',volume:p.volume ? String(p.volume) : '',packages:p.packages ? String(p.packages) : ''})
      }}>{quick ? '记录询价（选填）' : '录入物流询价'}</Button>
    </div>
    {comparison.isPending ? <p className="freight-hint">正在比较物流询价…</p> : comparison.isError ? <p role="alert">询价对比读取失败<Button onClick={()=>void comparison.refetch()}>重试</Button></p>
      : <ComparisonRows rows={comparison.data ?? []} volume={p.volume} grossKg={p.grossKg} />}
    {saved && <p role="status" className="freight-inquiry-saved">已保存 {saved.provider} · {formatMoney(saved.amount,'CNY')}</p>}
    {history.isError ? <p role="alert">历史询价读取失败，仍可录入<Button onClick={()=>void history.refetch()}>重试</Button></p>
      : history.data?.length ? <>
        <p className="freight-hint">同商品 · {p.origin}仓到{p.province}{p.city} · 最近询价</p>
        {history.data.map(row=><div className="freight-result-heading freight-inquiry-row" key={row.id}>
          <div style={{overflowWrap:'anywhere'}}>{row.provider} · {row.shared ? '同事询价' : '我的询价'}
            <p className="freight-hint">{row.date} · {row.quantity} {p.unit}{row.packages && ` · ${row.packages} 包`}{row.volume && ` · ${displayVolume(row.volume)}`}{row.gross_kg && ` · ${row.gross_kg} kg`}</p>
          </div>
          <strong style={{whiteSpace:'nowrap'}}>{formatMoney(row.amount,'CNY')}</strong>
        </div>)}
      </> : history.isPending && <p className="freight-hint">正在查询…</p>}
    {draft && <Modal visible title="录入物流询价" width="min(460px, 94vw)"
      onCancel={()=>{if(!busy.current)setDraft(null)}} footer={<>
        <Button disabled={pending} type="tertiary" onClick={()=>setDraft(null)}>取消</Button>
        <Button loading={pending} theme="solid" onClick={()=>void submit()}>保存询价</Button>
      </>}>
      {quick && <strong>{quick.product}</strong>}
      <p>{p.origin}仓 → {p.province}{p.city} · {p.quantity} {p.unit}</p>
      {quick && <p className="freight-hint">
        {[draft.packages && draft.packages+' 包', draft.volume && displayVolume(draft.volume), gross && gross+' kg'].filter(Boolean).join(' · ')}
        {quick.packing.map((pack,i)=>pack.length_cm && pack.width_cm && pack.height_cm ?
          <span key={i} style={{display:'block'}}>{pack.package_count} 包 × {pack.length_cm} × {pack.width_cm} × {pack.height_cm} cm</span> : null)}
      </p>}
      <div className="freight-locations">
        {!quick && <>
        <label>整票体积（m³）<Input inputMode="decimal" value={draft.volume} onChange={v=>update('volume',v)}/></label>
        <label>包裹数（包）<Input inputMode="numeric" value={draft.packages} onChange={v=>update('packages',v)}/></label>
        <label style={{gridColumn:'1 / -1'}}>整票总毛重（kg，可选）
          <Input aria-label="整票总毛重" value={gross} placeholder="重量不全可留空" inputMode="decimal"
            onChange={v=>{if(!busy.current){setWeight(v);setError('')}}} />
        </label>
        </>}
        <label>物流公司<Input placeholder="如三志、安能" maxLength={64} value={draft.provider} onChange={v=>update('provider',v)}/></label>
        <label>整票运费（元）<Input inputMode="decimal" placeholder="物流公司报价" value={draft.amount} onChange={v=>update('amount',v)}/></label>
      </div>
      {p.reference && Number(draft.volume)===p.volume && <p>本次参考区间 {p.reference.map(v=>formatMoney(v,'CNY')).join(' – ')}</p>}
      <p className="freight-hint">有相应数据权限的同事可查看。保存不改变客户报价或结算金额</p>
      {error && <p role="alert" style={{color:'var(--semi-color-danger)'}}>{error}</p>}
    </Modal>}
  </section>
}

