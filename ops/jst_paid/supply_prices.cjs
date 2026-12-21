'use strict'
// Read-only effective prices. Use a new query form per distributor to avoid stale results.
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const profile = '/var/lib/crm-jst-browser/profile'
const batches = JSON.parse(require('node:fs').readFileSync(0,'utf8'))
async function firstVisible(page, get, timeout = 45000, last = false) {
  const deadline = Date.now() + timeout
  do {
    const frames = last ? [...page.frames()].reverse() : page.frames()
    for (const frame of frames) {
      try {
        const matches = await get(frame).all()
        if (last) matches.reverse()
        for (const match of matches) if (await match.isVisible()) return match
      } catch {}
    }
    if (Date.now() < deadline) await page.waitForTimeout(300)
  } while (Date.now() < deadline)
  return null
}
const text = (value, exact = true) => frame => frame.getByText(value, {exact})
async function need(page, get, label, timeout, last) {
  const locator = await firstVisible(page, get, timeout, last)
  if (!locator) throw Error('未找到：'+label)
  return locator
}
;(async()=>{
  const context=await chromium.launchPersistentContext(profile,{
    executablePath:'/usr/bin/google-chrome',args:['--restore-last-session'],headless:true,chromiumSandbox:true,
    acceptDownloads:false, viewport:{width:1280,height:840},
  })
  try{
    const page=context.pages()[0] ?? await context.newPage()
    await page.goto('https://www.erp321.com/epaas',{waitUntil:'domcontentloaded',timeout:60000})
    if (await firstVisible(page,text('账号密码登录'),2800)) throw Error('聚水潭登录已失效，请人工登录')
    const reminder=await firstVisible(page,text(/订购到期或即将到期店铺\/异常提醒/,false),4500)
    if (reminder) await page.mouse.click(1172,162)
    if (await firstVisible(page,text('点击Logo图标，可快速搜索菜单！'),1000)) await page.mouse.click(347,36)
    await page.mouse.click(30,143)
    await page.waitForTimeout(1400)
    const entry=await need(page,text('分销价格及规则设置'),'价格',4000)
    await entry.click({timeout:5000})
    const dist=await (async()=>{for(let i=0;i<45;i++){
      for(const pg of context.pages())if(pg!==page && await pg.getByText('小站',{exact:true}).count())return pg
      await page.waitForTimeout(1000)
    }throw Error('未进入分销版')})()
    const tab=await need(dist,text('查询分销商价格及可见'),'价格查询',18000)
    await tab.click()
    const f = await (await tab.elementHandle()).ownerFrame()
    const input = f.locator('#DistributionRegularNoSale_channelCoId')
    const products = f.locator('input[name="itemCodes"]')
    const results = []
    for (const {id, name, codes} of batches) {
      if (!/^\d+$/.test(id) || !name || !codes.length || codes.length > 8 ||
          codes.some(k=>!k || /[,，\r\n]/.test(k))) throw Error('invalid target')
      if (results.length) throw Error('每次仅查询一个分销商')
      await f.getByText('请输入商品编码和分销商进行查询，此两项为必填项',{exact:true}).waitFor({timeout:6000})
      await products.fill(codes.join(','))
      await input.click()
      await input.fill(id)
      const opts=f.locator('.ant-select-item-option:visible')
      await opts.first().waitFor({timeout:9000})
      await dist.waitForTimeout(1800)
      const matches=await opts.evaluateAll((els,{id,name})=>els.map((e,i)=>
        e.getAttribute('label')===name ? i : -1
      ).filter(i=>i>=0), {id,name})
      const ids=await f.getByRole('option',{includeHidden:true}).allTextContents()
      if(ids.length!==1 || ids[0].trim()!==id || matches.length!==1 || await opts.count()!==1 || await input.inputValue()!==id)throw Error('分销商编号或名称未匹配')
      await opts.nth(matches[0]).click()
      if(await products.inputValue()!==codes.join(','))throw Error('商品筛选不符')
      await f.getByRole('button',{name:/搜\s*索/}).last().click({timeout:4000})
      await f.waitForFunction(()=>Array.from(document.querySelectorAll('tr')).some(
        tr=>tr.getClientRects().length && tr.cells.length>=6 && ['是','否'].includes(tr.cells[2].innerText.trim())
      ),null,{timeout:10000})
      const grid = await f.locator('tr:visible').evaluateAll(els=>els.map(tr=>
        Array.from(tr.cells,c=>c.innerText.trim())).filter(row=>row.length>=6))
      if(!grid.some(row=>row[1]==='商品编码' && row[2]==='是否可售' && row[4]==='分销价'))
        throw Error('分销价表头变化')
      const items=grid.filter(row=>['是','否'].includes(row[2])).map(r=>({
        sku:r[1],available:r[2]==='是',price:r[4]
      }))
      if(items.length!==codes.length || new Set(items.map(r=>r.sku)).size!==codes.length ||
         items.some(r=>!codes.includes(r.sku))) throw Error('返回商品范围不完整')
      results.push({id,items})
    }
    console.log(JSON.stringify(results))
  } finally {await context.close()}
})().catch(e=>{console.error(e.message.split('\n')[0]);process.exitCode=1})
