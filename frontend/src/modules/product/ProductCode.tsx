import { useEffect, useId, useRef, useState } from 'react'
import { Button, Modal, Popconfirm, Select, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../shared/api/client'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { AppPagination } from '../../shared/components/AppPagination'
import { formatBeijingTime } from '../../shared/beijing-time'
import { getCustomer, listCustomers } from '../../shared/api/customer'
import RecordSearchSelect from '../../shared/components/RecordSearchSelect'
import { useAuthStore } from '../../shared/store/auth'
import './product-code.css'

type Progress = {
  owner:string; submitted_at:string|null; synced_at:string|null; pending:string[]; returned:boolean
}
type Receipt = {
  progress?:Progress
  suggestions?: {line:string; code:string}[]
  id: number; inquiry_id: number; title: string; status: string; instance_id?: string
  round: number; items: string[]; code_type: string; created_at: string; error?: string
}
type Options = {warning?:string;applicant:string; department:string; people:{id:string;name:string;department_id:string}[]; departments:{id:string;name:string}[]}
type Source = { customer_id?:number; title: string; customer: string; current: boolean; latest?: Receipt }
type SKU = { source_image_url?:string|null; reference_images?:string[]; id: number; code: string; name: string; spec?: string }
type Line = { quote: number; version: number; item: number; previous?: number | null; code?: string | null; name?: string | null }
const path = '/product-code-applications'
const labels: Record<string,string> = {
  pending:'审批中', submitting:'提交中', approved:'已通过', rejected:'已驳回', withdrawn:'已撤回',
  failed:'提交失败', not_sent:'未提交', needs_review:'请核对 OA 原单', skipped:'已跳过',
}
const error = (e: Error) => Toast.error(e.message)
const types = ['组合商品编码', '基础商品编码', '基础+组合编码']

function SkuChoice({sku}:{sku:SKU}) {
  return <ProductChoice src={sku.source_image_url} references={sku.reference_images}>
    <strong>{sku.code}</strong>
    <span>{sku.name}</span>
    {sku.spec && <small>{sku.spec}</small>}
  </ProductChoice>
}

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
              <CodeButton inquiry={r.inquiry_id} recordId={r.id} label="查看进度"/></span>
          </div>)}
          <AppPagination page={page} pageSize={20} total={list.data.total} onPageChange={setPage}/>
        </>}
    </Modal>}
  </>
}

export function CodeButton({inquiry,recordId,line,label='申请商品编码'}:{inquiry:number;recordId?:number;line?:Line;label?:string}) {
  const [open,setOpen] = useState(false)
  return <>
    <button type="button" className="crm-text-action" onClick={()=>setOpen(true)}>{label}</button>
    {open && <CodeDialog recordId={recordId} inquiry={inquiry} line={line} close={()=>setOpen(false)}/>}
  </>
}

function ApprovalProgress({receipt}:{receipt:Receipt}) {
  const progress = receipt.progress
  if(!progress || !receipt.instance_id) return null
  const {owner,submitted_at,synced_at,pending,returned} = progress
  return <div className="pc-progress">
    <div className="pc-bar">
      <span>{owner ? '申请人 '+owner : '审批进度'}{submitted_at && ' · '+formatBeijingTime(submitted_at)+' 提交'}</span>
      {synced_at && <small>上次同步 {formatBeijingTime(synced_at)} · 北京时间</small>}
    </div>
    {receipt.status==='pending' && <div className="pc-waiting" role="status">
      <strong>{returned?'退回修改':'当前处理人'}</strong>
      <span>{pending.join('、') || 'OA 暂未提供处理人'}</span>
    </div>}
  </div>
}

function CodeDialog({inquiry,recordId,line,close}:{inquiry:number;recordId?:number;line?:Line;close:()=>void}) {
  const cache = useQueryClient()
  const formId = useId()
  const userId = useAuthStore(s=>s.user?.id)
  const url = path+'/'+inquiry
  const [apply,setApply] = useState(!line)
  const [keyword,setKeyword] = useState('')
  const [instance,setInstance] = useState('')
  const [selected,setSelected] = useState<SKU>()
  const {data,isError,error:loadError} = useQuery({queryKey:['code-source',inquiry,userId,recordId],queryFn:()=>api.get<Source>(url,recordId ? {record_id:recordId} : {}),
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
        const body = readForm(form)
        await api.post(url,body,{timeout:120000})
        Toast.success('已提交天初 OA')
      } else if(latest && ['sync','withdraw'].includes(kind)){
        await api.post('/oa-instances/'+latest.id+'/'+kind,{})
        Toast.success(kind==='sync'?'已同步审批进度':'已撤回')
      }
    },onError:error,onSettled:()=>Promise.all(['code-source','code-records'].map(key=>cache.invalidateQueries({queryKey:[key]}))),
  })
  const busy = action.isPending
  const canApply = !recordId && data?.current && (!latest || ['rejected','withdrawn','failed','not_sent','skipped'].includes(latest.status))
  const editing = apply && canApply
  const options = useQuery({queryKey:['code-options',inquiry,userId],enabled:!!editing,
    queryFn:()=>api.get<Options>(url+'/options'),retry:false,gcTime:0,refetchOnWindowFocus:false})
  return <Modal visible className="pc-modal" width="min(960px,95vw)" title={line?'关联聚水潭商品':'商品编码申请'} maskClosable={false}
    onCancel={()=>{if(!busy)close()}} footer={editing && options.data ? <>
      <Button theme="borderless" disabled={busy} onClick={close}>取消</Button>
      <Button loading={busy} htmlType="submit" form={formId}>提交天初 OA 审批</Button>
    </> : null}>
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
            <SkuChoice sku={s}/></button>)}
        </div>
        <div className="pc-end"><Button disabled={!selected} loading={busy} onClick={()=>action.mutate({kind:'bind'})}>确认关联 {selected?.code}</Button></div>
      </> : !data ? (isError ? loadError.message : '读取需求中…') : <>
        {!line && <div className="pc-source"><span>定制需求</span><strong>{data.title}</strong></div>}
        {latest && <section><div className="pc-bar"><strong>第 {latest.round} 次 · {labels[latest.status] ?? latest.status}</strong>
          {latest.instance_id && latest.status==='pending' && <div>
            <Button loading={busy} onClick={()=>action.mutate({kind:'sync'})}>立即同步</Button>
            <Popconfirm title="确认撤回本次编码申请？" onConfirm={()=>action.mutate({kind:'withdraw'})}><Button disabled={busy}>撤回申请</Button></Popconfirm>
          </div>}</div>
          <p>{latest.items.join('、')}</p>
          {latest.suggestions?.map(h=><p key={h.line}>{h.line} · 建议编码 {h.code}</p>)}
          <ApprovalProgress receipt={latest}/>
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
        {!recordId && !data.current && <p>本版已归档或修订，请在有效需求申请。</p>}
        {canApply && (options.data ? <ApplyForm inquiry={inquiry} id={formId} options={options.data} data={data} name={line?.name || data.title} busy={busy} submit={form=>action.mutate({kind:'submit',form})}/> :
          options.isError ? <div role="alert">{options.error.message} <Button onClick={()=>options.refetch()}>重新加载</Button></div> : '正在读取 OA 申请资料…')}
      </>}
      {action.isError && <div role="alert">{action.error.message}</div>}
    </div>
  </Modal>
}

function ApplyForm({inquiry,id,options,data,name,busy,submit}:{inquiry:number;id:string;options:Options;data:Source;name:string;busy:boolean;submit:(form:HTMLFormElement)=>void}) {
  const [type,setType] = useState('基础商品编码')
  const [purpose,setPurpose] = useState('销售发货用')
  const [applicant,setApplicant] = useState(options.applicant)
  const [department,setDepartment] = useState(options.department)
  const [customer,setCustomer] = useState(data.customer_id)
  const departmentName = (key:string)=>options.departments.find(d=>d.id===key)?.name
  const counts = new Map<string,number>()
  for(const p of options.people) counts.set(p.name,(counts.get(p.name)??0)+1)
  const people = options.people.map(p=>({value:p.id,label:counts.get(p.name)===1 ? p.name : p.name+' · '+departmentName(p.department_id)}))
  return <form id={id} onSubmit={e=>{e.preventDefault();submit(e.currentTarget)}}>
    {options.warning && <p role="alert">{options.warning}</p>}
    <fieldset disabled={busy} className="pc-fields pc-info">
      <div><span>编码类型</span>
        <Select aria-label="编码类型" value={type} disabled={busy} optionList={types.map(value=>({value,label:value}))} onChange={v=>setType(String(v))}/>
        <input type="hidden" name="code_type" value={type}/>
      </div>
      <div><span>申请人</span>
        <Select aria-label="申请人" filter disabled={busy} value={applicant} optionList={people} onChange={v=>{
          const person=options.people.find(p=>p.id===v)
          if(person){setApplicant(person.id);setDepartment(person.department_id)}
        }}/>
        <input type="hidden" name="applicant" value={applicant}/>
      </div>
      <div><span>归属部门</span>
        <Select aria-label="归属部门" filter disabled={busy} value={department}
          optionList={options.departments.map(d=>({value:d.id,label:d.name}))} onChange={v=>setDepartment(String(v))}/>
        <input type="hidden" name="department" value={department}/>
      </div>
      <div><span>申请用途</span>
        <Select aria-label="申请用途" value={purpose} disabled={busy} onChange={v=>setPurpose(String(v))}
          optionList={['大货生产用','销售发货用'].map(value=>({value,label:value}))}/>
        <input type="hidden" name="purpose" value={purpose}/>
      </div>
      {purpose==='销售发货用' && <div className="pc-customer"><span>销售客户名称</span>
        <RecordSearchSelect scope="product-code-customer" enabled disabled={busy} placeholder="按客户名称或编号搜索"
          value={customer} fallbackLabel={customer===data.customer_id?data.customer:undefined} list={listCustomers}
          lookup={getCustomer} labelOf={c=>c.name} onChange={c=>setCustomer(c?.id)}/>
        <input type="hidden" name="customer_id" value={customer??''}/>
      </div>}
    </fieldset>
    {['基础','组合'].map(kind=>
      <fieldset className="pc-group" key={kind} hidden={!type.includes(kind)} disabled={!type.includes(kind) || busy}>
        <Rows inquiry={inquiry} name={name} combo={kind==='组合'}/>
      </fieldset>)}
  </form>
}

function Rows({name,combo,inquiry}:{name:string;combo:boolean;inquiry:number}) {
  const [keys,setKeys] = useState([0])
  const seq = useRef(0)
  const title = combo?'组合商品':'基础商品'
  return <div>{keys.map((key,i)=><CodeRow key={key} combo={combo} inquiry={inquiry} title={title}
    initial={key===0?name:''} index={i} remove={keys.length>1 ? ()=>setKeys(keys.filter(k=>k!==key)) : undefined}/>)}
    <Button htmlType="button" disabled={keys.length>=30} onClick={()=>setKeys([...keys,++seq.current])}>＋ 添加{title}</Button>
  </div>
}

function CodeRow({combo,inquiry,title,initial,index,remove}:{
  combo:boolean;inquiry:number;title:string;initial:string;index:number;remove?:()=>void
}) {
  const [name,setName]=useState(initial)
  const [size,setSize]=useState('')
  const [custom,setCustom]=useState(true)
  const inputs={name:name.trim(),size:size.trim(),customized:custom}
  return <section data-row={combo?'combo':'basic'}>
    <div className="pc-bar"><strong>{title}编码信息</strong>
      {remove && <button type="button" className="crm-text-action" onClick={remove}>移除</button>}</div>
    <div className="pc-fields pc-line">
      {combo ? <label><span>主商品编码</span><input required name="primary_product_code"/></label> : <>
        <label><span>商品名称</span><input required name="product_name" value={name} maxLength={200} onChange={e=>setName(e.target.value)}/></label>
        <label><span>是否定制</span><select name="customized" onChange={e=>setCustom(e.target.value==="是")}><option>是</option><option>否</option></select></label>
        <label><span>商品尺寸</span><input required name="size" value={size} maxLength={200} onChange={e=>setSize(e.target.value)} placeholder="长 × 宽 × 高"/></label>
        <label><span>产品重量（kg）</span><input required type="number" step="0.000001" min="0.000001" name="weight"/></label>
      </>}
    </div>
    <CodeSuggestion key={JSON.stringify(inputs)} inquiry={inquiry} kind={combo ? "combo":"basic"} inputs={inputs}/>
    <div className="pc-excel">
      <div className="pc-bar">
        <strong>{combo?'组合商品明细':'基础商品编码信息表'}</strong>
        <Button htmlType="button" theme="borderless" onClick={e=>{
          const row=e.currentTarget.closest('section')
          if(row?.querySelector('[data-unconfirmed]')) return Toast.warning('请先确认建议编码或取消推荐')
          const hint=row?.querySelector<HTMLInputElement>('[name=suggestion]')?.value
          const query=hint ? '?code='+encodeURIComponent(JSON.parse(hint).code) : ''
          api.download(path+'/templates/'+(combo?'combo':'basic')+query).catch(error)
        }}>下载 Excel 模板</Button>
      </div>
      <label>
        <input type="file" required name="sheet" accept=".xlsx" aria-label={title+' Excel 文件 '+(index+1)}/>
      </label>
      <small>上传填写好的 Excel 文件（.xlsx），每份不超过 20 MB</small>
    </div>
  </section>
}

function readForm(form: HTMLFormElement) {
  const rows = Array.from(form.querySelectorAll<HTMLElement>('fieldset:not([hidden]) [data-row]'))
  if (rows.length > 30) throw new Error('每次最多申请 30 行')
  const value = (elem: Element, key: string) => elem.querySelector<HTMLInputElement>('[name="'+key+'"]')?.value.trim()
  const metadata = {
    code_type: value(form, 'code_type'), purpose: value(form, 'purpose'),
    applicant:value(form,'applicant'), department:value(form,'department'),
    customer_id: value(form,'customer_id') || undefined, basic_items: [] as object[], combo_items: [] as object[],
  }
  if(metadata.purpose==='销售发货用' && !metadata.customer_id){
    form.querySelector<HTMLElement>('.pc-customer')?.scrollIntoView({block:'center'})
    throw new Error('请从客户中心选择销售客户')
  }
  const body = new FormData()
  for (const row of rows) {
    const file = row.querySelector<HTMLInputElement>('input[type=file]')?.files?.[0]
    if (!file?.size || !file.name.toLowerCase().endsWith('.xlsx') || file.size > 20 * 1024 * 1024) {
      throw new Error('请为每行选择不超过 20 MB 的 .xlsx 文件')
    }
    body.append('files', file)
    if (row.querySelector('[data-unconfirmed]')) {
      row.querySelector<HTMLInputElement>('[aria-label="建议编码"]')?.focus()
      throw new Error('请确认建议编码，或取消推荐后再提交')
    }
    const confirmed = value(row, 'suggestion')
    const suggestion = confirmed ? JSON.parse(confirmed) : undefined
    if (row.dataset.row === 'basic') {
      metadata.basic_items.push({suggestion,...Object.fromEntries(
        ['product_name','customized','weight','size'].map(k => [k,value(row,k)]))})
    } else {
      metadata.combo_items.push({suggestion,primary_product_code: value(row, 'primary_product_code')})
    }
  }
  body.append('metadata', JSON.stringify(metadata))
  return body
}

function otherCodes(form:HTMLFormElement | null) {
  const choices=form?.querySelectorAll<HTMLInputElement>('fieldset:not([hidden]) [name=suggestion]')
  return Array.from(choices ?? [], field=>String(JSON.parse(field.value).code))
}

function CodeSuggestion({inquiry,kind,inputs}:{
  inquiry:number;kind:'basic'|'combo';inputs:{name:string;size:string;customized:boolean}
}) {
  const container=useRef<HTMLDivElement>(null)
  const ready=kind==='basic' && !!inputs.name && !!inputs.size
  const [mode,setMode]=useState<'auto'|'manual'|'off'>(ready?'auto':'off')
  const [term,setTerm] = useState('')
  const [manual,setManual] = useState<SKU>()
  const [exclude,setExclude] = useState('')
  const [enabled,setEnabled]=useState(false)
  useEffect(()=>{
    if(!ready || mode!=='auto') return
    const timer=setTimeout(()=>{
      setExclude(otherCodes(container.current?.closest('form') ?? null).join(','))
      setEnabled(true)
    },500)
    return ()=>clearTimeout(timer)
  },[ready,mode])
  const [edited,setEdited] = useState<string>()
  const [confirmed,setConfirmed] = useState(false)
  const user = useAuthStore(s=>s.user?.id)
  const automatic=useQuery({
    queryKey:['code-automatic',user,inquiry,inputs,enabled?exclude:null],enabled:enabled && mode==='auto',
    queryFn:({signal})=>api.post<(SKU & {suggested:string}) | null>(path+'/'+inquiry+'/recommend',
      {...inputs,exclude:exclude?exclude.split(','):[]},{signal}),
    retry:false,gcTime:0,staleTime:Infinity,refetchOnWindowFocus:false,
  })
  const reference=mode==='auto'?automatic.data:manual
  const search = useQuery({
    queryKey:['code-reference',user,kind,term.trim()], enabled:mode==='manual' && !reference && !!term.trim(),
    queryFn:()=>api.get<SKU[]>('/quote-fulfillment-skus',{keyword:term.trim(),reference_kind:kind}),
  })
  const hint = useQuery({
    queryKey:['recommend-code',user,inquiry,kind,manual?.id,exclude], enabled:!!manual,
    queryFn:()=>api.get<{code:string|null;reference_code:string}>(path+'/'+inquiry+'/recommend',
      {reference_id:manual!.id,kind,exclude}), retry:false, gcTime:0, refetchOnWindowFocus:false,
  })
  const proposed=mode==='auto'?automatic.data?.suggested:hint.data?.code
  const candidate = edited ?? proposed ?? ''
  const valid = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(candidate)
  function switchMode(next:'manual'|'off') {
    setManual(undefined)
    setEdited(undefined)
    setConfirmed(false)
    setMode(next)
    setTerm('')
  }
  const change=<button type="button" className="crm-text-action" onClick={()=>switchMode('manual')}>手动选择参考商品</button>
  if(mode==='off') return <div className="pc-recommend-start">
    {kind==='basic' && !ready ? <span>填完商品名称和尺寸后自动推荐编码</span> : change}
  </div>
  if(mode==='auto' && !reference) return <div ref={container} className="pc-recommend-start" role="status">
    <span>{!enabled || automatic.isPending ? '正在匹配相似商品…' :
      automatic.isError ? '暂时无法自动推荐' : '未找到合适的参考商品，可跳过推荐'}</span>{change}
  </div>
  return <div className="pc-recommend" data-unconfirmed={reference && !confirmed ? true : undefined}>
    <div className="pc-bar">
      <strong>{confirmed?'已确认建议编码':mode==='auto'?'自动推荐编码':'推荐编码'}</strong>
      <button type="button" className="crm-text-action" onClick={()=>switchMode('off')}>取消推荐</button>
    </div>
    {!reference ? <>
      <input aria-label="搜索参考商品" placeholder="搜索相似商品名称或编码" maxLength={100}
        value={term} onChange={e=>setTerm(e.target.value)} onKeyDown={e=>{if(e.key==='Enter')e.preventDefault()}}/>
      {term.trim() && <div className="pc-results">
        {search.isLoading ? '搜索中…' : search.isError ? search.error.message :
          !search.data?.length ? '没找到同类型商品，请换个关键词' :
          search.data.map(s=><button type="button" key={s.id} onClick={e=>{
            setExclude(otherCodes(e.currentTarget.form).join(','))
            setManual(s)
          }}>
            <SkuChoice sku={s}/></button>)}
      </div>}
    </> : <>
      <div className="pc-bar pc-reference" aria-label="参考商品"><SkuChoice sku={reference}/>
        {change}</div>
      {manual && hint.isLoading ? '正在核对编码…' : manual && hint.isError ? hint.error.message :
        manual && hint.data?.reference_code !== reference.code ? '商品编码已变化，请重选' : <>
        <div className="pc-recommend-edit">
          <input aria-label="建议编码" placeholder="填写建议编码" maxLength={64} value={candidate}
            onKeyDown={e=>{if(e.key==='Enter')e.preventDefault()}}
            onChange={e=>{setEdited(e.target.value);setConfirmed(false)}}/>
          <Button htmlType="button" disabled={!valid || confirmed} onClick={e=>{
            if(otherCodes(e.currentTarget.closest('form')).some(code=>code.toUpperCase()===candidate.toUpperCase()))
              return Toast.warning('本次申请已有相同编码，请修改后确认')
            setEdited(candidate)
            setConfirmed(true)
          }}>{confirmed?'已确认':'确认编码'}</Button>
        </div>
        {confirmed && <input type="hidden" name="suggestion" value={JSON.stringify({
          reference_id:reference.id,reference_code:reference.code,code:candidate})}/>}
        <small role="status">{confirmed ? '下载的 Excel 副本会带上建议编码。修改 C8 后，请在此同步修改并确认，正式编码以聚水潭为准' :
          candidate && !valid ? '请以字母或数字开头，只用字母、数字、短横线或下划线' :
          proposed ? '按同格式历史最高序号递增，可修改，确认后随 OA 申请理由发送' :
          '无法确定编号规律或序号已用完，可手填建议编码或取消推荐'}</small>
      </>}
    </>}
  </div>
}
