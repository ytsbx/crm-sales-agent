import { useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Modal } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { useAuthStore } from '../../shared/store/auth'
import { hasPermission } from '../../app/menu'
import './costing.css'

const fields = { category:'类别', code:'编码', name:'名称', unit:'单位', usage:'单件用量', loss:'损耗 %', price:'单价 ¥', source:'来源依据' }
type Line = Record<keyof typeof fields, string>
type Form = {currency:'CNY'; process:string; sample_round:number|string; suggested_price:string; expected_quantity?:string|null; lines:Line[]}
type Needs = {name:string; code:string; unit:string; amount:string}[]
type Result = {single:string; batch:string|null; rows:string[]; needs?:Needs; comparison_revision?:number|null; changes?:{name:string; cost:string; usage?:string; unit?:string; percent?:string; kind?:string}[]}
type Sheet = Result & {data:Form; revision:number; confirmed:boolean}
type Context = {label:string; origin:string; quantity:string|null; unit:string|null; sheet:Sheet|null; back:string; process:string|null; sample_round:number|null}
const blank = ():Line => ({category:'主料',code:'',name:'',unit:'',usage:'',loss:'0',price:'',source:''})
const money = (n?:string|null) => n == null ? '—' : '¥'+n
const message = (e:unknown) => e instanceof Error ? e.message : '请求失败，请重试'

export default function CostingPage(){
  const { kind,parent,item } = useParams()
  const user = useAuthStore(s=>s.user)
  const sample = kind==='sample'
  const path = '/costing/'+kind+'/'+parent+'/'+item
  const allowed = /^\/costing\/(quote|sample)\/[1-9]\d*\/[1-9]\d*$/.test(path) &&
    ['quote:view','quote:manage','price:manage',...(sample?['sample:view']:[])].every(p=>hasPermission(user,p))
  const query = useQuery({ queryKey:['costing',user?.id,path],queryFn:()=>api.get<Context>(path),
    enabled:allowed,retry:false,gcTime:0,refetchOnWindowFocus:false })
  if(!allowed || !query.data) return <div className="page-container">{!allowed?'无法访问该核价单':query.error?.message || '正在读取核价单'}</div>
  return <Editor key={user?.id+path} context={query.data} path={path} sample={sample}/>
}

function Editor({context:c,path,sample}:{context:Context;path:string;sample:boolean}){
  const [saved,setSaved] = useState(c.sheet)
  const [data,setData] = useState<Form>(saved?.data ?? {currency:'CNY',process:c.process??'',sample_round:c.sample_round??1,
    suggested_price:'',lines:[blank()],...(sample?{expected_quantity:null}:{})})
  const [result,setResult] = useState<Result|null>(saved)
  const [error,setError] = useState('')
  const [busy,setBusy] = useState(false)
  const [explanation,setExplanation] = useState('')
  const [reference,setReference] = useState(false)
  const [confirming,setConfirming] = useState(false)
  const locked = !!saved?.confirmed
  const dirty = saved?.data !== data
  const revision = saved?.revision ?? 0
  const seq = useRef(0)
  const ready = data.process.trim() && Number(data.sample_round)>0 && String(data.suggested_price).trim() &&
    data.lines.length>0 && data.lines.every(row=>Object.values(row).every(v=>String(v??'').trim()))
  function change(patch:Partial<Form>){
    seq.current++
    setData({...data,...patch})
    setResult(locked && saved ? {...saved,batch:null,needs:[]} : null)
    setError('')
    setExplanation('')
  }
  useEffect(()=>{
    if(!dirty || !ready)return
    const id=++seq.current
    const timer=setTimeout(()=>{
      const req=locked ? api.post<Result>(path+'/forecast',{quantity:data.expected_quantity})
        : api.post<Result>(path,{mode:'preview',revision,data})
      req.then(r=>{if(id===seq.current)setResult(r)}).catch(e=>{if(id===seq.current)setError(message(e))})
    },300)
    return ()=>{clearTimeout(timer);seq.current++}
  },[dirty,ready,locked,path,revision,data])
  async function save(mode:'save'|'confirm'){
    setConfirming(false)
    setBusy(true)
    setError('')
    seq.current++
    try{
      const r=await api.post<Sheet>(path,{mode,revision,data})
      setSaved(r);setData(r.data);setResult(r);setExplanation('')
    }catch(e){setError(message(e))}finally{setBusy(false)}
  }
  async function explain(){
    setBusy(true);setError('')
    try{setExplanation((await api.post<{explanation:string}>(path+'/explain',{revision})).explanation)}
    catch(e){setError(message(e))}finally{setBusy(false)}
  }
  const totals=useQuery({queryKey:['costing-requirements',path,revision],enabled:reference&&!sample&&locked,
    queryFn:()=>api.get<{needs:Needs;pending:number[]}>(path+'/requirements'),retry:false,gcTime:0})
  const back=/^\/(quotes|samples)\/\d+([?].*)?$/.test(c.back)?c.back:sample?'/samples':'/quotes'
  return <main className="page-container costing-page">
    <section>
      <header><Link to={back}>← {sample?'返回样品':'返回报价'}</Link><span>{c.origin} · {locked?'已确认':dirty?'未保存':'草稿已保存'}</span></header>
      <h2>{c.label}</h2>
      <div className="cost-grid">
        <label>预计单件成本<strong>{money(result?.single)}</strong></label>
        {sample?<label>{locked?'采购量试算（不保存）':'预计采购量'}<input disabled={busy} inputMode="decimal" placeholder="选填" value={data.expected_quantity??''} onChange={e=>change({expected_quantity:e.target.value.trim()||null})}/></label>
          :<label>报价数量<strong>{Number(c.quantity).toLocaleString('zh-CN',{maximumFractionDigits:3})} {c.unit}</strong></label>}
        {(!sample || data.expected_quantity)&&<label>预计整批成本<strong>{money(result?.batch)}</strong></label>}
        <label>建议单价（元）<input disabled={locked||busy} inputMode="decimal" value={data.suggested_price} onChange={e=>change({suggested_price:e.target.value})}/></label>
      </div>
    </section>
    <section>
      <header><h3>材料与费用</h3>{!locked&&<Button disabled={busy||data.lines.length>=100} onClick={()=>change({lines:[...data.lines,blank()]})}>添加明细</Button>}</header>
      <fieldset disabled={locked||busy}>
        <div className="cost-grid">
          <label>工艺<input value={data.process} onChange={e=>change({process:e.target.value})}/></label>
          <label>样品轮次<input type="number" min="1" value={data.sample_round} onChange={e=>change({sample_round:e.target.value})}/></label>
        </div>
        {data.lines.map((row,i)=><div className="cost-row" key={i}>
          {(Object.keys(fields) as (keyof Line)[]).map(k=>{
            const update=(value:string)=>change({lines:data.lines.map((r,j)=>i===j?{...r,[k]:value}:r)})
            return <label key={k}>{fields[k]}{k==='category'?<select value={row[k]} onChange={e=>update(e.target.value)}>
              {['主料','配件','加工','人工','包装','运费'].map(x=><option key={x}>{x}</option>)}
            </select>:<input value={row[k]} onChange={e=>update(e.target.value)}/>}</label>
          })}
          <label>单件成本<output>{money(result?.rows[i])}</output></label>
          {!locked&&<Button theme="borderless" disabled={data.lines.length===1||busy} onClick={()=>change({lines:data.lines.filter((_,j)=>j!==i)})}>移除</Button>}
        </div>)}
      </fieldset>
      {!!result?.changes?.length && <div className="cost-explain">
        <b>与第 {result.comparison_revision} 次保存的核价比较</b>
        {result.changes.map((r,i)=><div key={i}>
          {r.kind==='added'?'新增 ':r.kind==='removed'?'移除 ':r.kind==='replaced'?'替换 ':''}{r.name}
          {r.usage && Number(r.usage)!==0 && <>　用量{Number(r.usage)>0?'+':''}{r.usage} {r.unit}（{r.percent}%）</>}
         　单件成本{Number(r.cost)>0?'+':''}{r.cost} 元
        </div>)}
      </div>}
      {explanation&&<p className="cost-explain">{explanation}</p>}
    </section>
    <section><header>
      <span role="status">{error||(!ready?'请填写工艺、建议单价及明细':'')}</span>
      <div className="cost-actions">
        {(locked||!!result?.needs?.length)&&<Button onClick={()=>setReference(true)}>查看用量参考</Button>}
        {saved&&!dirty&&<Button disabled={busy} onClick={explain}>AI 分析差异</Button>}
        {!locked&&<><Button disabled={busy||!ready||!dirty} onClick={()=>save('save')}>保存草稿</Button>
          <Button theme="solid" disabled={busy||!ready||!result} onClick={()=>setConfirming(true)}>确认核价</Button></>}
      </div>
    </header></section>
    <Modal visible={confirming} title="确认核价" onCancel={()=>setConfirming(false)} onOk={()=>save('confirm')}>确认后锁定核价单，正式报价保持不变</Modal>
    <Modal visible={reference} title="预计材料用量" footer={null} onCancel={()=>setReference(false)}>
      {result?.needs?.map(n=><p key={n.code}>{n.name}　{n.amount} {n.unit}</p>)}
      {sample&&!result?.needs?.length&&'暂无用量参考'}
      {!sample&&<><h4>整单用量</h4>{totals.error?.message}
        {totals.data?.pending.map(id=><p key={id}><Link onClick={()=>setReference(false)} to={path.replace(/\d+$/,String(id))}>待确认明细 #{id} →</Link></p>)}
        {totals.data?.needs.map((n,i)=><p key={i}>{n.name}　{n.amount} {n.unit}</p>)}</>}
    </Modal>
  </main>
}
