import assert from 'node:assert/strict'
import {openBrowser,sleep} from './cdp_browser.mjs'
import {writeFileSync,openSync,closeSync} from 'node:fs'
import {spawn} from 'node:child_process'
import {resolve} from 'node:path'
const base='http://127.0.0.1:8018'
const out='ops/local-runtime/inquiry-acceptance'
const log=openSync('ops/local-runtime/inquiry-qa-run.log','w')
const server=spawn(resolve('backend/.venv/Scripts/python.exe'),['ops/qa/inquiry_acceptance_server.py','--dist',resolve(process.argv[2]||'ops/local-runtime/frontend-created-check/dist-customer-mainline-release'),'--port','8018'],{windowsHide:true,stdio:['ignore',log,log]})
console.log('QA server PID '+server.pid)
let b
const results=[]
const state=async()=>await(await fetch(base+'/__test__/state')).json()
const control=async data=>(await fetch(base+'/__test__/control',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})).json()
const api=async(path,body,method='POST')=>{const r=await fetch(base+'/api/v1'+path,{method,headers:{'Content-Type':'application/json'},...(body===undefined?{}:{body:JSON.stringify(body)})});return {status:r.status,...await r.json()}}
const passed=name=>{results.push(name);console.log('PASS '+name)}
try {
 for(let i=0;i<100;i++){try{await state();break}catch{}await sleep(100);if(i===99)throw Error('QA API did not start')}
 console.log('QA API ready')
 b=await openBrowser(base,out)
 await b.navigate('/inquiries?new=1');await b.wait(`document.querySelector('[aria-label="产品名称"]')`)
 const modal=`[...document.querySelectorAll('.semi-modal')].find(e=>e.getBoundingClientRect().width)`
 const text=()=>b.evaluate(`(${modal})?.innerText`)
 const field=async(label,type='input,textarea')=>b.evaluate(`(()=>{const m=${modal};const label=[...m.querySelectorAll('div,label')].filter(e=>e.textContent.replaceAll('*','').replaceAll('?','').trim()===${JSON.stringify(label)}&&!e.querySelector('input,textarea,[role="combobox"]')).at(-1);if(!label)throw Error('No field label '+${JSON.stringify(label)});let p=label.parentElement;for(let i=0;i<4;i++,p=p.parentElement){const e=p.querySelector(${JSON.stringify(type)});if(e){e.dataset.qaField=${JSON.stringify(label)};return '[data-qa-field="'+${JSON.stringify(label)}+'"]'}}throw Error('No field control')})()`)
 const fillLabel=async(label,value)=>b.fill(await field(label),value)
 const select=async(label,option)=>{
  const selector=await field(label,'[role="combobox"]')
  await b.elementClick(`document.querySelector(${JSON.stringify(selector)})`)
  const pick=`[...document.querySelectorAll('.semi-select-option,[role="option"]')].find(e=>e.getBoundingClientRect().width&&e.textContent.includes(${JSON.stringify(option)}))`
  await b.wait(pick)
  await b.elementClick(pick)
  await sleep(100)
 }
 const click=(name)=>b.click(name,`(${modal})`)
 await b.screenshot('01-create-form')
 assert.doesNotMatch(await text(),/商机|归属部门/)
 await click('保存草稿');await b.wait(`document.body.innerText.includes('产品名称必填')`)
 assert.equal((await state()).inquiries.length,0);passed('空表校验及无商机关联')
 await b.fill('[aria-label="产品名称"]','隔离UI定制产品')
 await b.fill('[aria-label="预估订购数量"]','123.125')
 await b.fill('[aria-label="材质及工艺要求"]','PVC 厚度0.5mm；箱规20×30×40cm')
 await select('CRM 关联客户','隔离验收客户')

 await fillLabel('客户目标价（元/件）','10.50')
 await b.fill('#inquiry-delivery-date','2026-12-31')
 await click('保存草稿')
 await b.wait(`!document.querySelector('.semi-modal')||![...document.querySelectorAll('.semi-modal')].some(e=>e.getBoundingClientRect().width)`)
 let s=await state();assert.equal(s.inquiries.length,1);assert.equal(s.inquiries[0].customer_id,1);assert.equal(s.inquiries[0].opportunity_id,null);assert.equal(s.inquiries[0].quantity,'123.125')
 const id=s.inquiries[0].id
 passed('真实接口保存草稿、客户绑定、三位小数数量')
 await b.wait(`document.body.innerText.includes('隔离UI定制产品')`)
 await b.click('编辑')
 await b.wait(`document.querySelector('[aria-label="产品名称"]')`)
 await select('对接报价员','隔离报价员')
 await fillLabel('报价员负责范围','全部规格')
 await b.fill('input[placeholder="请选择期望回复时间"]','2026-12-30')
 await b.send('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});await b.send('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13})
 await select('是否提供样品','否')
 await fillLabel('产品型号及规格','QA-200')
 await click('提交到天初 OA');await sleep(250)

 await b.screenshot('02-submit-validation')
 assert.equal((await state()).create_calls,0)
 await b.wait(`window.__qaToasts.some(t=>t.includes('提交前请选择产品参考照片'))`)
 passed('提交必填与参考图片校验')

 const until=async fn=>{for(let i=0;i<150;i++){const v=await fn();if(v)return v;await sleep(100)}throw Error('API state did not settle')}
 // Real file selection and upload endpoint, with one controlled failed upload.
 const png=resolve(out+'/qa-product.png')
 writeFileSync(png,Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl6VLsAAAAASUVORK5CYII=','base64'))

 const choosePhoto=async()=>{
  const doc=await b.send('DOM.getDocument')
  const file=await b.send('DOM.querySelector',{nodeId:doc.root.nodeId,selector:'.semi-modal input[type="file"][accept="image/jpeg,image/png"]:not(.semi-upload-hidden-input-replace)'})
  await b.send('DOM.setFileInputFiles',{nodeId:file.nodeId,files:[]})
  await b.send('DOM.setFileInputFiles',{nodeId:file.nodeId,files:[png]})
 }
 await control({fail_upload_once:true})
 await choosePhoto()
 await b.wait(`window.__qaToasts.some(t=>t.includes('服务暂时不可用')||t.includes('上传失败'))`)
 assert.equal((await state()).inquiries.length,1);assert.equal((await state()).files,0);assert.equal((await state()).create_calls,0)
 await b.screenshot('03-upload-failed-retryable')
 await choosePhoto()
 await until(async()=>(await state()).files===1)
 await click('提交到天初 OA')
 await until(async()=>Object.keys((await state()).approvals).length===1)
 await b.wait(`document.body.innerText.includes('已创建审批')`)
 s=await state();assert.equal(s.inquiries.length,1);assert.equal(s.files,1);assert.equal(s.create_calls,1)
 passed('编辑草稿照片上传失败可恢复，不重复建需求、不提前发审批')
 const approvals=(await api(`/inquiries/${id}/oa-approvals`,undefined,'GET')).data
 assert.equal(approvals.length,1);assert.equal(approvals[0].status,'pending')
 const oaId=approvals[0].id
 const duplicate=await api(`/inquiries/${id}/oa-approval`,{})
 assert.equal(duplicate.status,200);assert.equal(duplicate.data.id,oaId);assert.equal((await state()).create_calls,1)
 passed('OA 在办重复提交幂等')
 await b.screenshot('04-approval-pending')
 const blocked=await api(`/custom-inquiries/${id}`,{factory_price:'5.25'},'PATCH')
 assert.equal(blocked.status,422,JSON.stringify(blocked))
 await control({oa_status:'approved',quotation_status:'approved'})
 const sync=await api(`/oa-instances/${oaId}/sync`,{})
 assert.equal(sync.status,200,JSON.stringify(sync))
 passed('OA 审批中禁止登记出厂价，整单通过后同步')
 await b.navigate('/inquiries');await b.wait(`document.body.innerText.includes('隔离UI定制产品')`)
 await b.click('登记出厂价');await b.wait(`(${modal})?.innerText.includes('出厂单价')`)
 await fillLabel('出厂单价（元/件，不含税运）','5.25')
 await b.click('保存','document.querySelector(".semi-modal")')
 await b.wait("document.body.innerText.includes('去报价')")
 await b.click('去报价')
 await b.wait("location.pathname==='/quotes' && document.querySelector('#custom-price')")
 await fillLabel('对客单价（元/件）','10.50')
 await b.screenshot('05-custom-quote-draft')
 const quoteConfirm=await b.evaluate(`[...(${modal}).querySelectorAll('button')].map(e=>e.textContent.trim())`)
 await click(quoteConfirm.at(-1))
 await until(async()=>(await state()).quotes.length===2)
 const details=(await api('/custom-inquiries',undefined,'GET')).data.items
 const inquiry=details.find(row=>row.id===id)
 const quoteId=inquiry.linked_quotes[0].id
 const header=(await api(`/quotes/${quoteId}`,undefined,'GET')).data
 const versionId=header.current_version_id
 const q=(await api(`/quote-versions/${versionId}`,undefined,'GET')).data
 assert.equal(q.quote.opportunity_id,null);assert.equal(q.items[0].inquiry_id,id)
 assert.equal(q.items[0].quantity_exact,'123.125');assert.equal(Number(q.items[0].quoted_price_exact),10.5)
 let freight=await api(`/quote-versions/${versionId}/charges`,{charge_type:'logistics',amount:'0',freight_payer:'company',description:'隔离验收明确零运费'})
 assert.equal(freight.status,200,JSON.stringify(freight))
 const submitted=await api(`/quote-versions/${versionId}/submit-approval`,{})
 assert.equal(submitted.status,200,JSON.stringify(submitted))
 passed('OA 审批通过后允许报价')

 assert.equal(submitted.data.version.approval_status,'approved')
 const sent=await api(`/quote-versions/${versionId}/mark-sent`,{channel:'微信',receiver:'隔离验收客户',request_key:crypto.randomUUID()})
 assert.equal(sent.status,200,JSON.stringify(sent))
 const accepted=await api(`/quote-versions/${versionId}/accept`,{})
 assert.equal(accepted.status,200,JSON.stringify(accepted))
 assert.equal((await api(`/quotes/${quoteId}`,undefined,'GET')).data.status,'accepted')
 await b.navigate(`/quotes/${quoteId}`)
 await b.wait(`document.body.innerText.includes('客户已接受')`)
 await b.screenshot('06-accepted-quote')
 passed('正式报价登记发送与客户接受完整落库')
 await b.navigate('/inquiries');await b.wait(`document.body.innerText.includes('查看原报价')`)
 await b.click('查看原报价');await b.wait(`location.pathname==='/quotes/${quoteId}'`)
 await b.screenshot('06-return-original-quote')
 passed('需求返回原报价，不生成重复报价')
 // The latest inquiry can be revised; history and approved source remain unchanged.
 await b.navigate('/inquiries');await b.wait(`document.body.innerText.includes('隔离UI定制产品')`)
 const rowRoot=`[...document.querySelectorAll('tbody tr')].find(e=>e.innerText.includes('隔离UI定制产品'))`
 await b.click('更多',rowRoot)
 await b.wait(`document.querySelector('.semi-dropdown-menu')`)
 assert.doesNotMatch(await b.evaluate('document.body.innerText'),/准备订单|商机/)
 await b.click('修订')
 await b.wait(`(${modal})?.innerText.includes('生成新版')`)
 await b.fill('input[placeholder="如：客户把烫金改成 UV，数量降到 800"]','客户调整数量为200')
 await fillLabel('数量','200')
 await click('生成新版')
 await until(async()=>(await state()).inquiries.length===2)
 s=await state();const revised=s.inquiries.find(i=>i.id!==id)
 assert.equal(revised.version,2);assert.equal(revised.quantity,'200.000');assert.equal(revised.opportunity_id,null)
 assert.equal(s.inquiries.find(i=>i.id===id).quantity,'123.125')
 assert.equal((await api(`/inquiries/${revised.id}/oa-approvals`,undefined,'GET')).data.length,0)
 passed('需求修订生成独立 V2，原需求和旧审批保留')
 await b.wait(`document.body.innerText.includes('v2')`)
 await b.click('更多',rowRoot);await b.click('历史')
 await b.wait(`(${modal})?.innerText.includes('版本历史')`)
 assert.match(await text(),/v1/);assert.match(await text(),/v2/)
 assert.doesNotMatch(await text(),/准备订单|商机/)
 await b.screenshot('07-version-history')
 passed('版本历史、原报价和去商机后的入口一致')
 // New revision needs its own OA approval, including rejected/resubmitted rounds.
 const current=(await api('/custom-inquiries',undefined,'GET')).data.items.find(i=>i.id===revised.id)
 const photoBody=new FormData();photoBody.set('business_type','inquiry');photoBody.set('business_id',String(revised.id))
 // Use the known synthetic test image, without reading any user files.
 const {readFileSync}=await import('node:fs')
 photoBody.set('file',new Blob([readFileSync(png)],{type:'image/png'}),'qa-revision.png')
 const uploaded=await fetch(base+'/api/v1/files/upload',{method:'POST',body:photoBody});assert.equal(uploaded.status,200)
 const draft=current.extra.oa_draft
 const oaPayload={extra_fields:draft.fields,quote_owner_user_id:draft.quote_owner_user_id,attachment_file_ids:[]}
 let round1=await api(`/inquiries/${revised.id}/oa-approval`,oaPayload)
 assert.equal(round1.status,200,JSON.stringify(round1))
 await control({oa_status:'rejected',quotation_status:'rejected',oa_instance_id:round1.data.instance_id})
 assert.equal((await api(`/oa-instances/${round1.data.id}/sync`,{})).status,200)
 const round2=await api(`/inquiries/${revised.id}/oa-approval`,{...oaPayload,resubmit:true})
 assert.equal(round2.status,200,JSON.stringify(round2));assert.equal(round2.data.submit_round,2)
 const rounds=(await api(`/inquiries/${revised.id}/oa-approvals`,undefined,'GET')).data
 assert.equal(rounds.length,2);assert.equal(rounds[0].status,'pending');assert.equal(rounds[1].status,'rejected')
 const replay=await api(`/inquiries/${revised.id}/oa-approval`,{...oaPayload,resubmit:true})
 assert.equal(replay.data.id,round2.data.id)
 const revisedQuote=await api(`/custom-inquiries/${revised.id}/create-quote`,{unit_cost:'5.25',quoted_price:'11'})
 assert.equal(revisedQuote.status,200,JSON.stringify(revisedQuote))
 const stillBlocked=await api(`/quote-versions/${revisedQuote.data.version_id}/submit-approval`,{})
 assert.equal(stillBlocked.status,422,JSON.stringify(stillBlocked));assert.match(stillBlocked.message,/核价|报价复核/)
 passed('新版不沿用旧核价；驳回后新轮重提及重复重提均正确')
 // Optimistic concurrency: saved data must not be silently overwritten.
 await b.navigate('/inquiries');await b.wait(`document.body.innerText.includes('v2')`)
 await b.click('编辑',rowRoot);await b.wait(`document.querySelector('[aria-label="材质及工艺要求"]')`)
 await control({stale_inquiry:revised.id})
 await b.fill('[aria-label="材质及工艺要求"]','未保存的并发编辑内容')
 await click('保存草稿')
 await b.wait(`document.body.innerText.includes('同事已修改')`)
 assert.equal(await b.evaluate(`document.querySelector('[aria-label="材质及工艺要求"]').value`),'未保存的并发编辑内容')
 await b.screenshot('08-stale-edit-keeps-input')
 await click('取消')
 passed('并发修改被拦截，用户输入保留')
 // New inquiry saves once even if the photo upload fails after the row committed.
 await b.navigate('/inquiries?new=1');await b.wait(`document.querySelector('[aria-label="产品名称"]')`)
 await b.fill('[aria-label="产品名称"]','隔离新建上传重试')
 await b.fill('[aria-label="预估订购数量"]','2')
 await b.fill('[aria-label="材质及工艺要求"]','新建照片重试验收')
 await select('CRM 关联客户','隔离验收客户')
 await choosePhoto()
 assert.equal((await state()).inquiries.length,2)
 await control({fail_upload_once:true})
 await click('保存草稿')
 await b.wait(`window.__qaToasts.some(t=>t.includes('照片尚未全部上传'))`)
 assert.equal((await state()).inquiries.filter(i=>i.title==='隔离新建上传重试').length,1)
 await click('保存草稿')
 await b.wait(`!document.querySelector('.semi-modal')||![...document.querySelectorAll('.semi-modal')].some(e=>e.getBoundingClientRect().width)`)
 s=await state();assert.equal(s.inquiries.length,3);assert.equal(s.inquiries.filter(i=>i.title==='隔离新建上传重试').length,1)
 passed('新建保存后上传失败重试不重复建单')
 // OA unavailable keeps the full form and permits local draft storage.
 await control({oa_enabled:false})
 await b.navigate('/inquiries?new=1');await b.wait(`document.querySelector('[aria-label="产品名称"]')`)
 await b.wait(`document.body.innerText.includes('询价审批暂未启用')`)
 const formText=await text()
 for(const label of ['产品名称','预估订购数量','材质及工艺要求','对接报价员','产品型号及规格'])assert.ok(formText.includes(label),label)
 await b.fill('[aria-label="产品名称"]','隔离OA暂停草稿')
 await click('保存草稿')
 await until(async()=>(await state()).inquiries.some(i=>i.title==='隔离OA暂停草稿'))
 passed('OA 暂停仍可保存草稿，字段不丢失')
 // Small viewport: scroll through the whole form and keep footer buttons accessible.
 await b.navigate('/inquiries?new=1');await b.wait(`document.querySelector('[aria-label="产品名称"]')`)
 await b.send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:false})
 await sleep(250)
 const bounds=await b.evaluate(`(()=>{const m=${modal};const r=m.getBoundingClientRect();const buttons=[...m.querySelectorAll('.oa-form-actions button')].map(e=>{const r=e.getBoundingClientRect();return {text:e.textContent,x:r.x,right:r.right,y:r.y,bottom:r.bottom}});return {width:innerWidth,height:innerHeight,modalWidth:r.width,bodyWidth:document.documentElement.scrollWidth,buttons}})()`)
 assert.ok(bounds.modalWidth<=bounds.width,JSON.stringify(bounds));assert.ok(bounds.bodyWidth<=bounds.width,JSON.stringify(bounds))
 for(const r of bounds.buttons){assert.ok(r.x>=0&&r.right<=bounds.width&&r.y>=0&&r.bottom<=bounds.height,JSON.stringify(bounds))}
 await b.screenshot('09-mobile-complete-form')
 const scrollPoint=await b.evaluate(`(()=>{const r=document.querySelector('.semi-modal-body').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()`)
 await b.send('Input.dispatchMouseEvent',{type:'mouseWheel',deltaX:0,deltaY:5000,...scrollPoint})
 await sleep(200)
 const scroll=await b.evaluate(`(()=>{const e=document.querySelector('.semi-modal-body');return {top:e.scrollTop,height:e.clientHeight,total:e.scrollHeight}})()`)
 assert.ok(scroll.top>0&&scroll.top+scroll.height>=scroll.total-3,JSON.stringify(scroll))
 await b.screenshot('10-mobile-form-bottom')
 await click('取消')
 passed('390px 窄屏表单无横向溢出、完整滚动与底部操作可用')
 assert.equal(b.errors.length,0,JSON.stringify(b.errors))
 assert.ok(!(await state()).requests.some(r=>r.path.includes('/opportunities')))
 passed('无浏览器运行异常、全流程不访问商机接口')


 writeFileSync(out+'/result.json',JSON.stringify({results,state:await state(),browserErrors:b.errors},null,2))
} catch(error) {
 console.error(error.stack);if(b)console.error('TOASTS='+JSON.stringify(await b.evaluate('window.__qaToasts')));try{writeFileSync(out+'/failure-state.json',JSON.stringify(await state(),null,2))}catch{}
 if(b){try{await b.screenshot('failure');writeFileSync(out+'/failure.html',await b.evaluate('document.body.outerHTML'))}catch{}}
 process.exitCode=1
} finally {if(b)await b.close();server.kill();closeSync(log)}
