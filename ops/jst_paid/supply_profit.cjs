// Group + leaf are both essential: 发货前退款 and 发货后退款 repeat the same labels.
function readEvidence() {
  const [header, body] = document.querySelectorAll('table')
  const [top, leaves] = Array.from(header.rows, r => Array.from(r.cells))
  const norm = s => s.replace(/\s/g, '').replaceAll('（','(').replaceAll('）',')').replaceAll('：',':')
  let pos = 0
  const keys = []
  for (const group of top) {
    const title = norm(group.innerText)
    if (group.rowSpan === 2 && group.colSpan === 1) keys.push(title)
    else if (group.rowSpan === 1) {
      for (let i = 0; i < group.colSpan; i++) {
        const leaf = leaves[pos++]
        if (leaf?.colSpan !== 1) throw Error('report leaf layout')
        keys.push(title + '/' + norm(leaf.innerText))
      }
    } else throw Error('report group layout')
  }
  const unique = key => keys.indexOf(key) === keys.lastIndexOf(key) ? keys.indexOf(key) : -1
  if (pos !== leaves.length || unique('线上单号') < 0 || unique('内部单号') < 0) throw Error('report identity')
  const fields = {
    netSales:'订单利润/销售金额(扣退)', salesCost:'订单利润/销售成本(扣退)', gross:'订单利润/毛利额',
    otherIncome:'订单利润/其中:其他调整收入',
    adjustment:'订单利润/其中:手动调整收入', expenses:'订单利润/订单费用', operatingProfit:'订单利润/经营利润',
    freightIncome:'订单数据/运费收入', shippedCost:'订单数据/实发成本', shippedQty:'订单数据/实发数量',
    refund:'退款合计/退款金额合计', refundCost:'退款合计/退款成本合计',
    returnedQty:'发货后退款/退回数量', returnedCost:'发货后退款/退回成本', postRefund:'发货后退款/退款金额',
    preRefund:'发货前退款/退款金额', packaging:'订单费用/包材费(自动匹配)',
    estimatedFreight:'订单费用/快递费(自动匹配)', billExpense:'订单费用/账单费用(自动匹配)',
    manualCost:'订单利润/其中:手动调整成本',
    otherCost:'订单利润/其中:其他调整成本',
    goodsCost:'订单数据/商品成本',
    classifiedCost:'订单销售数据(其中分类单)/分类单销售成本(扣退)',
    manualExpense:'订单费用/人工维护',
    refundSubsidy:'退款合计/其中:退平台补贴',
    preRefundSubsidy:'发货前退款/退平台补贴', postRefundSubsidy:'发货后退款/退平台补贴'
  }
  return Array.from(body.rows, row => {
    const cells = Array.from(row.cells)
    if (cells.length !== keys.length || cells.some(c => c.colSpan !== 1 || c.rowSpan !== 1)) throw Error('report alignment')
    const value = k => cells[unique(k)]?.innerText.trim()
    const item = {ref:value('线上单号'), oid:value('内部单号'), type:value('订单类型')}
    for (const [name, key] of Object.entries(fields)) {
      const s = value(key)
      item[name] = s && /^-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$/.test(s) ? s.replaceAll(',','') : null
    }
    return item
  })
}

function validate({start,end,orders,byOid=false}) {
  const date = s => /^\d{4}-\d\d-\d\d$/.test(s) && new Date(s).toISOString().slice(0,10) === s
  if (!date(start) || !date(end) || start > end || Date.parse(end)-Date.parse(start)>30*86400000 ||
      !Array.isArray(orders) || !orders.length || orders.length>25 ||
      typeof byOid !== 'boolean' || (byOid && (start !== end || orders.length !== 1 ||
        orders[0].tracking !== undefined || typeof orders[0].offline !== 'boolean')) ||
      orders.some(o => !/^[1-9]\d{0,17}$/.test(o.oid) || (!byOid && (typeof o.tracking !== 'string' || !/^[A-Za-z0-9_-]{2,100}$/.test(o.tracking)))) ||
      ['oid','tracking'].some(k => new Set(orders.map(o => o[k])).size !== orders.length)) throw Error('scope')
}

function matched(orders, rows) {
  const wanted = new Map(orders.map(o => [o.oid, o.offline === true]))
  return rows.filter(r => wanted.has(r.oid) && r.type &&
    r.type.split(/[,，]/).some(t=>t.trim()==='供销Plus') === !wanted.get(r.oid) &&
    /^[A-Za-z0-9_.-]{1,100}$/.test(r.ref) && rows.filter(a => a.oid === r.oid).length === 1)
}

// 每批使用新页面，只等待订单表所在区域。其他卡片的加载动画不能阻塞已经返回的报表。
function reportState() {
  const table = document.querySelectorAll('table')[1]
  if (!table || table.closest('.ant-spin-nested-loading')?.querySelector('.ant-spin-spinning')) return false
  if (table.rows[0]?.cells.length > 10) return 'ready'
  // 空表仍须等待整个页面加载完成，防止把初始占位符当作查无记录。
  if (!document.querySelector('.ant-spin-spinning') && table.querySelector('.ant-empty') &&
      /暂无数据|暂无记录/.test(table.innerText)) return 'empty'
  return false
}

const URL_LIST = 'https://pf.erp321.com/WebApi/PF/OrderSku/GetOrderSkuList?uvalue=pfcweb_profit-report.order-profit'

async function query(page, batch) {
  let stage = '打开报表'
  try {
    return await queryPage(page,batch, value => { stage = value })
  } catch (error) {
    if (error.name === 'TimeoutError') console.error('聚胜算超时阶段',stage)
    throw error
  }
}

async function queryPage(page, batch, phase) {
  validate(batch)
  const {start,end,orders} = batch
  await page.goto('https://ss.erp321.com/profit-report/order-profit',{waitUntil:'domcontentloaded',timeout:20000})
  phase('日期')
  const dateMode = page.locator('.ant-select').filter({has:page.locator('#dateFld')}).first()
  const selected = dateMode.locator('.ant-select-selection-item')
  if ((await selected.innerText()).trim() !== '发货时间') {
    await dateMode.locator('.ant-select-selector').click()
    await page.locator('.ant-select-item-option[title="发货时间"]:visible').click()
  }
  const assertMode = async () => {
    if ((await selected.innerText()).trim() !== '发货时间' ||
        (await page.locator('.ant-select').filter({has:page.locator('#type')}).first().locator('.ant-select-selection-item').innerText()).trim() !== '内部单号')
      throw Error('filter')
  }
  await assertMode()
  const dates = [['开始日期',start],['结束日期',end]]
  for (const [ph,v] of dates) {
    const field = page.getByPlaceholder(ph).first()
    await field.click()
    await field.fill(v)
    await field.press('Enter')
    await page.waitForTimeout(350)
  }
  if (batch.byOid) {
    phase('内部单号筛选')
    const field = page.locator('#idType')
    await field.fill(orders[0].oid)
    await field.press('Tab')
    if (await field.inputValue() !== orders[0].oid) throw Error('filter')
  } else {
    phase('运单筛选')
    await page.getByText('高级筛选',{exact:true}).first().click()
    const tracks = orders.map(o=>o.tracking).join(',')
    const input = page.locator('#lIds')
    await input.fill(tracks)
    await input.press('Tab')
    await page.keyboard.press('Escape')
    if (await input.isVisible()) await page.mouse.click(16,145)
    if (await input.inputValue() !== tracks || await page.locator('#idType').inputValue()) throw Error('filter')
  }
  for (const [ph,v] of dates) {
    if (await page.getByPlaceholder(ph).first().inputValue() !== v) throw Error('dates')
  }
  await assertMode()
  phase('提交及响应')
  const [response] = await Promise.all([
    page.waitForResponse(r => r.url() === URL_LIST && r.request().method() === 'POST',{timeout:30000}),
    page.getByRole('button',{name:/^查\s*询$/}).first().click()
  ])
  if (response.request().postDataJSON()?.data?.condition?.dateFld !== 'send_date') throw Error('filter')
  const status = response.status()
  if ([401,403,429].includes(status) || (status >= 300 && status < 400)) throw Error('session paused')
  if (status !== 200) throw Error('report unavailable')
  const result = await response.json()
  if (result?.code !== 0) throw Error('session paused')
  if (result.page?.count === 0 && Array.isArray(result.data?.dataList) && !result.data.dataList.length)
    return []
  phase('表格渲染')
  const state = await page.waitForFunction(reportState,null,{timeout:35000})
  if (await state.jsonValue() === 'empty') return []
  const rows = await page.evaluate(readEvidence)
  if (rows.length > orders.length || await page.locator('.ant-pagination-next:not(.ant-pagination-disabled)').count())
    return [] // 多页或同一运单多行，交回上层拆查，不截取第一页
  return matched(orders,rows)
}

module.exports = {URL_LIST, reportState, readEvidence, validate, matched, query}
if (require.main === module) (async()=>{
  const batch = JSON.parse(require('node:fs').readFileSync(0,'utf8'))
  validate(batch)
  const {chromium} = require('/opt/crm-jst-browser-login/playwright')
  const ctx = await chromium.launchPersistentContext('/var/lib/crm-jst-browser/profile',{
    executablePath:'/usr/bin/google-chrome',headless:true,chromiumSandbox:true,
    acceptDownloads:false,viewport:{width:1600,height:950}})
  try {
    const page = await ctx.newPage()
    page.setDefaultTimeout(11000)
    console.log(JSON.stringify(await query(page,batch)))
  } finally { await ctx.close() }
})().catch(()=>{console.error('聚胜算供销报表未通过核对');process.exitCode=1})
