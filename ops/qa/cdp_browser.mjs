import { spawn } from 'node:child_process'
import { readFileSync,existsSync,mkdtempSync,writeFileSync,mkdirSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join,resolve } from 'node:path'
export const sleep=ms=>new Promise(r=>setTimeout(r,ms))
export async function openBrowser(base,out) {
 mkdirSync(out,{recursive:true})
 const profile=mkdtempSync(resolve('ops/local-runtime/crm-inquiry-browser-'))
 const executable=process.env.CRM_SMOKE_BROWSER || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
 if(!existsSync(executable)) throw Error('Set CRM_SMOKE_BROWSER to an installed Edge/Chrome')
 const browser=spawn(executable,['--headless=new','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-extensions','--disable-gpu','--remote-debugging-port=0',`--user-data-dir=${profile}`,'about:blank'],{stdio:['ignore','ignore','pipe']})
 let stderr='';browser.stderr.on('data',c=>stderr+=c)
 for(let i=0;!existsSync(join(profile,'DevToolsActivePort'));i++){if(i>150)throw Error('Browser not ready: '+stderr);await sleep(100)}
 const port=readFileSync(join(profile,'DevToolsActivePort'),'utf8').split('\n')[0]
 const target=await(await fetch(`http://127.0.0.1:${port}/json/new?about:blank`,{method:'PUT'})).json()
 const socket=new WebSocket(target.webSocketDebuggerUrl)
 await new Promise((r,j)=>{socket.onopen=r;socket.onerror=j})
 let seq=0;const pending=new Map(),errors=[]
 socket.onmessage=e=>{const d=JSON.parse(e.data);if(d.id){const p=pending.get(d.id);if(p){clearTimeout(p.timer);pending.delete(d.id);d.error?p.reject(Error(JSON.stringify(d.error))):p.resolve(d.result)}}
  if(d.method==='Runtime.exceptionThrown')errors.push(d.params.exceptionDetails.exception?.description||d.params.exceptionDetails.text)
 }
 const send=(method,params={})=>new Promise((resolve,reject)=>{const id=++seq;const timer=setTimeout(()=>{pending.delete(id);reject(Error('CDP timeout '+method))},15000);pending.set(id,{resolve,reject,timer});socket.send(JSON.stringify({id,method,params}))})
 const evaluate=async expression=>{const r=await send('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description||r.exceptionDetails.text);return r.result.value}
 const wait=async expression=>{for(let i=0;i<100;i++){if(await evaluate(`Boolean(document.body&&(${expression}))`))return;await sleep(100)}throw Error('Wait failed: '+expression+'\n'+await evaluate('document.body?.innerText.slice(-4000)'))}
 const elementClick=async expression=>{
  await evaluate(`(()=>{const e=${expression};if(!e)throw Error('Control not found');e.scrollIntoView({block:'center'})})()`)
  await sleep(60)
  const r=await evaluate(`(()=>{const r=(${expression}).getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
  await send('Input.dispatchMouseEvent',{type:'mouseMoved',...r})
  await send('Input.dispatchMouseEvent',{type:'mousePressed',button:'left',clickCount:1,...r})
  await send('Input.dispatchMouseEvent',{type:'mouseReleased',button:'left',clickCount:1,...r})
  await sleep(60)
 }
 const click=async(text,root='document')=>elementClick(`[...(${root}).querySelectorAll('button,[role="option"],[role="menuitem"],.semi-select-option')].find(e=>e.getBoundingClientRect().width&&e.textContent.trim()===${JSON.stringify(text)})`)
 const fill=async (selector,value)=>evaluate(`(()=>{const e=document.querySelector(${JSON.stringify(selector)});if(!e)throw Error('No input '+${JSON.stringify(selector)});e.focus();Object.getOwnPropertyDescriptor(e.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype,'value').set.call(e,${JSON.stringify(value)});e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}))})();new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`)
 const screenshot=async name=>{const r=await send('Page.captureScreenshot',{format:'png',captureBeyondViewport:false});writeFileSync(join(out,name+'.png'),Buffer.from(r.data,'base64'))}
 await send('Page.enable');await send('Runtime.enable');await send('Emulation.setDeviceMetricsOverride',{width:1440,height:1000,deviceScaleFactor:1,mobile:false})
 const user=(await(await fetch(base+'/api/v1/auth/me')).json()).data
 const auth=JSON.stringify({state:{token:'isolated-local-only',user},version:0})
 await send('Page.addScriptToEvaluateOnNewDocument',{source:`localStorage.setItem('crm-auth',${JSON.stringify(auth)})`})
 await send('Page.addScriptToEvaluateOnNewDocument',{source:`window.__qaToasts=[];new MutationObserver(()=>{for(const e of document.querySelectorAll('.semi-toast-innerWrapper')){const t=e.textContent.trim();if(t&&window.__qaToasts.at(-1)!==t)window.__qaToasts.push(t)}}).observe(document,{childList:true,subtree:true,characterData:true})`})
 const navigate=async path=>{await send('Page.navigate',{url:base+path});await wait('document.querySelector(".page-container")')}
 return {send,evaluate,wait,click,elementClick,fill,screenshot,navigate,errors,close:async()=>{socket.close();browser.kill()},out}
}
