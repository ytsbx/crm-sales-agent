'use strict'
// Read only the seven necessary cells. No files or credentials are exported.
function readReport() {
  const [header, body] = document.querySelectorAll('table')
  const names = i => Array.from(header.rows[i].cells, c => c.innerText.trim())
  const top = names(0), sub = names(1)
  if (top[2] !== '线上单号' || top[3] !== '内部单号' || top[9] !== '订单利润' ||
      sub[0] !== '订单销售数量(扣退)' || sub[1] !== '订单销售金额(扣退)' ||
      sub[7] !== '销售金额(扣退)' || sub[9] !== '其中:手动调整收入' ||
      sub[34] !== '退款金额合计') throw Error('report layout changed')
  return Array.from(body.rows, row => {
    const cells = Array.from(row.cells, c => c.innerText.trim())
    return [2,3,7,8,14,16,41].map(i => cells[i])
  })
}

async function main() {
  const refs = process.argv.slice(2)
  if (!refs.length || refs.length > 15 || !refs.every(r => /^[A-Za-z0-9_.-]{1,100}$/.test(r))) throw Error('scope')
  const { chromium } = require('/opt/crm-jst-browser-login/playwright')
  const context = await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile', {
    executablePath: '/usr/bin/google-chrome', headless: true, chromiumSandbox: true,
    acceptDownloads: false, viewport: { width: 1678, height: 900 }
  })
  try {
    const page = await context.newPage()
    await page.goto('https://ss.erp321.com/profit-report/order-profit', { waitUntil: 'domcontentloaded' })
    const input = page.getByPlaceholder('输入单号可直接查询，多个用逗号或换行分隔').first()
    await input.fill(refs.join(','))
    if (await input.inputValue() !== refs.join(',')) throw Error('filter')
    await page.getByRole('button', { name: /^查\s*询$/ }).click()
    await page.waitForFunction(ids => [...document.querySelectorAll('table')][1]?.rows &&
      Array.from(document.querySelectorAll('table')[1].rows).some(r => ids.includes(r.cells[2]?.innerText.trim())), refs)
    const rows = await page.evaluate(readReport)
    if (!rows.length || rows.some(r => !refs.includes(r[0]))) throw Error('scope')
    console.log(JSON.stringify(rows))
  } finally {
    await context.close()
  }
}
if (require.main === module) main().catch(() => {
  console.error('聚胜算订单利润未能核实，请检查登录及报表列')
  process.exitCode = 1
})
