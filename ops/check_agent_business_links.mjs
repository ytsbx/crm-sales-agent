import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFileSync, existsSync, mkdtempSync, mkdirSync, writeFileSync } from 'node:fs'
import { resolve, join, extname } from 'node:path'
import { tmpdir } from 'node:os'
import { spawn } from 'node:child_process'

const root=resolve(process.argv[2]),out=resolve(process.argv[3])
const catalog={admin:[],customer:[]};const downloads=[]
const user=(customer)=>({id:101,name:'本地界面测试',username:'ui-test',roles:customer?['salesperson']:['admin'],data_scope:customer?'self':'all',permissions:['agent:use','customer:view']})
const requests=[],errors=[]
const server=createServer((req,res)=>{
 const path=new URL(req.url,'http://localhost').pathname
 if(path.startsWith('/api/')){
  requests.push(path)
  const customer=req.headers.authorization?.includes('customer')
  let data=[]
  if(path.endsWith('/auth/me'))data=user(customer)
  else if(path.endsWith('/agent/tools'))data=catalog[customer?'customer':'admin']
  else if(path.endsWith('/library/materials'))data=[{id:41,title:'指定培训资料',version:1,uploaded_by:101,uploader_name:'测试人员',file:{file_id:91,file_name:'培训.pdf',size:4}}]
  else if(path.endsWith('/files/91/download')){downloads.push(req.headers.authorization);res.setHeader('Content-Type','application/pdf');res.end('test');return}
  else if(/\/cases\/51$/.test(path))data={id:51,title:'指定脱敏案例',author_id:102,author_name:'测试作者',status:'published',status_label:'已发布',background:'仅返回授权可见内容',evidences:[],review_history:[],problem_tags:[],created_at:'2026-12-04T00:00:00Z',share_view:true,redaction_summary:['金额'],hidden_evidence:[]}
  else if(/\/cases\/999$/.test(path)){res.statusCode=403;res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:403,message:'无权查看',data:null}));return}
  else if(path.endsWith('/cases'))data={items:[],total:0,page:1,page_size:20}
  else if(path.includes('unread'))data={count:0,unread_count:0}
  else if(path.includes('notification'))data={items:[],total:0,page:1,page_size:20}
  res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:0,message:'ok',data}));return
 }
 const file=join(root,path==='/'?'index.html':path)
 const target=existsSync(file)&&extname(file)?file:join(root,'index.html')
 res.setHeader('Content-Type',({'.js':'text/javascript','.css':'text/css','.svg':'image/svg+xml','.png':'image/png'})[extname(target)]??'text/html')
 res.end(readFileSync(target))
})
await new Promise(r=>server.listen(0,'127.0.0.1',r))
const origin=`http://127.0.0.1:${server.address().port}`
const profile=mkdtempSync(join(tmpdir(),'crm-capability-ui-'))
const chrome=spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',[
 '--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking',
 '--disable-sync',`--user-data-dir=${profile}`,'--remote-debugging-port=0','about:blank',
],{stdio:'ignore'})
let socket
try{
 const wait=async(fn)=>{for(let i=0;i<200;i++){const v=await fn();if(v)return v;await new Promise(r=>setTimeout(r,100))}throw Error('local UI wait timed out')}
 await wait(()=>existsSync(join(profile,'DevToolsActivePort')))
 const port=readFileSync(join(profile,'DevToolsActivePort'),'utf8').split('\n')[0]
 const targets=await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
 socket=new WebSocket(targets.find(t=>t.type==='page').webSocketDebuggerUrl)
 await new Promise((ok,no)=>{socket.addEventListener('open',ok);socket.addEventListener('error',no)})
 let id=0;const pending=new Map()
 socket.addEventListener('message',(e)=>{const m=JSON.parse(e.data);if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails.text);if(!m.id)return;const p=pending.get(m.id);pending.delete(m.id);m.error?p.reject(Error(m.error.message)):p.resolve(m.result)})
 const send=(method,params={})=>new Promise((resolve,reject)=>{const key=++id;pending.set(key,{resolve,reject});socket.send(JSON.stringify({id:key,method,params}))})
 const evaluate=async(expression)=>(await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true})).result?.value
 await send('Page.enable');await send('Runtime.enable')
 await send('Page.addScriptToEvaluateOnNewDocument',{source:`const customer=location.search.includes('scope=customer');localStorage.setItem('crm-auth',JSON.stringify({state:{token:customer?'ui-customer-token':'ui-admin-token',user:customer?${JSON.stringify(user(true))}:${JSON.stringify(user(false))}},version:0}));`})
 mkdirSync(out,{recursive:true})

 await send('Emulation.setDeviceMetricsOverride',{width:1366,height:900,deviceScaleFactor:1,mobile:false})
 const open=async(path,text)=>{await send('Page.navigate',{url:origin+path});await wait(()=>evaluate(`document.body.innerText.includes(${JSON.stringify(text)})`))}
 await open('/library?material=41','下载文件')
 assert.equal(downloads.length,0,'打开资料不得自动下载')
 await evaluate(`[...document.querySelectorAll('button')].find(x=>x.innerText==='下载文件').click()`)
 await wait(()=>downloads.length===1);assert.ok(downloads[0]?.startsWith('Bearer '))
 writeFileSync(join(out,'material.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
 await open('/library?material=999','资料已删除或当前账号无权查看')
 await open('/library?material=abc','资料链接无效')
 await open('/cases?case=51','仅返回授权可见内容')
 assert.ok(await evaluate(`document.body.innerText.includes('分享版已脱敏')`))
 writeFileSync(join(out,'case.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
 await open('/cases?case=999','案例已删除、无权查看或读取失败')
 await open('/cases?case=abc','案例链接无效')
 assert.ok(!requests.some(x=>x.endsWith('/cases/abc')||x.endsWith('/cases/NaN')))
 assert.ok(requests.includes('/api/v1/cases/51'))
 assert.deepEqual(errors,[])
 writeFileSync(join(out,'browser-result.json'),JSON.stringify({passed:true,mocked_api:true,production_accessed:false,requests,errors},null,2))
 console.log('PASS: 资料/案例直达、脱敏、失效链接、手动鉴权下载，无页面运行异常')
}finally{socket?.close();chrome.kill('SIGTERM');server.close()}
