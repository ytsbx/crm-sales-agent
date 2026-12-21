import { useRef, useState } from 'react'
import { Button, Modal, Popconfirm, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { AppPagination } from '../../shared/components/AppPagination'
import { formatBeijingTime } from '../../shared/beijing-time'
import './product-code.css'

type Receipt = {
  id: number; inquiry_id: number; title: string; status: string; instance_id?: string
  round: number; items: string[]; code_type: string; created_at: string; error?: string
}
type Source = { title: string; customer: string; current: boolean; latest?: Receipt }
type SKU = { id: number; code: string; name: string; spec?: string }
type Line = { quote: number; version: number; item: number; previous?: number | null; code?: string | null; name?: string | null }
const path = '/product-code-applications'
const labels: Record<string,string> = {
  pending:'审批中', submitting:'提交中', approved:'已通过', rejected:'已驳回', withdrawn:'已撤回',
  failed:'提交失败', not_sent:'未提交', needs_review:'请核对 OA 原单', skipped:'已跳过',
}
const error = (e: Error) => Toast.error(e.message)
const types = ['基础商品编码', '组合商品编码', '基础+组合编码']

export function ApplicationRecords() {
  const [open,setOpen] = useState(false)
  const [page,setPage] = useState(1)
  const list = useQuery({ queryKey:['code-records',page], enabled:open,
    queryFn:()=>api.get<{items:Receipt[];total:number}>(path,{page}) })
  return <>
    <Button onClick={()=>setOpen(true)}>编码申请记录</Button>
    {open && <Modal visible title="商品编码申请记录" width="min(940px,94vw)" footer={null} onCancel={()=>setOpen(false)}>
      {list.isLoading ? '正在读取…' : list.isError ? list.error.message : !list.data?.items.length ? '暂无申请记录' :
        <><div className="pc-record pc-heading"><span>定制需求</span><span>申请明细</span><span>申请时间</span><span>审批结果</span></div>
          {list.data.items.map(r=><div key={r.id} className="pc-record">
            <span>{r.title}</span><span>{r.code_type} · 第 {r.round} 次<br/>{r.items.join('、')}</span>
            <span>{formatBeijingTime(r.created_at)}</span><span>{labels[r.status] ?? r.status}<br/>
              <CodeButton inquiry={r.inquiry_id} label="查看进度"/></span>
          </div>)}
          <AppPagination page={page} pageSize={20} total={list.data.total} onPageChange={setPage}/>
        </>}
    </Modal>}
  </>
}

export function CodeButton({inquiry,line,label='申请商品编码'}:{inquiry:number;line?:Line;label?:string}) {
  const [open,setOpen] = useState(false)
  return <>
    <button type="button" className="crm-text-action" onClick={()=>setOpen(true)}>{label}</button>
    {open && <CodeDialog inquiry={inquiry} line={line} close={()=>setOpen(false)}/>}
  </>
}

function CodeDialog({inquiry,line,close}:{inquiry:number;line?:Line;close:()=>void}) {
  const cache = useQueryClient()
  const url = path+'/'+inquiry
  const [apply,setApply] = useState(!line)
  const [keyword,setKeyword] = useState('')
  const [instance,setInstance] = useState('')
  const [selected,setSelected] = useState<SKU>()
  const {data,isError,error:loadError} = useQuery({queryKey:['code-source',inquiry],queryFn:()=>api.get<Source>(url),
    refetchInterval:q=>['pending','submitting'].includes(q.state.data?.latest?.status ?? '') ? 30000 : false})
  const results = useQuery({queryKey:['code-sku',keyword], enabled:!!keyword.trim() && !apply,
    queryFn:()=>api.get<SKU[]>('/quote-fulfillment-skus',{keyword:keyword.trim()})})
  const latest = data?.latest
  const action = useMutation({
    mutationFn:async ({kind,form}:{kind:string;form?:HTMLFormElement})=>{
      if(kind==='bind' && line && selected){
        await api.post('/quotes/'+line.quote+'/versions/'+line.version+'/items/'+line.item+'/fulfillment-sku',
          {sku_id:selected.id,sku_code:selected.code,previous_sku_id:line.previous ?? null})
        await Promise.all(['quote-version','quote-order-submission'].map(key=>cache.invalidateQueries({queryKey:[key]})))
        Toast.success('下单商品已关联')
        close()
      } else if (kind==='adopt' && latest) {
        await api.post('/oa-instances/'+latest.id+'/resolve',{action:'adopt',instance_id:instance.trim()})
        Toast.success('已核对并关联 OA 原单')
      } else if (form) {
        const body = await readForm(form)
        await api.post(url,body,{timeout:120000})
        Toast.success('已提交天初 OA')
      } else if(latest && ['sync','withdraw'].includes(kind)){
        await api.post('/oa-instances/'+latest.id+'/'+kind,{})
        Toast.success(kind==='sync'?'已同步审批进度':'已撤回')
      }
    },onError:error,onSettled:()=>Promise.all(['code-source','code-records'].map(key=>cache.invalidateQueries({queryKey:[key]}))),
  })
  const busy = action.isPending
  const canApply = data?.current && (!latest || ['rejected','withdrawn','failed','not_sent','skipped'].includes(latest.status))
  return <Modal visible width="min(880px,95vw)" title={line?'关联聚水潭商品':'商品编码申请'} maskClosable={false}
    onCancel={()=>{if(!busy)close()}} footer={null}>
    <div className="pc-panel">
      {line && <div className="pc-bar">
        <strong>{line.name || data?.title}</strong>
        <div>{['选择已有商品','申请新编码'].map((v,i)=><button key={v} aria-pressed={apply===!!i} onClick={()=>setApply(!!i)} disabled={busy}>{v}</button>)}</div>
      </div>}
      {!apply && line ? <>
        <p>仅显示聚水潭已启用的商品。请核对款式与规格，选择后保留原报价金额。</p>
        <input autoFocus placeholder="输入商品编码或名称搜索" value={keyword} onChange={e=>{setKeyword(e.target.value);setSelected(undefined)}}/>
        <div className="pc-results">{!keyword.trim() ? (line.code ? '当前编码 · '+line.code : '请输入关键词') :
          results.isLoading ? '搜索中…' : results.isError ? results.error.message : !results.data?.length ? '没有匹配的在用商品，请确认编码已同步。' :
          null}
          {results.data?.map(s=><button key={s.id} aria-pressed={s.id===selected?.id} onClick={()=>setSelected(s)}>
            <strong>{s.code}</strong><span>{s.name}</span><span>{s.spec}</span></button>)}
        </div>
        <div className="pc-end"><Button disabled={!selected} loading={busy} onClick={()=>action.mutate({kind:'bind'})}>确认关联 {selected?.code}</Button></div>
      </> : !data ? (isError ? loadError.message : '读取需求中…') : <>
        {!line && <strong>{data.title}</strong>}
        {latest && <section><div className="pc-bar"><strong>第 {latest.round} 次 · {labels[latest.status] ?? latest.status}</strong>
          {latest.instance_id && latest.status==='pending' && <div>
            <Button loading={busy} onClick={()=>action.mutate({kind:'sync'})}>立即同步</Button>
            <Popconfirm title="确认撤回本次编码申请？" onConfirm={()=>action.mutate({kind:'withdraw'})}><Button disabled={busy}>撤回申请</Button></Popconfirm>
          </div>}</div>
          <p>{latest.items.join('、')}</p>
          {latest.status==='needs_review' && <>
            <p>提交结果未确认，请先查找 OA 原单，避免重复申请。</p>
            <div className="pc-fields">
              <input aria-label="OA 审批实例编号" value={instance} onChange={e=>setInstance(e.target.value)} placeholder="粘贴 OA 审批实例编号"/>
              <Button disabled={!instance.trim()} loading={busy} onClick={()=>action.mutate({kind:'adopt'})}>核对并关联原单</Button>
            </div>
          </>}
          {latest.error && <p role="alert">{latest.error}</p>}
          {latest.status==='approved' && <p>审批已通过。待聚水潭商品同步后，在报价明细逐行选择对应商品。</p>}
        </section>}
        {!data.current && <p>本版已归档或修订，请在有效需求申请。</p>}
        {canApply && <ApplyForm data={data} name={line?.name || data.title} busy={busy} submit={form=>action.mutate({kind:'submit',form})}/>}
      </>}
      {action.isError && <div role="alert">{action.error.message}</div>}
    </div>
  </Modal>
}

function ApplyForm({data,name,busy,submit}:{data:Source;name:string;busy:boolean;submit:(form:HTMLFormElement)=>void}) {
  const [type,setType] = useState(types[0])
  const [purpose,setPurpose] = useState('销售发货用')
  return <form onSubmit={e=>{e.preventDefault();submit(e.currentTarget)}}>
    <fieldset disabled={busy} className="pc-fields">
      <label>编码类型<select name="code_type" value={type} onChange={e=>setType(e.target.value)}>{types.map(t=><option key={t}>{t}</option>)}</select></label>
      <label>申请用途<select name="purpose" value={purpose} onChange={e=>setPurpose(e.target.value)}><option>销售发货用</option><option>大货生产用</option></select></label>
      {purpose==='销售发货用' && <label>销售客户名称<input name="sales_customer" required defaultValue={data.customer}/></label>}
    </fieldset>
    <p>申请人和部门由 OA 账号带入。每行上传一张商品图，系统自动生成 Excel 附件。</p>
    {['基础','组合'].map(kind=>
      <fieldset className="pc-group" key={kind} hidden={!type.includes(kind)} disabled={!type.includes(kind) || busy}>
        <Rows name={name} combo={kind==='组合'}/>
      </fieldset>)}
    <div className="pc-end"><Button htmlType="submit" loading={busy}>提交天初 OA 审批</Button></div>
  </form>
}

function Rows({name,combo}:{name:string;combo:boolean}) {
  const [keys,setKeys] = useState([0])
  const seq = useRef(0)
  const title = combo?'组合商品':'基础商品'
  return <div>{keys.map((key,i)=><section key={key} data-row={combo?'combo':'basic'}>
    <div className="pc-bar"><strong>{title} {i+1}</strong>
      {keys.length>1 && <button type="button" className="crm-text-action" onClick={()=>setKeys(keys.filter(k=>k!==key))}>移除</button>}</div>
    <div className="pc-fields">
      {combo ? <label>主商品编码<input required name="primary_product_code"/></label> : <>
        <label>商品名称<input required name="product_name" defaultValue={key===0?name:''}/></label>
        <label>是否定制<select name="customized"><option>是</option><option>否</option></select></label>
        <label>产品重量（kg）<input required type="number" step="0.000001" min="0.000001" name="weight"/></label>
        <label>商品尺寸<input required name="size" placeholder="长 × 宽 × 高"/></label>
        <label>产品属性<input required name="material" placeholder="如 PVC + 牛津布"/></label>
        <label>包装尺寸<input required name="packing" placeholder="长 × 宽 × 高"/></label>
      </>}
      <label style={{gridColumn:'1 / -1'}}>商品图片（JPG / PNG，最多 2 MB）<input type="file" required name="photo" accept="image/jpeg,image/png"/></label>
    </div>
    {combo && <Parts/>}
  </section>)}
    <Button disabled={keys.length>=30} onClick={()=>setKeys([...keys,++seq.current])}>＋ 添加{title}</Button>
  </div>
}

function Parts(){
  const [keys,setKeys] = useState([0])
  const seq = useRef(0)
  return <>{keys.map(key=><div key={key} className="pc-fields" data-part="">
    <label>配件名称<input required name="name"/></label><label>配件编码<input required name="code"/></label>
    {keys.length>1 && <Button onClick={()=>setKeys(keys.filter(k=>k!==key))}>移除配件</Button>}
  </div>)}<Button disabled={keys.length>=30} onClick={()=>setKeys([...keys,++seq.current])}>＋ 添加配件</Button></>
}

async function readForm(form:HTMLFormElement){
  const rows = Array.from(form.querySelectorAll<HTMLElement>('fieldset:not([hidden]) [data-row]'))
  if(rows.length>30) throw new Error('每次最多申请 30 行')
  const value = (elem:Element,key:string)=>elem.querySelector<HTMLInputElement>('[name="'+key+'"]')?.value.trim()
  const body = {code_type:value(form,'code_type'),purpose:value(form,'purpose'),sales_customer:value(form,'sales_customer'),
    basic_items:[] as object[],combo_items:[] as object[]}
  for(const row of rows){
    const file = row.querySelector<HTMLInputElement>('input[type=file]')?.files?.[0]
    if(!file || file.size>2_000_000) throw new Error('请选择不超过 2 MB 的商品图片')
    const photo = await new Promise<string>((resolve,reject)=>{
      const reader = new FileReader()
      reader.onload=()=>resolve(String(reader.result).split(',')[1])
      reader.onerror=()=>reject(new Error('图片读取失败'))
      reader.readAsDataURL(file)
    })
    if(row.dataset.row==='basic') body.basic_items.push({photo,...Object.fromEntries(
      ['product_name','customized','weight','size','material','packing'].map(k=>[k,value(row,k)]))})
    else body.combo_items.push({photo,primary_product_code:value(row,'primary_product_code'),
      parts:Array.from(row.querySelectorAll('[data-part]'),p=>({name:value(p,'name'),code:value(p,'code')}))})
  }
  return body
}
