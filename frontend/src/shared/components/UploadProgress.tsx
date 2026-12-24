import { useInquiryTask, clearInquiryTask } from '../../modules/knowledge/inquiryTask'
import { OrderNumber } from './OrderNumber'
import { useEffect, useState } from 'react'
import { dismissOrder, inFlight, startOrder, useOrderTasks } from '../../modules/quote/orderTasks'
import { create } from 'zustand'
import { Toast } from '@douyinfe/semi-ui'
import { currentAuthEpoch, useAuthStore } from '../store/auth'
import { queryClient } from '../query-client'
import { api } from '../api/client'
import './upload-progress.css'

type Stage = { label: string; fraction?: number; speed?: number; remaining?: number }
const mb = (n:number) => (n/1048576).toFixed(1)+' MB'

function duration(seconds:number) {
  const s = Math.max(1,Math.ceil(seconds))
  return s < 60 ? s+' 秒' : Math.floor(s/60)+' 分'+(s%60 ? ' '+s%60+' 秒' : '')
}

type Task = { id:number; name:string; size:number; stage:Stage; failure?:string; retry?:()=>void; group?:string }
const useTasks = create<{tasks:Task[]}>(()=>({tasks:[]}))
let nextId = 0
const waiting: Array<()=>Promise<void>> = []
let running = 0
function pump() {
  while (running < 2 && waiting.length) {
    running++
    const start = waiting.shift()!
    void start().finally(()=>{running--;pump()})
  }
}
const controllers = new Map<number, AbortController>()
function remove(id:number) {
  useTasks.setState(({tasks})=>({tasks:tasks.filter(task=>task.id!==id)}))
}

function guardLeave(e:BeforeUnloadEvent) {
  if (!controllers.size) return
  e.preventDefault()
  e.returnValue = ''
}

useAuthStore.subscribe((state,previous)=>{
  if (state.token !== previous.token) {
    for (const controller of controllers.values()) controller.abort()
    controllers.clear()
    waiting.length = 0
    window.removeEventListener('beforeunload',guardLeave)
    useTasks.setState({tasks:[]})
  }
})

export function useUploading(group:string) {
  return useTasks(state => state.tasks.some(t => t.group === group && !t.failure))
}

type Options = {
  group?:string
  after?:(fileId:number)=>Promise<void>
  check?:()=>Promise<void>
  beforeRetry?:()=>Promise<void>
}

export function uploadInBackground(file:File, url:string, form:FormData, keys:string[], label:string,
  getCover?: (file:File)=>Promise<Blob|null>, options:Options = {}, savedId?:number) {
  const id = ++nextId
  const epoch = currentAuthEpoch()
  const controller = new AbortController()
  const active = () => !controller.signal.aborted && epoch===currentAuthEpoch()
  const update = (stage:Stage,failure?:string,retry?:()=>void) => {
    if (active()) useTasks.setState(({tasks})=>({tasks:tasks.map(task=>task.id===id ? {...task,stage,failure,retry} : task)}))
  }
  const stage = {label:'等待上传'}
  const name = label+' · '+file.name
  controllers.set(id,controller)
  window.addEventListener('beforeunload',guardLeave)
  useTasks.setState(({tasks})=>({tasks:[{id,name,size:file.size,stage,group:options.group},...tasks]}))
  waiting.push(async()=>{
    try {
      if (!active()) return
      if (savedId == null) {
        await options.check?.()
        if (!active()) return
        update({label:getCover?'正在生成视频封面':'正在连接服务器'})
        if (getCover && !form.has('cover')) {
          const cover = await getCover(file)
          if (!active()) return
          if (cover) form.append('cover',cover,'cover.jpg')
          update({label:'正在连接服务器'})
        }
        const result = await api.post<{id:number}>(url,form,{signal:controller.signal,timeout:3600000,
          onUploadProgress:({loaded,total,rate})=>{
            if (!controllers.has(id)) return
            if (total && loaded>=total) {
              update({label:'已传输，正在保存文件和关联信息',fraction:1})
            } else {
              update({label:'正在上传',fraction:total?loaded/total:undefined,speed:rate,
                remaining:total && rate?(total-loaded)/rate:undefined})
            }
          }})
        if (!active()) return
        if (options.after) savedId = result.id
      }
      if (options.after && savedId != null) {
        update({label:'正在登记关联信息',fraction:1})
        await options.after(savedId)
        if (!active()) return
      }
      for(const key of keys) void queryClient.invalidateQueries({queryKey:[key]})
      Toast.success(name+' 已上传')
      remove(id)
    } catch(e) {
      if (active()) {
        update({label:'上传未完成'},e instanceof Error?e.message:'请检查网络和资料列表',()=>{
          if (!active() || !useTasks.getState().tasks.some(task=>task.id===id)) return
          if (options.beforeRetry && useTasks.getState().tasks.some(t=>t.group===options.group && !t.failure)) {
            Toast.warning('请等待当前附件上传完成后重试')
            return
          }
          remove(id)
          if(options.beforeRetry) options.check = options.beforeRetry
          uploadInBackground(file,url,form,keys,label,getCover,options,savedId)
        })
        Toast.error(name+' 上传未完成，请查看上传任务')
      }
    } finally {
      controllers.delete(id)

      if (!controllers.size) window.removeEventListener('beforeunload',guardLeave)
      if (!active()) remove(id)
    }
  })
  pump()
}

function OrderProgress({ started, message }: { started: number; message: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  return <div className="crm-transfer">
    <div><strong role="status">{message}</strong><span>{Math.max(0, Math.floor((now - started) / 1000))} 秒</span></div>
    <progress aria-label="下单进度" />
    <span>可切换页面，请勿刷新或关闭浏览器</span>
  </div>
}

export function UploadDock({ openQuote }: { openQuote: (id: number) => void }) {
  const tasks = useTasks(s=>s.tasks)
  const orders = useOrderTasks(s=>s.tasks)
  const [collapsed,collapse] = useState(false)
  const inquiry = useInquiryTask(s=>s.task)
  useEffect(() => {
    if (inquiry?.state !== 'success') return
    const timer = window.setTimeout(() => {
      if (useInquiryTask.getState().task === inquiry) clearInquiryTask()
    }, 5000)
    return () => window.clearTimeout(timer)
  }, [inquiry])
  useEffect(() => { if (inquiry) collapse(false) }, [inquiry?.state, inquiry?.title])
  const failed = tasks.filter(t=>t.failure).length
  const running = Number(inquiry?.state === "running") + tasks.length - failed + orders.filter(inFlight).length
  const attention = Number(inquiry?.state === "warning") + failed + orders.filter(t=>!inFlight(t) && t.stage !== 'confirmed').length
  const title = inquiry ? (orders.length || tasks.length ? '后台任务' : '询价审批') : !orders.length ? '上传任务' : tasks.length ? '后台任务' : '聚水潭下单'
  const complete = Number(inquiry?.state === "success") + orders.filter(t=>t.stage === 'confirmed').length
  if (!inquiry && !tasks.length && !orders.length) return null
  return <aside className="crm-upload-dock" aria-label={title}>
    <button type="button" aria-expanded={!collapsed} onClick={()=>collapse(!collapsed)}>
      <strong aria-live="polite">{title}{running > 0 && ' · '+running+' 个进行中'}{attention > 0 && ' · '+attention+' 个需处理'}{complete > 0 && ' · '+complete+' 个完成'}</strong>
      <span>{collapsed?'展开':'收起'}</span>
    </button>
    {!collapsed && <section>
      {inquiry && <div className="crm-order-task">
        <div><strong title={inquiry.title}>{inquiry.title}</strong>
          {inquiry.state !== 'running' && <button type="button" onClick={clearInquiryTask}>关闭</button>}
        </div>
        {inquiry.state === 'running' ? <div className="crm-transfer">
          <div role="status">{inquiry.message}</div>
          <progress aria-label="询价提交进度" />
          <span>可继续使用其他页面，请勿刷新或关闭浏览器</span>
        </div> : <div role={inquiry.state === 'warning' ? 'alert' : 'status'}>
          {inquiry.message}
          {inquiry.resume && <button type="button" onClick={inquiry.resume}>返回修改</button>}
        </div>}
      </div>}
      {orders.map(order => <div key={'order-' + order.quoteId} className="crm-order-task">
        <div><button type="button" onClick={() => openQuote(order.quoteId)}>报价单 {order.quoteNo}</button>
          {!inFlight(order) && <button type="button" onClick={() => dismissOrder(order)}>关闭</button>}
        </div>
        {inFlight(order) ? <OrderProgress started={order.started} message={order.message} /> :
          <div role={order.stage === 'confirmed' ? 'status' : 'alert'}>
            {order.onlineNo && <div><OrderNumber id={order.onlineNo} prefix="线上订单号 " /></div>}
            {order.orderId && <strong><OrderNumber id={order.orderId} prefix="聚水潭单号 " /></strong>}
            {order.stage === 'unknown' && <strong>结果待确认，请勿重复下单</strong>}
            {order.stage === 'rejected' && <strong>请检查下单信息</strong>}
            {order.message}
            {(order.stage === 'unknown' || order.stage === 'review') &&
              <button type="button" onClick={() => startOrder(order)}>回查原单</button>}
          </div>}
      </div>)}
      {tasks.map(task=><div key={task.id}>
      <div title={task.name}>{task.name}</div>
      {task.failure ? <div role="alert">{task.failure}，请先核对资料列表，避免重复上传
        <button type="button" onClick={task.retry}>单独重试</button>
        <button type="button" onClick={()=>remove(task.id)}>关闭</button></div>
        : <UploadProgress stage={task.stage} size={task.size}/>}
    </div>)}</section>}
  </aside>
}

export function UploadProgress({stage,size}:{stage:Stage;size:number}) {
  const {fraction,speed,remaining,label} = stage
  return <div className="crm-transfer">
    <div role="status"><strong>{label}</strong>
      {fraction !== undefined && <b>{Math.floor(fraction*100)}%</b>}
    </div>
    <progress aria-label="文件传输进度" max={1} value={fraction}/>
    <div>
      <span>{fraction !== undefined && mb(fraction*size)+' / '}{mb(size)}</span>
      {speed && speed>0 ? <span>{speed>=104858 ? mb(speed) : Math.ceil(speed/1024)+' KB'}/s</span> : null}
      {remaining !== undefined && <span>预计还需 {duration(remaining)}</span>}
    </div>
  </div>
}
