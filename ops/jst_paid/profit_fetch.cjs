'use strict'
const {createInterface} = require('node:readline')
const {makeReader} = require('./profit_api.cjs')
const {validate,query} = require('./supply_profit.cjs')

function launch() {
  const {chromium} = require('/opt/crm-jst-browser-login/playwright')
  return chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile', {
    executablePath:'/usr/bin/google-chrome', headless:true, chromiumSandbox:true,
    acceptDownloads:false, viewport:{width:1600, height:950}
  })
}

// 调用方持有浏览器锁。每条输入独占新页面，输出只含该次查询的原始行。
async function run(input, output, open = launch, read = makeReader(undefined, msg => console.error(msg))) {
  const lines = createInterface({input, crlfDelay:Infinity, terminal:false})
  let context
  try {
    for await (const line of lines) {
      const batch = JSON.parse(line)
      validate(batch)
      context ??= await open()
      const page = await context.newPage()
      let rows
      try {
        page.setDefaultTimeout(11000)
        rows = await (batch.byOid ? query : read)(page, batch)
        if (!Array.isArray(rows)) throw Error('invalid response')
      } finally {
        await page.close()
      }
      await new Promise((resolve, reject) => {
        output.write(JSON.stringify(rows) + '\n', error => error ? reject(error) : resolve())
      })
    }
  } finally {
    lines.close()
    await context?.close()
  }
}

function failureLabel(error) {
  // Never log a Playwright exception verbatim: it can contain order or customer data.
  if (error?.message === 'session paused') return '聚胜算接口拒绝查询或限流，暂停本批'
  if (error?.name === 'TimeoutError') return '聚胜算页面等待超时'
  if (['dates','filter','scope'].includes(error?.message)) return '聚胜算筛选条件未通过核验'
  if (['report alignment','report identity','report group layout','report leaf layout'].includes(error?.message))
    return '聚胜算报表结构未通过核验'
  return '聚胜算批次查询失败'
}

module.exports = {run, failureLabel}
if (require.main === module) {
  // 管道断开由 write 回调抛给 run 清理浏览器，避免默认错误处理打印堆栈。
  process.stdout.on('error', () => {})
  run(process.stdin, process.stdout).catch(error => {
    process.stdin.destroy()
    console.error(failureLabel(error))
    process.exitCode = error?.message === 'session paused' ? 77 : 1
  })
}
