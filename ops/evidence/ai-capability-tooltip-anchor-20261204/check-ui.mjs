import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFileSync, existsSync, mkdtempSync, mkdirSync, writeFileSync } from 'node:fs'
import { resolve, join, extname } from 'node:path'
import { tmpdir } from 'node:os'
import { spawn } from 'node:child_process'

const root=resolve(process.argv[2]),out=resolve(process.argv[3])
const catalog=JSON.parse(readFileSync(resolve(process.argv[4]),'utf8'))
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
 for(const role of ['admin','customer']){
  await send('Emulation.setDeviceMetricsOverride',{width:1366,height:900,deviceScaleFactor:1,mobile:false})
  await send('Page.navigate',{url:origin+'/agent'+(role==='customer'?'?scope=customer':'')})
  await wait(()=>evaluate(`document.body.innerText.includes('AI 能帮你做什么')`))
  await evaluate(`[...document.querySelectorAll('button')].find(x=>x.innerText.includes('AI 能帮你做什么')).click()`)
  await wait(()=>evaluate(`document.body.innerText.includes('客户与跟进')`))
  await new Promise(r=>setTimeout(r,450))
  const state=await evaluate(`(()=>{const dialog=document.querySelector('[role=dialog]')||document.querySelector('.semi-modal');return {text:dialog?.innerText,groups:[...dialog.querySelectorAll('.agent-capability-group h3')].map(s=>s.innerText),riskTags:[...dialog.querySelectorAll('[data-risk]')].map(t=>t.dataset.risk),tools:[...dialog.querySelectorAll('[data-tool]')].map(t=>t.dataset.tool),cards:[...dialog.querySelectorAll('.agent-capability-group')].map(t=>t.getBoundingClientRect().toJSON()),rect:dialog.getBoundingClientRect().toJSON()}})()`)
  assert.ok(!state.text.includes('29 项能力'))
  assert.equal(state.groups.filter(g=>g==='客户与跟进').length,1)
  assert.deepEqual(state.tools.slice().sort(),catalog[role].map(x=>x.name).sort())
  if(role==='admin'){
   assert.equal(state.cards.length,6)

  }
  if(role==='admin'){assert.ok(state.groups.includes('回款与评价'));assert.equal(state.riskTags.length,catalog.admin.length)}
  else assert.deepEqual(state.groups,['客户与跟进'])
  writeFileSync(join(out,role+'.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
  if(role==='admin')writeFileSync(join(out,'dialog.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png',clip:{x:state.rect.x,y:state.rect.y,width:state.rect.width,height:state.rect.height,scale:1}})).data,'base64'))
  writeFileSync(join(out,role+'.json'),JSON.stringify(state,null,2))
  if(role==='admin'){
   assert.ok(await evaluate(`document.body.innerText.includes('需确认并审批')`))
   assert.ok(await evaluate(`!document.querySelector('.agent-capability-nav')`))
   assert.ok(await evaluate(`getComputedStyle(document.querySelector('.agent-capability-group')).borderLeftWidth==='0px'`))
   const target=catalog.admin.find(x=>x.name==='search_customers')
   const point=await evaluate(`(()=>{const e=document.querySelector('[data-tool="search_customers"]'),r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,title:e.querySelector('[title]')?.getAttribute('title')}})()`)
   assert.ok(!point.title,'not native title')
   await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:point.x,y:point.y})
   await wait(()=>evaluate(`document.querySelector('.agent-capability-tooltip')?.innerText===${JSON.stringify('按名称查找客户，或查看自己负责的客户名单与数量。仅展示你有权查看的客户。')}`))
   writeFileSync(join(out,'tooltip.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
   const popup=await evaluate(`(()=>{const e=document.querySelector('.agent-capability-tooltip'),r=e.getBoundingClientRect();return {width:r.width,left:r.left,right:r.right}})()`)
   assert.ok(popup.width<=360&&popup.left>=0&&popup.right<=1366)
   await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:10,y:10})
   await wait(()=>evaluate(`!document.querySelector('.agent-capability-tooltip')`))
   const quotePoint=await evaluate(`(()=>{const e=document.querySelector('[data-tool="create_quote_draft"]');e.scrollIntoView({block:'center'});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
   await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:quotePoint.x,y:quotePoint.y})
   await wait(()=>evaluate(`document.querySelector('.agent-capability-tooltip')?.innerText.includes('从指定商机准备报价草稿')`))
   const copy=await evaluate(`document.querySelector('.agent-capability-tooltip').innerText`)
   assert.ok(!/[A-Za-z_]|数据库|字段|口径/.test(copy))
   writeFileSync(join(out,'quote-tooltip.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
   const checkAnchor=async(name)=>{
    await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:10,y:10})
    await wait(()=>evaluate(`!document.querySelector('.agent-capability-tooltip')`))
    const point=await evaluate(`(()=>{const e=document.querySelector('[data-tool="${name}"]');e.scrollIntoView({block:'center'});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
    await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:point.x,y:point.y})
    await wait(()=>evaluate(`!!document.querySelector('.agent-capability-tooltip')`))
    const geometry=await evaluate(`(()=>{const e=document.querySelector('[data-tool="${name}"]'),r=e.getBoundingClientRect(),label=e.querySelector('.agent-capability-operation-name').getBoundingClientRect(),arrow=document.querySelector('.agent-capability-tooltip svg'),a=arrow?.getBoundingClientRect();return {trigger:r.toJSON(),label:label.toJSON(),arrow:a?.toJSON(),html:document.querySelector('.agent-capability-tooltip').outerHTML}})()`)
    assert.ok(geometry.trigger.width<220,'触发区域不得填满网格')
    assert.ok(geometry.arrow,'tooltip arrow present')
    assert.ok(Math.abs((geometry.arrow.x+geometry.arrow.width/2)-(geometry.trigger.x+geometry.trigger.width/2))<4,'箭头对准触发项中心')
    if(name==='list_opportunities')assert.ok(Math.abs(geometry.trigger.width-geometry.label.width)<2,'短标签提示仅跟随文字宽度')
    writeFileSync(join(out,name+'-anchor.json'),JSON.stringify(geometry,null,2))
    writeFileSync(join(out,name+'-anchor.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
   }
   await checkAnchor('list_opportunities')
   await checkAnchor('create_quote_draft')


   await send('Input.dispatchMouseEvent',{type:'mouseMoved',x:10,y:10})
   await wait(()=>evaluate(`!document.querySelector('.agent-capability-tooltip')`))

   await send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true})
   const bounds=await evaluate(`(()=>{const e=document.querySelector('[role=dialog]')||document.querySelector('.semi-modal');const list=e.querySelector('.agent-capability-directory');return {width:e.getBoundingClientRect().width,screen:innerWidth,overflow:list.scrollWidth>list.clientWidth,columns:getComputedStyle(list.querySelector('section')).gridTemplateColumns.split(' ').length}})()`)
   writeFileSync(join(out,'mobile.json'),JSON.stringify(bounds))
   writeFileSync(join(out,'mobile.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
   assert.ok(bounds.width<=bounds.screen,JSON.stringify(bounds));assert.equal(bounds.overflow,false);assert.equal(bounds.columns,1)
  }
 }
 assert.deepEqual(errors,[])
 writeFileSync(join(out,'browser-result.json'),JSON.stringify({passed:true,mocked_api:true,production_accessed:false,requests,errors},null,2))
 console.log('PASS: 隔离Chrome真实渲染管理员/客户权限分组、风险标签、窄屏及无运行异常')
}finally{socket?.close();chrome.kill('SIGTERM');server.close()}
