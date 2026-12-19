'use strict'
// Only return the order-level cost formula. Never use the estimated freight as a bill.
const profile = '/var/lib/crm-jst-browser/profile'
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
async function orderFilter(page) {
  return await firstVisible(page,frame=>frame.getByRole('textbox',{name:'内部订单号',exact:true}),4500)
    ?? await need(page,frame=>frame.locator('input[placeholder*="批量搜索"]').first(),'内部订单号')
}
async function scope(page, values) {
  await need(page,text(new RegExp(`总共\\s*\\d+\\s*页\\s*${values.length}\\s*条记录`),false),'指定订单的结果数')
  const filter = await orderFilter(page)
  if ((await filter.inputValue()).trim() !== values.join(',')) throw Error('内部订单号筛选值不一致')
  await need(page,text(new RegExp(`^(?:${values.join('|')})$`)),'对应的可见内部订单号',5000)
}
async function read(orders) {
  const {chromium}=require('/opt/crm-jst-browser-login/playwright')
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
    await page.mouse.click(30,82)
    await need(page,text('订单操作'),'订单菜单')
    await page.mouse.click(121,67)
    await need(page,text('内部订单号'),'订单表')
    const result=[]
    for (let i=0; i<orders.length; i+=6) {
      const part=orders.slice(i,i+6)
      const filter=await orderFilter(page)
      await filter.fill(part.join(','))
      await filter.press('Enter')
      await scope(page,part)

      let rows
      for(let retry=0; retry<8 && !rows; retry++){
        await page.waitForTimeout(400)
        for (const frame of page.frames()){
          rows=await frame.evaluate(collect,part)
          if(rows)break
        }
      }
      if (!rows) throw Error('订单范围未核实')
      result.push(...rows)
    }
    return result
  } finally { await context.close() }
}
function collect(ids) {
  const header=document.querySelector('._jt_cell_head_orderProfit')
  if (!header?.title.includes('应付金额-商品总成本-运费支出')) return null
  const result=[]
  for(const cell of document.querySelectorAll('._jt_cell_orderProfit')){
    if (!cell.getClientRects().length) continue
    const row=cell.closest('._jt_row')
    const labels = [...row.querySelectorAll('a,span,div')].map(e=>e.innerText?.trim())
    const matches=ids.filter(id=>labels.includes(id))
    if(matches.length!==1) continue
    result.push([matches[0],cell.innerText.trim()])
  }
  return new Set(result.map(r=>r[0])).size===ids.length && result.length===ids.length ? result : null
}
async function main(ids){
  if(!ids.length || ids.length>50 || new Set(ids).size!==ids.length ||
     !ids.every(id=>/^[1-9]\d{0,17}$/.test(id))) throw Error('订单范围异常')
  console.log(JSON.stringify(await read(ids)))
}
if(require.main===module)main(process.argv.slice(2)).catch(e=>{
  const scopeErrors = ['未找到：指定订单的结果数', '内部订单号筛选值不一致',
    '未找到：对应的可见内部订单号', '订单范围未核实']
  console.error(e.message.includes('登录已失效') ? '登录已失效' : '聚水潭商品成本核对未完成')
  process.exitCode = scopeErrors.includes(e.message) ? 42 : 1})
