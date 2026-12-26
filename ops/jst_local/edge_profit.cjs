'use strict'
// Use the existing report parsers in the local package. No direct report requests.
const {readEvidence, validate, matched} = require('./supply_profit.cjs')
const {readReport} = require('./sales_report.cjs')
const URL = 'https://ss.erp321.com/profit-report/order-profit'

// Runs in the dedicated work tab. Return checks and counts only. The parsers
// below extract the same visible columns as the production readers.
async function form({action, mode, filter, option, selector, dateMode}) {
  const all = selector => [...document.querySelectorAll(selector)]
  const visible = el => !!el?.getClientRects().length && getComputedStyle(el).visibility !== 'hidden'
  const only = values => values.length === 1 ? values[0] : null
  const field = selector => only(all(selector).filter(visible))
  const selected = id => document.querySelector(id)?.closest('.ant-select')
    ?.querySelector('.ant-select-selection-item')?.innerText.trim()
  const delay = ms => new Promise(resolve=>setTimeout(resolve,ms))
  async function wait(test, ms) {
    const until = Date.now()+ms
    do {
      const result = test()
      if (result) return result
      await delay(100)
    } while (Date.now()<until)
    throw Error('聚胜算页面等待超时')
  }
  const start = 'input[placeholder="开始日期"]', end = 'input[placeholder="结束日期"]'
  function read() {
    const from = field(start), to = field(end), id = field('#idType')
    const tracks = all('#lIds')
    if (tracks.length > 1) throw Error('filter')
    if (!from || !to || !id || !selected('#dateFld') || !selected('#type')) return null
    return {date:selected('#dateFld'),type:selected('#type'),start:from.value,end:to.value,
      id:id.value, tracks:tracks[0]?.value || ''}
  }
  if (action === 'select') {
    if (selected(selector)===option) return true
    const item = await wait(()=>only(all('.ant-select-item-option').filter(
      el=>visible(el) && el.title.trim() === option && el.innerText.trim()===option)),4500)
    item.click()
    await wait(()=>selected(selector)===option,4000)
    // Changing the date basis can reset the order-number dropdown.
    await delay(380)
    return true
  }
  if (action === 'inspect') {
    const values = await wait(()=> {
      const v = read()
      return v && (!mode || (v.date===dateMode && v.type===mode)) ? v : null
    },12000)
    if (values.id || values.tracks) throw Error('filter')
    return {date:values.date,type:values.type,start:values.start,end:values.end}
  }
  if (action === 'advanced') {
    if (!field('#lIds')) {
      const labels = all('a,button,span,div').filter(el=>visible(el) && el.textContent.trim()==='高级筛选')
      const label = only(labels.filter(el=>!labels.some(child=>child!==el && el.contains(child))))
      if (!label) throw Error('filter')
      label.click()
    }
    await wait(()=>field('#lIds'),4000)
    return true
  }
  const correct = () => {
    const v = read()
    return v && v.date===filter.dateMode && v.type===filter.mode &&
      v.start===filter.start && v.end===filter.end && v.id===filter.id && v.tracks===filter.tracks
  }
  const table = () => document.querySelectorAll('table')[1]
  const button = () => only(all('button').filter(b=>visible(b) && /^查\s*询$/.test(b.innerText.trim())))
  const loading = () => {
    const owner = table()?.closest('.ant-spin-nested-loading') || document
    return !!owner.querySelector('.ant-spin-spinning') || button()?.classList.contains('ant-btn-loading')
  }
  function count() {
    if (all('.ant-pagination-next:not(.ant-pagination-disabled)').some(visible) ||
        all('.ant-pagination-prev:not(.ant-pagination-disabled)').some(visible)) return -1
    const body = table()
    if (!visible(body)) return null
    if (body.rows[0]?.cells.length > 10) return body.rows.length
    if (body.querySelector('.ant-empty') && /暂无数据|暂无记录/.test(body.innerText)) return 0
    return null
  }
  if (action === 'verify') return !!(correct() && !loading() && count()===filter.count)
  if (action !== 'query') throw Error('scope')
  const submit = await wait(()=>correct() && !loading() && !button()?.disabled && button(),4500)
  const before = table(), first = before?.rows[0], old = before?.innerText
  submit.click()
  let busy = false, previous, stableSince
  return wait(()=>{
    if (all('.ant-message-error,.ant-notification-notice-error').some(visible)) throw Error('report unavailable')
    if (!correct()) throw Error('filter')
    if (loading()) {
      busy = true
      stableSince = null
      return false
    }
    const rows = count(), current = table()
    if (rows === null) return false
    // A pre-existing grid is never evidence of this click. A completed empty
    // query may retain the original placeholder even after the spinner clears.
    const changed = current !== before || current?.rows[0] !== first || current?.innerText !== old
    if (!changed && !(busy && rows === 0)) return false
    if (!stableSince || previous !== current?.innerText) {
      previous = current?.innerText
      stableSince = Date.now()
    }
    return Date.now()-stableSince >= 400 ? {count:rows} : false
  },24500)
}

async function collect(edge, script, args, input) {
  const sales = script === 'sales_report.cjs'
  const profit = sales && args[0] === '--profit'
  const refs = args.slice(profit ? 1 : 0)
  const mode = sales ? '线上单号' : '内部单号'
  // Legacy adjusted-sales and collection checks request the grouped online
  // reference, just like sales_report.cjs. Shipment evidence always uses send date.
  const dateMode = sales ? '支付时间' : '发货时间'
  let batch
  if (sales) {
    if (!refs.length || refs.length>15 || new Set(refs).size!==refs.length ||
        refs.some(x=>typeof x!=='string' || !/^[A-Za-z0-9_.-]{1,100}$/.test(x))) throw Error('scope')
  } else {
    if (!['supply_profit.cjs','profit_fetch.cjs'].includes(script) || args.length) throw Error('scope')
    batch = typeof input==='string' || Buffer.isBuffer(input) ? JSON.parse(input) : input
    validate(batch)
  }
  const act = (action, extra={}) => edge.act(form,{action,...extra})
  const last = edge.lastProfitFilter
  delete edge.lastProfitFilter
  // Only reuse our own exact, complete previous result in the dedicated tab.
  const reuse = script==='profit_fetch.cjs' && !batch.byOid && last?.tracks &&
    last.tracks!==batch.orders.map(o=>o.tracking).join(',') &&
    await act('verify',{filter:last})
  if (reuse) {
    await act('advanced')
    await edge.fill('#lIds','')
    await edge.press('#lIds','Tab')
    await edge.press('#idType','Escape')
    await edge.click('#idType')
  } else await edge.goto(URL)
  let basis = await act('inspect')
  for (const [id, field, option] of [['dateFld','date',dateMode],['type','type',mode]]) {
    if (basis[field] === option) continue
    await edge.click(`.ant-select:has(#${id}) .ant-select-selector`)
    await act('select',{option,selector:'#'+id})
    if (id==='dateFld') basis=await act('inspect')
  }
  const current = await act('inspect',{mode,dateMode})
  // The original sales reference lookup supplies no dates. Retain and verify
  // its fresh page's date range instead of inferring dates from order numbers.
  const start = batch?.start ?? current.start, end = batch?.end ?? current.end
  // A fresh direct online-number search can have both date fields blank.
  // Query by the exact references only, retaining the two blank values in verify().
  if (!(sales && start==='' && end==='') &&
      (![start,end].every(d=>/^\d{4}-\d\d-\d\d$/.test(d) && new Date(d).toISOString().slice(0,10)===d)
      || start>end)) throw Error('dates')
  const dates = [['开始日期',start,current.start],['结束日期',end,current.end]]
  if (start > current.end) dates.reverse()
  for (const [name,value,existing] of dates) {
    if (value === existing) continue
    const selector = `input[placeholder="${name}"]`
    await edge.click(selector)
    await edge.fill(selector,value)
    await edge.press(selector,'Enter')
    await new Promise(resolve=>setTimeout(resolve,350))
  }
  const id = sales ? refs.join(',') : batch.byOid ? batch.orders[0].oid : ''
  const tracks = id ? '' : batch.orders.map(o=>o.tracking).join(',')
  if (id) {
    await edge.fill('#idType',id)
    await edge.press('#idType','Tab')
  } else {
    await act('advanced')
    await edge.fill('#lIds',tracks)
    await edge.press('#lIds','Tab')
    await edge.press('#idType','Escape')
    await edge.click('#idType')
  }
  const filter = {mode,dateMode,start,end,id,tracks}
  // A fast reused page can submit four reports in less than 30 seconds.
  // Space out the submits, keeping the final filter check inside form().
  if (script==='profit_fetch.cjs') {
    const remaining = (edge.nextReportAt ?? 0) - performance.now()
    if (remaining>0) await new Promise(resolve=>setTimeout(resolve,Math.ceil(remaining)))
    edge.nextReportAt = performance.now()+10000
  }
  const {count} = await act('query',{filter})
  if (!Number.isInteger(count)) throw Error('report unavailable')
  if (!sales && (count<=0 || count>batch.orders.length)) return []
  if (sales && count!==refs.length) throw Error('scope')
  const rows = await edge.act(sales ? readReport : readEvidence,profit)
  if (!Array.isArray(rows) || rows.length!==count || !await act('verify',{filter:{...filter,count}}))
    throw Error('filter')
  if (sales) {
    const cells = rows.map(row=>profit ? row.review : row)
    if (cells.some(r=>!Array.isArray(r) || r.length!==7 || !refs.includes(r[0]) || !/^[1-9]\d{0,17}$/.test(r[1])) ||
        [0,1].some(i=>new Set(cells.map(r=>r[i])).size!==refs.length)) throw Error('scope')
    return rows
  }
  const found = matched(batch.orders,rows)
  // Refresh after two successful batches. A third or fourth query on the
  // same report page has intermittently failed even with spaced submits.
  if (!reuse && script==='profit_fetch.cjs' && tracks && found.length===batch.orders.length)
    edge.lastProfitFilter={...filter,count}
  // A valid subset is only a regrouping hint to the upstream complete-batch guard.
  return found.length===rows.length ? found : []
}

module.exports = {collect}
