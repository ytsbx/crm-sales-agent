'use strict'
// Read-only companion to export.cjs. Emit only IDs proven by the current filtered grid.
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const ids = process.argv.slice(2)
if (!ids.length || ids.length > 6 || new Set(ids).size !== ids.length ||
    ids.some(id => !/^[1-9]\d{0,15}$/.test(id))) process.exit(2)

async function verify(page) {
  await page.goto('https://www.erp321.com/epaas', {waitUntil:'domcontentloaded'})
  const visible = async (loc, timeout) => loc.first().waitFor({state:'visible', timeout}).then(()=>true,()=>false)
  if (await visible(page.getByText('账号密码登录'),2800)) throw Error('登录已失效')
  if (await visible(page.getByText(/订购到期或即将到期店铺\/异常提醒/),4500)) await page.mouse.click(1172,162)
  if (await visible(page.getByText('点击Logo图标，可快速搜索菜单！'),1000)) await page.mouse.click(347,36)
  await page.mouse.click(30,82)
  for(let n=0;n<90;n++) {
    if((await Promise.all(page.frames().map(f=>f.getByText('订单操作',{exact:true}).first().isVisible().catch(()=>false)))).some(Boolean)) break
    if(n===89) throw Error('未找到订单菜单')
    await page.waitForTimeout(250)
  }
  await page.mouse.click(121,67)
  const role = (frame,type,name) => frame.getByRole(type,{name,exact:true})
  for(let i=0;i<60;i++) {
    for(const frame of page.frames()) {
      const filter=role(frame,'textbox','内部订单号')
      if (!await filter.isVisible().catch(()=>false)) continue
      await filter.fill(ids.join(','))
      await filter.press('Enter')
      for(let n=0;n<25;n++){
        await page.waitForTimeout(450)
        if(await filter.inputValue()!==ids.join(',')) throw Error('filter')
        const results=(await Promise.all(page.frames().map(f=>f.evaluate(ids=>{
          const hits=[]
          for(const e of document.querySelectorAll('._jt_row ._jt_cell_o_id .o_id')){
            const id=e.innerText.trim()
            if(!e.getClientRects().length || !ids.includes(id)) continue
            const row=e.closest('._jt_row')
            const cell=k=>row.querySelector('._jt_cell_'+k)?.innerText.trim() || ''
            const type=cell('o_id').replace(/\s/g,'')
            if(type!==id+'已退款' || !cell('labels').includes('月结（业务用）') ||
               cell('status')!=='已发货') continue
            const ref=cell('so_id')
            if(!/^[0-9]+-[0-9]+$/.test(ref)) continue
            hits.push({id,ref,refunded:true,sent:true,monthly:true,
              amount:cell('pay_amount').split('\n')[0],paid:cell('paid_amount')})
          }
          return hits
        },ids).catch(()=>[])))).flat()
        if(results.length && new Set(results.map(r=>r.id)).size===results.length) return results
      }
      return []
    }
    await page.waitForTimeout(300)
  }
  throw Error('未找到订单查询')
}
;(async()=>{
  const ctx=await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile',{
    executablePath:'/usr/bin/google-chrome',headless:true,chromiumSandbox:true,viewport:{width:4000,height:1700}})
  try {
    const page=await ctx.newPage()
    page.setDefaultTimeout(12000)
    console.log(JSON.stringify(await verify(page)))
  } finally {await ctx.close()}
})().catch(e=>{console.error(e.message==='登录已失效'?'登录已失效':'退款订单网页筛选核验失败');process.exitCode=1})
