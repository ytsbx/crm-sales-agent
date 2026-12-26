'use strict'
// One order batch, then reverse lookups without any order filter.
// Never log payment references, cookies, or Playwright call details.
function payment(cells) {
  const [,oid,type,note,time] = cells
  const m = /^供销支付\s+(\d+(?:\.\d{1,4})?)#d#ext_pay:([a-f0-9]{32})$/i.exec(note)
  if (!m || type !== '分销付款' || !/^\d+$/.test(oid) ||
      !/^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/.test(time)) throw Error('付款记录格式变化')
  return {oid,amount:m[1],receipt:m[2],time}
}

async function collect(page, start, end, ids) {
  page.setDefaultTimeout(10000)
  await page.goto('https://www.erp321.com/epaas',{waitUntil:'domcontentloaded'})
  const reports=page.getByText('报表',{exact:true}).first()
  await page.waitForTimeout(3500)
  await reports.click()
  await page.getByText('订单操作日志',{exact:true}).and(page.locator(':visible')).first().click()
  let f
  for(let i=0;i<40;i++){
    const matches=[]
    for(const frame of page.frames()){
      if(await frame.getByPlaceholder('操作记录').isVisible().catch(()=>false) &&
          await frame.getByPlaceholder('回车输入多个').isVisible().catch(()=>false)) matches.push(frame)
    }
    if(matches.length===1){f=matches[0];break}
    await page.waitForTimeout(250)
  }
  if(!f) throw Error('日志筛选栏不唯一')
  const orders=f.getByPlaceholder('回车输入多个')
  const notes=f.getByPlaceholder('操作记录')
  const fields=f.getByRole('textbox')
  await orders.waitFor()
  if (await fields.count()!==6) throw Error('筛选项变化')
  const fill=async (box,value)=>{
    await box.click()
    await box.press('ControlOrMeta+a')
    await box.press('Backspace')
    if(value) await box.fill(value)
    await box.press('Tab')
  }
  await fill(fields.nth(0), start)
  await fill(fields.nth(1), end)
  await fields.nth(3).fill('分销付款')
  const query=async (scope,ref)=>{
    await fill(orders,scope)
    await fill(notes,ref)
    const expected=[start,end,scope,'分销付款',ref,'']
    async function check(){
      const values=await fields.evaluateAll(xs=>xs.map(x=>x.value.trim()))
      if(JSON.stringify(values)!==JSON.stringify(expected)) throw Error('范围不符')
    }
    await check()
    const rows=f.getByRole('row').filter({hasText:'供销支付'})
    await rows.evaluateAll(xs=>xs.forEach(x=>x.dataset.crmOld='1'))
    await f.getByText('搜索',{exact:true}).and(f.locator(':visible')).first().click()
    for(let i=0;i<48;i++){
      await page.waitForTimeout(250)
      const data=await rows.evaluateAll(xs=>xs.map(x=>x.dataset.crmOld ? null :
        [...x.querySelectorAll('td,[role="cell"]')].map(c=>c.innerText.trim().replace(/\u00a0/g,' '))))
      if(!data.length || data.includes(null)) continue
      const text=await f.locator('body').innerText()
      if(!new RegExp('操作合计数[：:]\\s*'+data.length+'(?!\\d)').test(text) ||
          !new RegExp('共\\s*'+data.length+'\\s*条记录\\s*1/1\\s*页').test(text)) continue
      await check()
      const hits=data.map(payment)
      if(hits.every(h=>ref ? h.receipt===ref : ids.includes(h.oid))) return hits
    }
    throw Error('付款查询未完整返回')
  }
  const logs=await query(ids.join(','),'')
  if(logs.length>ids.length) throw Error('存在多笔付款')
  for(const log of logs){
    const matches=await query('',log.receipt)
    log.owners=matches.filter(x=>x.time===log.time && x.amount===log.amount).length===matches.length
      ? matches.map(x=>x.oid) : []
  }
  return logs
}
async function main(){
  const [start,end,...ids]=process.argv.slice(2)
  if(!ids.length || ids.length>12 || ids.some(x=>!/^\d{1,16}$/.test(x)) ||
      ![start,end].every(x=>/^\d{4}-\d\d-\d\d$/.test(x))) throw Error('范围错误')
  const {chromium}=require('/opt/crm-jst-browser-login/playwright')
  const ctx=await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile',{
    executablePath:'/usr/bin/google-chrome',headless:true,chromiumSandbox:true,viewport:{width:1600,height:1600}})
  try {console.log(JSON.stringify(await collect(await ctx.newPage(),start,end,ids)))}
  finally {await ctx.close()}
}
module.exports={payment}
if(require.main===module) main().catch(()=>{console.error('分销付款日志范围未通过核验');process.exitCode=1})
