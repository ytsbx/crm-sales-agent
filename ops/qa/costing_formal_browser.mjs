// Build first: cd frontend && VITE_COSTING_ENABLED=true npm run build -- --outDir /tmp/crm-cost-formal-dist
import {openBrowser,sleep} from './cdp_browser.mjs'
import {spawn} from 'node:child_process'
import {resolve} from 'node:path'
import {existsSync} from 'node:fs'
const base='http://127.0.0.1:15276'
const DIST_DIR=process.env.DIST_DIR||'/tmp/crm-cost-formal-dist'
if(!existsSync(DIST_DIR+'/index.html'))throw Error('Build costing preview first')
const proc=spawn(resolve('backend/.venv/bin/python'),[resolve('ops/qa/costing_server.py')],{cwd:process.env.CHECK_COSTING_MODEL==='1'?resolve('backend'):process.cwd(),env:{...process.env,FORMAL_UI:'1',DIST_DIR,TRIAL_PORT:'15276'},stdio:'inherit'})
let b
try{
 for(let i=0;i<60;i++){
  await sleep(100)
  if(proc.exitCode!==null)throw Error('Isolated server failed')
  if(await fetch(base+'/api/v1/auth/me').catch(()=>null))break
 }
 b=await openBrowser(base,'/tmp/crm-cost-formal')
 const visible=t=>b.wait('document.body.innerText.includes('+JSON.stringify(t)+')')
 async function enter(origin,path){
   await b.navigate(origin)
   const a=`document.querySelector('a[href="${path}"]')`
   await b.wait(a)
   await b.elementClick(a)
   await b.wait("document.querySelector('.cost-row')")
 }
 async function fill(){
   await b.fill('.cost-grid label input:not([placeholder])','59')
   await b.fill('fieldset .cost-grid input:not([type=number])','热合')
   for(const [n,value] of [[2,'M01'],[3,'夹网布'],[4,'米'],[5,'2'],[7,'10'],[8,'供应商报价']]){
     await b.fill('.cost-row label:nth-child('+n+') input',value)
   }
   await visible('¥20.0000')
 }
 async function confirm(){
   await b.click('确认核价')
   await b.wait("document.querySelector('.semi-modal-footer .semi-button-primary')")
   await b.elementClick("document.querySelector('.semi-modal-footer .semi-button-primary')")
   await visible('已确认')
 }
 await enter('/quotes/1','/costing/quote/1/1')
 await fill()
 await visible('¥2000.00')
 await b.click('保存草稿')
 await visible('草稿已保存')
 await visible('AI 分析差异')
 await b.fill('.cost-row label:nth-child(5) input','2.2')
 await visible('¥2200.00')
 await b.click('保存草稿')
 await visible('草稿已保存')
 await visible('与第 1 次保存的核价比较')
 await b.screenshot('quote')
 await confirm()
 await visible('与第 1 次保存的核价比较')
 if(process.env.CHECK_COSTING_MODEL==='1'){
   await b.click('AI 分析差异')
   await visible('预估核价重点核对项')
   await b.screenshot('comparison')
 }
 await b.click('查看用量参考')
 await visible('待确认明细 #2')
 await enter('/samples/1','/costing/quote/1/1')
 await visible('已确认')
 await enter('/samples/2','/costing/sample/2/2')
 await fill()
 if(await b.evaluate("document.body.innerText.includes('预计整批成本')"))throw Error('Unexpected batch')
 await b.fill('input[placeholder="选填"]','100')
 await visible('¥2000.00')
 await b.fill('input[placeholder="选填"]','')
 await b.wait("!document.body.innerText.includes('预计整批成本') && document.body.innerText.includes('¥20.0000')")
 await confirm()
 await b.fill('input[placeholder="选填"]','10')
 await visible('¥200.00')
 await b.screenshot('sample')
 await b.send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true})
 await sleep(650)
 await b.wait('document.documentElement.scrollWidth<=390')
 await b.screenshot('mobile')
 if(b.errors.length)throw Error(b.errors.join('\n'))
 console.log('PASS formal costing')
}finally{await b?.close();proc.kill()}
