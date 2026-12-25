'use strict'
// Existing managed JST browser profile. Streams ERP exports and deletes the download; no ERP writes or profile copying.
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const [start, end] = process.argv.slice(2)
const targeted = process.argv[4] === '--estimates'
const forceExport = process.argv[4] === '--export'
const EXPORT_AFTER = 1000
const EXPORT_WAIT_MS = 180000
const tracks = targeted ? JSON.parse(require('node:fs').readFileSync(0,'utf8')) : []
function shanghaiTime() {
  return new Intl.DateTimeFormat('sv-SE', {timeZone:'Asia/Shanghai', year:'numeric', month:'2-digit',
    day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'}).format(new Date())
}
if (targeted && (!Array.isArray(tracks) || !tracks.length || tracks.length>300 ||
    new Set(tracks).size!==tracks.length || tracks.some(t=>!/^[A-Za-z0-9_-]{2,100}$/.test(t))))
  throw Error('invalid tracking scope')
function checkWindow() {
  if (targeted) return // Bounded tracking lookup, no bill import.
  const hour = Number(new Intl.DateTimeFormat('en-GB', {timeZone:'Asia/Shanghai',hour:'2-digit',hourCycle:'h23'}).format(new Date()))
  if (!(hour >= 2 && hour < 5)) throw Error('outside window')
}

async function readPage(frame) {
  return frame.locator('table').evaluateAll(tables => {
    const names = ['发货时间','物流单号','内部订单号','出库单号','账单运费支出','运费','店铺ID',
                   '发货仓','系统收货省市区','账单物流公司','币种','账单币种','货币',
                   '系统运费支出','运费收入']
    const all = tables.map(t => Array.from(t.querySelectorAll('thead tr:last-child th'), th=>th.innerText.trim()))
    const index = all.findIndex(h=>names.slice(0,7).every(n=>h.filter(k=>n===k).length===1))
    if (index < 0) return null
    const headers = all[index]
    const ids = headers.flatMap((h,i)=>names.includes(h)?[i]:[])
    // JST may split the header and body and omit data-row-key entirely.
    const visibleRows = table => Array.from(table.querySelectorAll('tbody tr'))
      .filter(r=>r.getClientRects().length && r.cells.length === headers.length && r.innerText.trim())
    const rows = visibleRows(tables[index])
    if (!rows.length && tables[index+1] && !all[index+1].length)
      rows.push(...visibleRows(tables[index+1]))
    if (!rows.length) return null
    return rows.map(r=>Object.fromEntries(ids.map(i=>[headers[i], r.cells[i].innerText.trim()])))
  })
}

async function historyRecords(frame) {
  const rows = frame.locator('tr:visible').filter({hasText: /已完成/}).filter({hasText: /下\s*载/})
  const count = await rows.count()
  const out = []
  for (let i = 0; i < count; i++) {
    const row = rows.nth(i)
    const text = (await row.innerText()).replace(/\s+/g, ' ').trim()
    if (/\b20\d\d-\d\d-\d\d \d\d:\d\d:\d\d\b/.test(text)) out.push({row, text})
  }
  return out
}

async function showExportHistory(page, frame, button) {
  const history = frame.getByText('近一天导出记录', {exact: true}).first()
  if (await history.isVisible().catch(() => false)) return true
  await button.hover().catch(() => {})
  await page.waitForTimeout(1200)
  if (await history.isVisible().catch(() => false)) return true
  const more = button.locator('xpath=following-sibling::button[1]')
  if (await more.count()) {
    await more.click().catch(() => {})
    await page.waitForTimeout(1200)
  }
  return await history.isVisible().catch(() => false)
}

async function collectExport(page, frame, verify, expected) {
  await verify()
  const button = frame.getByRole('button', {name: /^导\s*出$/}).first()
  if (!await button.count()) throw Error('export button missing')
  const before = new Set()
  const beforeKnown = await showExportHistory(page, frame, button)
  if (beforeKnown) {
    for (const item of await historyRecords(frame)) before.add(item.text)
  }
  const clickedAt = shanghaiTime()
  await button.click({timeout: 8000})
  await showExportHistory(page, frame, button)
  await frame.getByText('近一天导出记录', {exact: true}).first().waitFor({timeout: 15000})
  const deadline = Date.now() + EXPORT_WAIT_MS
  let picked = null
  while (Date.now() < deadline) {
    await page.waitForTimeout(1500)
    await verify()
    for (const item of await historyRecords(frame)) {
      const stamp = (item.text.match(/\b20\d\d-\d\d-\d\d \d\d:\d\d:\d\d\b/) || [''])[0]
      if (beforeKnown ? !before.has(item.text) : stamp >= clickedAt) {
        picked = item.row
        break
      }
    }
    if (picked) break
  }
  if (!picked) throw Error('export task timeout')
  const downloading = page.waitForEvent('download', {timeout: 45000})
  await picked.getByText(/^下\s*载$/).last().click({timeout: 8000})
  const file = await downloading
  if (!file || !/\.xlsx$/i.test(file.suggestedFilename())) throw Error('invalid export file')
  process.stdout.write(JSON.stringify({export: 'xlsx', filename: file.suggestedFilename(),
    expected, startedAt: shanghaiTime()}) + '\n')
  const stream = await file.createReadStream()
  for await (const chunk of stream) process.stdout.write(chunk)
  await file.delete().catch(() => {})
}

async function collect(page) {
  await page.goto('https://www.erp321.com/epaas', {waitUntil:'domcontentloaded', timeout:60000})
  const data = page.getByText('数据',{exact:true}).filter({visible:true}).first()
  await data.click({timeout:45000})
  await page.getByText(/订单运费查询/).filter({visible:true}).first().click()
  const frame = page.frameLocator('iframe[name="iframe-DinDanYunFeiChaXun"],iframe[id="iframe-DinDanYunFeiChaXun"],iframe[title="iframe-DinDanYunFeiChaXun"]').first()
  await frame.getByText('订单发货时间',{exact:true}).first().waitFor()
  const first = frame.getByPlaceholder('开始日期').first()
  const last = frame.getByPlaceholder('结束日期').first()
  // The first visit can show a Reactour walkthrough over the date picker.
  await first.waitFor()
  async function dismissTour() {
    for (const owner of page.frames()) {
      const mask = owner.locator('.reactour__mask rect:visible').first()
      if (!await mask.count().catch(()=>0)) continue
      const helper = owner.locator('.reactour__popover').first()
      const skip = helper.getByText(/^(跳过引导|跳过|我知道了|知道了|关闭引导|不再提示|结束引导)$/).first()
      if (await skip.isVisible()) await skip.click({timeout:3500})
      else await owner.locator('body').press('Escape')
      await mask.waitFor({state:'hidden',timeout:5000})
    }
  }
  await page.waitForTimeout(2500)
  await dismissTour()
  for (const [box, day] of [[first,start],[last,end]]) {
    await box.click({timeout:3000}).catch(async e=>{
      if (!String(e).includes('reactour__mask')) throw e
      await dismissTour()
      await box.click({timeout:4000})
    })
    await box.fill(day,{timeout:5000})
    await box.press('Enter')
  }
  const toggle = frame.getByText('只看有账单',{exact:true}).first()
    .locator('xpath=ancestor-or-self::*[.//*[@role="switch"]][1]').getByRole('switch')
  const wanted = targeted ? 'false' : 'true'
  if (await toggle.getAttribute('aria-checked') !== wanted) await toggle.click()
  if (targeted) {
    await dismissTour()
    await frame.getByText('请输入物流单号',{exact:true}).first().evaluate(e=>e.click())
    const input=frame.locator('textarea:visible').first()
    await input.fill(tracks.join(','))
    const popup=input.locator('xpath=ancestor::*[.//button][1]')
    await popup.locator('button').filter({hasText:/^确\s*(认|定)$/}).first().click()
    await input.waitFor({state:'hidden'})
  }
  const verify = async () => {
    checkWindow()
    if (await first.inputValue() !== start || await last.inputValue() !== end ||
        await toggle.getAttribute('aria-checked') !== wanted) throw Error('filters')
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
      if (targeted && total>tracks.length) continue
      if (total===0 && n===1) {
        if (attempt < 5) continue
        process.stdout.write(JSON.stringify({total:0})+'\n')
        return
      }
      if (expected != null && total!==expected) throw Error('total changed')
      if (Number(await frame.locator('.ant-pagination-item-active').first().innerText()) !== n) continue
      if (!targeted && n === 1 && (forceExport || total > EXPORT_AFTER)) {
        await collectExport(page, frame, verify, total)
        return
      }
      const rows = await readPage(frame)
      if (targeted && rows?.some(r=>!tracks.includes(r['物流单号']))) continue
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
    executablePath:'/usr/bin/google-chrome',args:['--restore-last-session'],headless:true,chromiumSandbox:true,acceptDownloads:true,
    viewport:{width:1600,height:950}
  })
  try {
    const page=context.pages()[0] ?? await context.newPage()
    page.setDefaultTimeout(45000)
    await collect(page)
  } finally { await context.close() }
}
main().catch(()=>{console.error('JST freight report unavailable or incomplete');process.exitCode=1})
