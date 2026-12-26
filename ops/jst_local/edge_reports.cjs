'use strict'

// Runs in the already verified work tab. No browser state is retained between
// reads. Only the fields used by the existing CRM importers leave the page.
async function readScreen(q) {
  const delay = ms => new Promise(resolve => setTimeout(resolve,ms))
  const requireMatch = ok => { if (!ok) throw Error('聚水潭查询范围或结果不符') }
  const visible = e => e.getClientRects().length && e.ownerDocument.defaultView.getComputedStyle(e).visibility === 'visible'
  const all = (root,css) => [...root.querySelectorAll(css)].filter(visible)
  const one = list => { requireMatch(list.length === 1); return list[0] }
  const text = e => e.innerText.trim()
  const named = (root,name,css='button,a,span,div,label,li,[role="button"]') => {
    const hits = all(root,css).filter(e => text(e).replace(/\s/g,'') === name)
    return hits.filter(e => !hits.some(other => e !== other && e.contains(other)))
  }
  const docs = (d=document) => [d,...all(d,'iframe').flatMap(f => f.contentDocument ? docs(f.contentDocument) : [])]
  async function wait(read) {
    for (let n=0;n<40;n++) {
      const result = read()
      if (result) return result
      await delay(250)
    }
    throw Error('聚水潭查询未完整返回')
  }
  const findForm = predicate => wait(() => {
    const hits = docs().filter(predicate)
    return hits.length && one(hits)
  })
  const busy = root => all(root,'.ant-spin-spinning,[aria-busy="true"],.datagrid-mask').length
  async function fill(box,value,key='Tab') {
    requireMatch(visible(box) && !box.disabled)
    const w = box.ownerDocument.defaultView
    const type = box.tagName === 'TEXTAREA' ? w.HTMLTextAreaElement : w.HTMLInputElement
    box.click()
    box.focus()
    // Range pickers can be read-only until focus has activated that side.
    if (box.readOnly) await wait(()=>!box.readOnly)
    Object.getOwnPropertyDescriptor(type.prototype,'value').set.call(box,value)
    box.dispatchEvent(new w.Event('input',{bubbles:true}))
    box.dispatchEvent(new w.Event('change',{bubbles:true}))
    await delay(80)
    const code = key === 'Enter' ? 13 : 9
    for (const event of ['keydown','keyup'])
      box.dispatchEvent(new w.KeyboardEvent(event,{key,code:key,keyCode:code,which:code,bubbles:true}))
    box.blur()
    await delay(80)
  }

  if (q.kind === 'report') {
    const {start,end,tracks,page} = q
    const frame = q.standalone ? document : await wait(() => {
      const matches = all(document,'iframe').filter(f =>
        ['id','name','title'].some(k => f.getAttribute(k) === 'iframe-DinDanYunFeiChaXun'))
      return matches.length && one(matches).contentDocument
    })
    const box = label => one(all(frame,'input[placeholder="' + label + '日期"]'))
    const switchBox = () => {
      let el = one(named(frame,'只看有账单'))
      while (el && !all(el,'[role="switch"]').length) el = el.parentElement
      requireMatch(el)
      return one(all(el,'[role="switch"]'))
    }
    const wanted = tracks ? 'false' : 'true'
    const check = () => requireMatch(
      named(frame,'订单发货时间').length === 1 && box('开始').value === start && box('结束').value === end &&
      switchBox().getAttribute('aria-checked') === wanted &&
      (tracks || named(frame,'请输入物流单号').length === 1))
    const next = () => one(all(frame,'.ant-pagination-next'))
    const disabled = e => e.getAttribute('aria-disabled') === 'true' || all(e,'button:disabled').length > 0
    const number = () => Number(text(one(all(frame,'.ant-pagination-item-active'))))
    const columns = ['发货时间','物流单号','内部订单号','出库单号','账单运费支出','运费','店铺ID',
      '发货仓','系统收货省市区','账单物流公司','币种','账单币种','货币','系统运费支出','运费收入']
    let confirmedEmpty = false
    function readRows() {
      confirmedEmpty = false
      const tables = all(frame,'table')
      const headers = tables.map(t => all(t,'thead tr:last-child th').map(text))
      const eligible = headers.filter(h => columns.slice(0,7).every(label => h.includes(label)))
      if (!eligible.length) return null
      const header = one(eligible)
      const keys = header.filter(h => columns.includes(h))
      requireMatch(new Set(keys).size === keys.length)
      const idx = headers.indexOf(header)
      const body = t => all(t,'tbody tr').filter(r => text(r) && r.cells.length === header.length)
      let rows = body(tables[idx])
      const target = !rows.length && headers[idx+1]?.length === 0 ? tables[idx+1] : tables[idx]
      if (target !== tables[idx]) rows = body(target)
      const placeholders = all(target,'tbody .art-empty-wrapper')
      const visibleRows = all(target,'tbody tr').filter(r=>text(r))
      confirmedEmpty = placeholders.length===1 && text(placeholders[0])==='暂无数据' &&
        visibleRows.length===1 && text(visibleRows[0])==='暂无数据' && visibleRows[0].contains(placeholders[0])
      return rows.map(row => Object.fromEntries(keys.map(k => [k,text(row.cells[header.indexOf(k)])])))
    }
    if (page === 1) {
      await wait(() => named(frame,'订单发货时间').length && all(frame,'input[placeholder="开始日期"]').length)
      for (const d of new Set([document,frame])) {
        if (!all(d,'.reactour__mask rect').length) continue
        const popup = one(all(d,'.reactour__popover'))
        one(all(popup,'button,a').filter(e => /^(跳过引导|跳过|我知道了|知道了|关闭引导|结束引导)$/.test(text(e)))).click()
        await wait(() => !all(d,'.reactour__mask rect').length)
      }
      if (!q.prepared) {
        await fill(box('开始'),start,'Enter')
        await fill(box('结束'),end,'Enter')
      }
      if (switchBox().getAttribute('aria-checked') !== wanted) switchBox().click()
      await wait(() => switchBox().getAttribute('aria-checked') === wanted)
      if (tracks) {
        one(named(frame,'请输入物流单号')).click()
        const input = await wait(() => all(frame,'textarea').length && one(all(frame,'textarea')))
        await fill(input,tracks.join(','))
        requireMatch(input.value === tracks.join(','))
        let popup = input.parentElement
        while (popup && !all(popup,'button').length) popup = popup.parentElement
        requireMatch(popup && popup !== frame.body)
        one(all(popup,'button').filter(e => /^确\s*[认定]$/.test(text(e)))).click()
        await wait(() => !visible(input))
      }
      await wait(() => !busy(frame))
    } else {
      requireMatch(number() === page-1 && !disabled(next()))
    }
    check()
    // A stale "0 results" can cause a whole month of withdrawals. Require
    // positive evidence that the query replaced the previous results.
    const old = all(frame,'.ant-pagination-total-text,tbody tr,.ant-empty')
    const before = old.map(text)
    if (page === 1) one(named(frame,'搜索','button')).click()
    else next().click()
    let stable = '', confirmations = 0
    return wait(() => {
      check()
      if (busy(frame)) { stable = ''; return false }
      const current = all(frame,'.ant-pagination-total-text,tbody tr,.ant-empty')
      const refreshed = current.length !== old.length || current.some((e,i) => old[i] !== e || before[i] !== text(e))
      const totals = all(frame,'.ant-pagination-total-text')
      if (!refreshed || !totals.length) return false
      const match = text(one(totals)).match(/共\s*([\d,]+)\s*条/)
      if (!match) return false
      const total = Number(match[1].replaceAll(',',''))
      const rows = readRows()
      if (!rows) return false
      if (!total && (rows.length || (!confirmedEmpty && !all(frame,'.ant-empty,.ant-table-placeholder').length))) return false
      if (total && (!rows.length || !all(frame,'.ant-pagination-item-active').length || number() !== page)) return false
      const result = {total,rows,last:total === 0 || disabled(next())}
      const signature = JSON.stringify(result)
      confirmations = signature === stable ? confirmations+1 : 1
      stable = signature
      // Initial empty placeholders can persist for several seconds.
      return confirmations >= (total ? 2 : 25) && result
    })
  }

  if (q.kind === 'supply') {
    const {id,name,codes} = q.partner
    const d = await findForm(doc => all(doc,'#DistributionRegularNoSale_channelCoId').length &&
      all(doc,'input[name="itemCodes"]').length &&
      named(doc,'请输入商品编码和分销商进行查询，此两项为必填项').length)
    const input = one(all(d,'#DistributionRegularNoSale_channelCoId'))
    const products = one(all(d,'input[name="itemCodes"]'))
    const grid = () => all(d,'tr').filter(r => r.cells.length >= 6).map(r => [...r.cells].map(text))
    const data = rows => rows.filter(row => ['是','否'].includes(row[2]))
    requireMatch(!products.value && !input.value && !data(grid()).length)
    await fill(products,codes.join(','))
    // Keep the search input focused until the company is selected.
    input.click()
    input.focus()
    const w = d.defaultView
    Object.getOwnPropertyDescriptor(w.HTMLInputElement.prototype,'value').set.call(input,id)
    input.dispatchEvent(new w.Event('input',{bubbles:true}))
    const options = () => all(d,'.ant-select-item-option')
    await wait(() => options().length && !busy(d))
    await delay(1800)
    const option = one(options())
    const identifiers = [option.getAttribute('data-value'),option.getAttribute('value'),option.title]
      .filter(v => typeof v === 'string' && /^\d+$/.test(v))
    const idMatch = identifiers.length ? identifiers.every(v => v === id)
      : text(option).replace(name,'').trim().replace(/^[（(]|[）)]$/g,'') === id
    requireMatch(input.value === id && idMatch && option.getAttribute('label') === name)
    option.click()
    const selected = () => {
      const selector = input.closest('.ant-select')
      return selector && all(selector,'.ant-select-selection-item').some(e => e.title === name || text(e) === name)
    }
    await wait(selected)
    requireMatch(products.value === codes.join(',') && !data(grid()).length)
    const form = products.closest('form') || d
    one(named(form,'搜索','button')).click()
    const rows = await wait(() => {
      requireMatch(selected() && products.value === codes.join(','))
      if (busy(d)) return false
      const rows = grid()
      return data(rows).length === codes.length && rows
    })
    requireMatch(rows.some(r => r[1] === '商品编码' && r[2] === '是否可售' && r[4] === '分销价'))
    return data(rows).map(r => ({sku:r[1],available:r[2] === '是',price:r[4]}))
  }

  requireMatch(q.kind === 'logs')
  const {start,end,scope,receipt} = q
  const d = await findForm(doc => all(doc,'input[placeholder="回车输入多个"]').length &&
    all(doc,'input[placeholder="操作记录"]').length)
  const fields = () => all(d,'input[type="text"],input:not([type]),textarea,[role="textbox"]')
  const boxes = fields()
  requireMatch(boxes.length === 6 && boxes[2].placeholder === '回车输入多个' && boxes[4].placeholder === '操作记录')
  if (!receipt) {
    await fill(boxes[0],start)
    await fill(boxes[1],end)
    boxes[3].click()
    const option = await wait(() => named(d,'分销付款').length && one(named(d,'分销付款')))
    option.click()
  }
  await fill(boxes[2],scope)
  await fill(boxes[4],receipt)
  const expected = [start,end,scope,'分销付款',receipt,'']
  const check = () => requireMatch(JSON.stringify(fields().map(x => x.value.trim())) === JSON.stringify(expected))
  check()
  const rows = () => all(d,'tr,[role="row"]').filter(r => text(r).includes('供销支付'))
  const previous = new Set(rows())
  one(named(d,'搜索','a,[role="link"]')).click()
  return wait(() => {
    check()
    const hits = rows()
    if (!hits.length || hits.some(r => previous.has(r)) || busy(d)) return false
    const body = d.body.innerText
    if (!new RegExp('操作合计数[：:]\\s*' + hits.length + '(?!\\d)').test(body) ||
        !new RegExp('共\\s*' + hits.length + '\\s*条记录\\s*1/1\\s*页').test(body)) return false
    return hits.map(row => {
      const [,oid,type,note,time] = all(row,'td,[role="cell"]').map(text)
      const m = /^供销支付\s+(\d+(?:\.\d{1,4})?)#d#ext_pay:([a-f0-9]{32})$/i.exec(note)
      requireMatch(type === '分销付款' && m && /^\d+$/.test(oid) && /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/.test(time))
      return {oid,amount:m[1],receipt:m[2],time}
    })
  })
}

const check = ok => { if (!ok) throw Error('聚水潭查询未通过核验') }
function list(values, max, pattern) {
  check(Array.isArray(values) && values.length && values.length <= max &&
    new Set(values).size === values.length && values.every(v => typeof v === 'string' && pattern.test(v)))
}
function dates(start,end,days) {
  check([start,end].every(day => typeof day === 'string' && /^\d{4}-\d\d-\d\d$/.test(day) &&
    Number.isFinite(Date.parse(day)) && new Date(day).toISOString().slice(0,10) === day))
  check(start <= end && Date.parse(end)-Date.parse(start) <= days*86400000)
}
async function open(edge,...path) {
  for (const re of path) await edge.click(await edge.ref(re,re.source.includes('订单运费查询')?'last':undefined))
}

async function report(edge,start,end,tracks) {
  dates(start,end,30)
  if (tracks !== null) list(tracks,300,/^[A-Za-z0-9_-]{2,100}$/)
  await open(edge,/link "[^"]*数据"/,/button "订单运费查询/)
  const standalone = await edge.freight?.()
  if (standalone) {
    for (const [name,value] of [['开始日期',start],['结束日期',end]]) {
      const field = `input[placeholder="${name}"]`
      await edge.click(field)
      await edge.fill(field,value)
      await edge.press(field,'Enter')
    }
  }
  const seen = new Set(), lines = [], requested = new Set(tracks)
  let expected
  for (let page=1;page<=2000;page++) {
    const {total,rows,last} = await edge.act(readScreen,{kind:'report',start,end,tracks,page,standalone,prepared:standalone})
    check(Number.isSafeInteger(total) && total >= 0 && typeof last === 'boolean' && Array.isArray(rows) &&
      (expected === undefined || expected === total) && (!tracks || total <= tracks.length) &&
      (rows.length > 0 || total === 0 && page === 1 && last))
    expected = total
    for (const row of rows) {
      const day = row['发货时间']?.slice(0,10)
      const io = row['出库单号']
      check(day >= start && day <= end && !seen.has(io) &&
        ['出库单号','内部订单号','店铺ID'].every(k => /^\d+$/.test(row[k])) &&
        ['账单运费支出','运费','物流单号'].every(k => typeof row[k] === 'string') &&
        ['币种','账单币种','货币'].every(k => !(k in row) || ['人民币','CNY','RMB'].includes(row[k])))
      if (tracks) check(requested.delete(row['物流单号']))
      seen.add(io)
    }
    if (rows.length) lines.push(JSON.stringify({rows}))
    if (last) {
      check(seen.size === total)
      lines.push(JSON.stringify({total}))
      return lines.join('\n')+'\n'
    }
    check(seen.size < total)
  }
  throw Error('聚水潭报表页数超限')
}

async function supply(edge,batches) {
  check(Array.isArray(batches) && batches.length === 1)
  const {id,name,codes} = batches[0]
  check(typeof id === 'string' && /^[0-9]{1,24}$/.test(id) && typeof name === 'string' && name && name.length <= 256)
  list(codes,8,/^[^,，\x00-\x1f]{1,256}$/)
  await open(edge,/link "[^"]*分销"/,/"分销价格及规则设置"/)
  // Do not switch to an unrelated tab if the distributor site opens elsewhere.
  await edge.ref(/"小站"/)
  await open(edge,/"查询分销商价格及可见"/)
  const items = await edge.act(readScreen,{kind:'supply',partner:{id,name,codes}})
  const wanted = new Set(codes)
  check(Array.isArray(items) && items.length === codes.length &&
    items.every(r => wanted.delete(r.sku) && typeof r.available === 'boolean' &&
      typeof r.price === 'string' && (!r.available || /^\d+(?:\.\d+)?$/.test(r.price))))
  return [{id,items}]
}

async function logs(edge,start,end,ids) {
  dates(start,end,150)
  list(ids,12,/^[1-9]\d{0,15}$/)
  await open(edge,/link "[^"]*报表"/,/"订单操作日志"/)
  async function query(scope,receipt) {
    const hits = await edge.act(readScreen,{kind:'logs',start,end,scope,receipt})
    check(Array.isArray(hits) && hits.length && hits.every(hit =>
      hit.time.slice(0,10) >= start && hit.time.slice(0,10) <= end &&
      (receipt ? hit.receipt === receipt : ids.includes(hit.oid))))
    return hits
  }
  const found = await query(ids.join(','),'')
  check(found.length === ids.length && new Set(found.map(r => r.oid)).size === ids.length)
  const owners = new Map()
  for (const log of found) {
    if (!owners.has(log.receipt)) owners.set(log.receipt,await query('',log.receipt))
    const reverse = owners.get(log.receipt)
    check(reverse.some(r => r.oid === log.oid && r.time === log.time && r.amount === log.amount))
    log.owners = reverse.every(r => r.time === log.time && r.amount === log.amount)
      ? reverse.map(r => r.oid) : []
  }
  return found
}

async function collect(edge,script,args,input) {
  check(Array.isArray(args))
  const read = () => typeof input === 'string' || Buffer.isBuffer(input) ? JSON.parse(input) : input
  if (script === 'supply_prices.cjs' && !args.length) return supply(edge,read())
  const [start,end,...rest] = args
  if (script === 'split_logs.cjs') return logs(edge,start,end,rest)
  check(script === 'report.cjs' && (!rest.length || rest.length === 1 && rest[0] === '--estimates'))
  const tracks = rest.length ? read() : null
  check(!rest.length || Array.isArray(tracks))
  return report(edge,start,end,tracks)
}

module.exports = {collect}
