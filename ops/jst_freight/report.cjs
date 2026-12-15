'use strict'
// Existing managed JST browser profile. No export file, ERP writes or profile copying.
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const [start, end] = process.argv.slice(2)
function checkWindow() {
  const hour = Number(new Intl.DateTimeFormat('en-GB', {timeZone:'Asia/Shanghai',hour:'2-digit',hourCycle:'h23'}).format(new Date()))
  if (!(hour >= 2 && hour < 5)) throw Error('outside window')
}

async function readPage(frame) {
  return frame.locator('table').evaluateAll(tables => {
    const names = ['发货时间','物流单号','内部订单号','出库单号','账单运费支出','运费','店铺ID',
                   '发货仓','系统收货省市区','账单物流公司','币种','账单币种','货币']
    const all = tables.map(t => Array.from(t.querySelectorAll('thead tr:last-child th'), th=>th.innerText.trim()))
    const index = all.findIndex(h=>names.slice(0,7).every(n=>h.filter(k=>n===k).length===1))
    if (index < 0) return null
    const headers = all[index]
    const ids = headers.flatMap((h,i)=>names.includes(h)?[i]:[])
    const container = tables[index].closest('.ant-table') || tables[index].parentElement.parentElement.parentElement
    const rows = Array.from(container.querySelectorAll('tbody tr[data-row-key]')).filter(r=>r.getClientRects().length)
    if (!rows.length || rows.some(r => r.cells.length !== headers.length)) return null
    return rows.map(r=>Object.fromEntries(ids.map(i=>[headers[i], r.cells[i].innerText.trim()])))
  })
}

async function collect(page) {
  await page.goto('https://www.erp321.com/epaas', {waitUntil:'domcontentloaded', timeout:35000})
  const data = page.getByText('数据',{exact:true}).filter({visible:true}).first()
  await data.click({timeout:20000})
  await page.getByText(/订单运费查询/).filter({visible:true}).first().click()
  const frame = page.frameLocator('iframe[name="iframe-DinDanYunFeiChaXun"],iframe[id="iframe-DinDanYunFeiChaXun"],iframe[title="iframe-DinDanYunFeiChaXun"]').first()
  await frame.getByText('订单发货时间',{exact:true}).first().waitFor()
  const first = frame.getByPlaceholder('开始日期').first()
  const last = frame.getByPlaceholder('结束日期').first()
  await first.click()
  for (const [box, day] of [[first,start],[last,end]]) {
    await box.fill(day)
    await box.press('Enter')
  }
  const toggle = frame.getByText('只看有账单',{exact:true}).first()
    .locator('xpath=ancestor-or-self::*[.//*[@role="switch"]][1]').getByRole('switch')
  if (await toggle.getAttribute('aria-checked') === 'false') await toggle.click()
  const verify = async () => {
    checkWindow()
    if (await first.inputValue() !== start || await last.inputValue() !== end ||
        await toggle.getAttribute('aria-checked') !== 'true') throw Error('filters')
  }
  await verify()
  await frame.getByRole('button',{name:/^搜\s*索$/}).first().click()
  const seen = new Set()
  let expected
  for (let n=1; n<=2000; n++) {
    let batch
    for (let attempt=0; attempt<20; attempt++) {
      await page.waitForTimeout(attempt ? 750 : 2500)
      await verify()
      if (await frame.locator('.ant-spin-spinning:visible').count()) continue
      const count = (await frame.locator('.ant-pagination-total-text').first().innerText()).match(/共\s*([\d,]+)\s*条/)
      if (!count) continue
      const total = Number(count[1].replaceAll(',',''))
      if (total===0 && n===1) {
        if (attempt < 5) continue
        process.stdout.write(JSON.stringify({total:0})+'\n')
        return
      }
      if (expected != null && total!==expected) throw Error('total changed')
      if (Number(await frame.locator('.ant-pagination-item-active').first().innerText()) !== n) continue
      const rows = await readPage(frame)
      if (!rows || rows.some(r=>seen.has(r['出库单号']))) continue
      expected = total
      batch=rows
      break
    }
    if (!batch) throw Error('invalid page')
    for (const row of batch) {
      const id=row['出库单号']
      if (!id || seen.has(id)) throw Error('duplicate')
      seen.add(id)
    }
    process.stdout.write(JSON.stringify({rows:batch})+'\n')
    const next = frame.locator('.ant-pagination-next').first()
    const disabled = await next.getAttribute('aria-disabled') === 'true' || await next.locator('button:disabled').count()>0
    if (disabled) {
      if (seen.size!==expected) throw Error('incomplete')
      process.stdout.write(JSON.stringify({total:expected})+'\n')
      return
    }
    if (seen.size>=expected) throw Error('overflow')
    await next.click()
  }
  throw Error('page limit')
}

async function main() {
  checkWindow()
  if (![start,end].every(s=>/^\d{4}-\d\d-\d\d$/.test(s)) || start>end) throw Error('dates')
  const context=await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile',{
    executablePath:'/usr/bin/google-chrome',headless:true,chromiumSandbox:true,acceptDownloads:false,
    viewport:{width:1600,height:950}
  })
  try {
    const page=context.pages()[0] ?? await context.newPage()
    page.setDefaultTimeout(15000)
    await collect(page)
  } finally { await context.close() }
}
main().catch(()=>{console.error('JST freight report unavailable or incomplete');process.exitCode=1})
