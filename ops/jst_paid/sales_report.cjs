'use strict'
// Existing callers receive seven cells. --profit adds separate, read-only report evidence.
function readReport(withProfit = false) {
  const [header, body] = document.querySelectorAll('table')
  const names = i => Array.from(header.rows[i].cells, c => c.innerText.trim())
  const top = names(0), sub = names(1)
  if (top[2] !== '线上单号' || top[3] !== '内部单号' || top[9] !== '订单利润' ||
      sub[0] !== '订单销售数量(扣退)' || sub[1] !== '订单销售金额(扣退)' ||
      sub[7] !== '销售金额(扣退)' || sub[9] !== '其中:手动调整收入' ||
      sub[34] !== '退款金额合计') throw Error('report layout changed')
  // Resolve the two-tier header instead of assuming every visible group has a fixed width.
  function findColumn(label) {
    if (top.filter(name => name === '订单利润').length !== 1) return -1
    const groups = Array.from(header.rows[0].cells)
    const leaves = Array.from(header.rows[1].cells)
    const width = cells => cells.reduce((sum, cell) => sum + cell.colSpan, 0)
    const nested = cells => cells.filter(cell => cell.rowSpan === 1)
    const start = width(nested(groups.slice(0, 9)))
    const end = start + groups[9].colSpan
    if (width(nested(groups)) !== leaves.length || leaves.some(cell => cell.colSpan !== 1) ||
        groups[9].rowSpan !== 1 || start > 7 || end <= 7 ||
        width(groups.slice(0, 9)) - start !== 7) return -1
    const matches = []
    sub.forEach((name, i) => {
      const key = name.replace(/\s/g, '').replace(/（/g, '(').replace(/）/g, ')')
      if (i >= start && i < end && key === label) matches.push(i + 7)
    })
    return matches.length === 1 ? matches[0] : -1
  }
  function amount(value) {
    if (!value || !/^-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d{1,6})?$/.test(value)) return null
    return value.replace(/,/g, '')
  }
  const cost = withProfit ? findColumn('销售成本(扣退)') : -1
  const gross = withProfit ? findColumn('毛利额') : -1
  return Array.from(body.rows, row => {
    const cells = Array.from(row.cells, c => c.innerText.trim())
    const review = [2,3,7,8,14,16,41].map(i => cells[i])
    if (!withProfit) return review
    const aligned = Array.from(row.cells).every(cell => cell.colSpan === 1) &&
      Array.from(header.rows[0].cells).reduce((n, cell) => n + cell.colSpan, 0) === cells.length
    return { review, salesCost: aligned ? amount(cells[cost]) : null,
      grossProfit: aligned ? amount(cells[gross]) : null }
  })
}

async function main() {
  const withProfit = process.argv[2] === '--profit'
  const refs = process.argv.slice(withProfit ? 3 : 2)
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
    const rows = await page.evaluate(readReport, withProfit)
    if (!rows.length || rows.some(r => !refs.includes((withProfit ? r.review : r)[0]))) throw Error('scope')
    console.log(JSON.stringify(rows))
  } finally {
    await context.close()
  }
}
if (require.main === module) main().catch(() => {
  console.error('聚胜算订单利润未能核实，请检查登录及报表列')
  process.exitCode = 1
})
