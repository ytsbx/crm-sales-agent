'use strict'
// Read-only companion to export.cjs. Emit only IDs proven by the current filtered grid.
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const ids = process.argv.slice(2)
if (!ids.length || ids.length > 20 || new Set(ids).size !== ids.length ||
    ids.some(id => !/^[1-9]\d{0,15}$/.test(id))) process.exit(2)

async function verify(page) {
  await page.goto('https://www.erp321.com/epaas', {waitUntil:'domcontentloaded'})
  const visible = async (loc, timeout) => loc.first().waitFor({state:'visible', timeout}).then(()=>true,()=>false)
  if (await visible(page.getByText('账号密码登录'),2800)) throw Error('登录已失效')
  if (await visible(page.getByText(/订购到期或即将到期店铺\/异常提醒/),4500)) await page.mouse.click(1172,162)
  if (await visible(page.getByText('点击Logo图标，可快速搜索菜单！'),1000)) await page.mouse.click(347,36)
  await page.mouse.click(30,82)
  for(let n=0;n<40;n++) {
    if((await Promise.all(page.frames().map(f=>f.getByText('订单操作',{exact:true}).first().isVisible().catch(()=>false)))).some(Boolean)) break
    if(n===39) throw Error('未找到订单菜单')
    await page.waitForTimeout(250)
  }
  await page.mouse.click(121,67)
  const role = (frame,type,name) => frame.getByRole(type,{name,exact:true})
  for(let i=0;i<60;i++) {
    for(const frame of page.frames()) {
      const filter=role(frame,'textbox','内部订单号')
      if (!await filter.isVisible().catch(()=>false)) continue
      const check = name => role(frame,'checkbox',name)
      const required=['非合并订单','非拆分订单','发货中(打单拣货)','已发货']
      const forbidden=['合并订单','拆分订单','待付款','已付款待审核','已客审待财审']
      const valid=async()=>{
        if ((await filter.inputValue()).trim()!==ids.join(',')) return false
        for(const name of [...required,...forbidden])
          if (await check(name).isChecked()!==required.includes(name)) return false
        return true
      }
      const find=async()=> {
        const found=[]
        for(const id of ids) {
          const cell=frame.getByText(id,{exact:true})
          if(await cell.count()!==1 || !await cell.isVisible()) continue
          const row=cell.locator('xpath=ancestor::tr[1]')
          if(await row.getByText(/^供销(?:\+|Plus)?$/i).isVisible()) found.push(id)
        }
        return found
      }
      await filter.fill(ids.join(','))
      for(const name of required) await check(name).check()
      if(!await valid()) throw Error('筛选条件无效')
      // Exclude stale rows until the previous grid has been replaced.
      const before=await frame.getByText(new RegExp('^(?:'+ids.join('|')+')$')).elementHandles()
      await role(frame,'button','组合查询').click()
      for(let n=0;n<40;n++) {
        await page.waitForTimeout(350)
        if ((await Promise.all(before.map(el=>el.evaluate(e=>e.isConnected)))).some(Boolean)) continue
        const count=await frame.getByText(/总共\s*1\s*页\s*\d+\s*条记录/).first().innerText({timeout:1000}).catch(()=>'')
        if(!count) continue
        const hits=await find()
        if(hits.length && hits.length===Number(count.match(/(\d+)\s*条记录/)[1]) && await valid()) return hits
      }
      return []
    }
    await page.waitForTimeout(300)
  }
  throw Error('未找到订单查询')
}
;(async()=>{
  const ctx=await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile',{
    executablePath:'/usr/bin/google-chrome',headless:true,chromiumSandbox:true,viewport:{width:1280,height:840}})
  try {
    const page=await ctx.newPage()
    page.setDefaultTimeout(12000)
    console.log(JSON.stringify(await verify(page)))
  } finally {await ctx.close()}
})().catch(()=>{console.error('供销订单网页筛选核验失败');process.exitCode=1})
