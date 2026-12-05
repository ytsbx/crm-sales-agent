import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { readFileSync, existsSync, mkdtempSync, mkdirSync, writeFileSync } from 'node:fs'
import { resolve, join, extname } from 'node:path'
import { tmpdir } from 'node:os'
import { spawn } from 'node:child_process'

const root=resolve(process.argv[2]),out=resolve(process.argv[3])
const submissions=[];const template=JSON.parse(readFileSync(resolve(process.argv[4]),'utf8'))
const requests=[],errors=[]
const server=createServer(async(req,res)=>{
 const path=new URL(req.url,'http://localhost').pathname
 if(path.startsWith('/api/')){
  requests.push(path)
  if(path.includes('/satisfaction/public/')){
   if(req.method==='POST'){let body='';for await (const part of req)body+=part;submissions.push(JSON.parse(body))}
   res.setHeader('Content-Type','application/json');res.end(JSON.stringify({code:0,data:req.method==='POST'?{}:template}));return
  }
  const data=[]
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
 mkdirSync(out,{recursive:true})


 await send('Page.navigate',{url:origin+'/customer-survey/local-only'})
 await wait(()=>evaluate(`document.querySelectorAll('input[type=radio]').length===60`))
 for(const [name,width,height] of [['desktop',1366,1000],['mobile-small',320,740],['mobile',390,844],['mobile-large',430,932]]){
  await send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:name!=='desktop'})
  await new Promise(r=>setTimeout(r,180))
  assert.ok(await evaluate(`document.documentElement.scrollWidth<=innerWidth`),'不应横向溢出')
  const layout=await evaluate(`(()=>{const q=document.querySelector('.satisfaction-question'),first=q.querySelector('input');return {options:q.querySelectorAll('input').length,required:first.required,companyRequired:document.querySelector('input[placeholder="请填写公司全称或您的称呼"]').required,text:document.body.innerText}})()`)
  assert.equal(layout.options,5);assert.equal(layout.required,false);assert.equal(layout.companyRequired,false)
  assert.ok(await evaluate(`Array.from(document.querySelectorAll('.satisfaction-options label')).every(x=>!/[0-9]/.test(x.innerText))`),'评分仅显示文字')
  const targets=await evaluate(`Array.from(document.querySelectorAll('.satisfaction-options label')).map(x=>({height:x.getBoundingClientRect().height,fits:x.scrollWidth<=x.clientWidth}))`)
  assert.ok(targets.every(x=>x.height>=44&&x.fits),'选项点击区域至少44px且不溢出')
  if(name!=='desktop'){
   const sheet=await evaluate(`(()=>{const e=document.querySelector('.satisfaction-sheet'),r=e.getBoundingClientRect(),s=getComputedStyle(e);return {left:r.left,right:r.right,width:innerWidth,radius:s.borderRadius,shadow:s.boxShadow}})()`)
   assert.ok(Math.abs(sheet.left)<1&&Math.abs(sheet.right-sheet.width)<1,'手机白底页面铺满宽度')
   assert.equal(sheet.radius,'0px');assert.equal(sheet.shadow,'none')
   const fields=await evaluate(`Array.from(document.querySelectorAll('.satisfaction-customer-fields label')).map(x=>{const label=x.querySelector('span').getBoundingClientRect(),input=x.querySelector('input'),rect=input.getBoundingClientRect();return {sameRow:label.right<=rect.left&&label.top<rect.bottom&&label.bottom>rect.top,inputSize:parseFloat(getComputedStyle(input).fontSize),height:rect.height}})`)
   assert.equal(fields.length,4);assert.ok(fields.every(x=>x.sameRow&&x.inputSize>=16&&x.height>=44),'手机四项各一行，名称在左，输入框在右')
  }
  writeFileSync(join(out,name+'.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
  writeFileSync(join(out,name+'.json'),JSON.stringify(layout,null,2))
  const point=await evaluate(`(()=>{const e=document.querySelector('input[name="score-0"][value="3"]');e.scrollIntoView({block:'center'});const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
  await send('Input.dispatchMouseEvent',{type:'mousePressed',x:point.x,y:point.y,button:'left',clickCount:1})
  await send('Input.dispatchMouseEvent',{type:'mouseReleased',x:point.x,y:point.y,button:'left',clickCount:1})
  await wait(()=>evaluate(`document.querySelector('input[name="score-0"]:checked')?.value==='3'`))
  const selection=await evaluate(`(()=>{const selected=getComputedStyle(document.querySelector('input[name="score-0"]:checked+span')),plain=getComputedStyle(document.querySelector('input[name="score-0"][value="5"]+span'));return {color:selected.color,background:selected.backgroundColor,unselected:plain.backgroundColor}})()`)
  const luminance=(color)=>{const rgb=color.match(/[0-9.]+/g).slice(0,3).map(Number).map(x=>x/255).map(x=>x<=.04045?x/12.92:((x+.055)/1.055)**2.4);return rgb[0]*.2126+rgb[1]*.7152+rgb[2]*.0722}
  const a=luminance(selection.color),b=luminance(selection.background)
  assert.ok((Math.max(a,b)+.05)/(Math.min(a,b)+.05)>=4.5,'选中文字和底色对比度至少4.5')
  assert.notEqual(selection.background,selection.unselected)
  writeFileSync(join(out,name+'-selected.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
  writeFileSync(join(out,name+'-selection.json'),JSON.stringify(selection,null,2))
  await send('Page.navigate',{url:origin+'/customer-survey/reset-'+name})
  await wait(()=>evaluate(`document.querySelectorAll('input[type=radio]').length===60`))

 }
 assert.ok(await evaluate(`!['选填','评价日期','对接业务员'].some(x=>document.body.innerText.includes(x))`))
 assert.equal(await evaluate(`document.querySelectorAll('.satisfaction-customer-fields input').length`),4)
 assert.equal(await evaluate(`document.querySelectorAll('input[type=radio]:checked').length`),0)
 assert.ok(await evaluate(`document.body.innerText.includes('0 / 12 项')`))
 await evaluate(`document.querySelector('button[type=submit]').click()`)
 await wait(()=>evaluate(`document.body.innerText.includes('评价已提交')`))
 assert.equal(submissions.length,1);assert.deepEqual(submissions[0].scores,Array(12).fill(5));assert.ok(!submissions[0].customer_name);assert.ok(!('evaluation_date' in submissions[0]));assert.ok(!('contacted_salesperson' in submissions[0]))
 await send('Page.navigate',{url:origin+'/customer-survey/local-edited'})
 await wait(()=>evaluate(`document.querySelectorAll('input[type=radio]').length===60`))
 await evaluate(`document.querySelector('input[name="score-0"][value="3"]').click()`)
 await wait(()=>evaluate(`document.querySelector('input[name="score-0"]:checked').value==='3'`))
 await evaluate(`document.querySelector('input[name="score-1"][value="1"]').click()`)
 await wait(()=>evaluate(`document.body.innerText.includes('2 / 12 项')`))
 assert.equal(await evaluate(`document.querySelectorAll('input[type=radio]:checked').length`),2)
 writeFileSync(join(out,'selected.png'),Buffer.from((await send('Page.captureScreenshot',{format:'png'})).data,'base64'))
 await evaluate(`document.querySelector('button[type=submit]').click()`)
 await wait(()=>evaluate(`document.body.innerText.includes('评价已提交')`))
 assert.equal(submissions.length,2);assert.deepEqual(submissions[1].scores,[3,1,...Array(10).fill(5)])
 assert.deepEqual(errors,[])
 writeFileSync(join(out,'browser-result.json'),JSON.stringify({passed:true,mocked_api:true,production_accessed:false,requests,errors},null,2))
 console.log('PASS: 桌面/手机无溢出、无选填文案、初始不预选、未选题提交补满分、已选3分/1分保留')
}finally{socket?.close();chrome.kill('SIGTERM');server.close()}
