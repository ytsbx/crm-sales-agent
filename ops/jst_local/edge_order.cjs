'use strict'
// Edge worker for the read-only order views. No access to browser storage or requests.
// The parent owns the dedicated work tab, download destination and session lifecycle.
const MODES = {
  'outbound_cost.cjs': ['cost', 50],
  'pending_scope.cjs': ['pending', 20],
  'refund_scope.cjs': ['refund', 6],
  'export.cjs': ['export', 50]
}
const FLAGS = new Set(['--pricing','--cost','--special-labels','--split-references','--split-parents','--check-only'])
const SCOPE = ['内部订单号筛选值不一致','未找到：指定订单的结果数','未找到：对应的可见内部订单号','订单范围未核实']

function specification(script, args, input) {
  if (!Object.hasOwn(MODES, script) || !Array.isArray(args) ||
      (input && !(Buffer.isBuffer(input) && !input.length))) throw Error('CRM_INVALID_REQUEST')
  let [mode, limit] = MODES[script]
  const ids = args.slice()
  if (mode === 'export' && FLAGS.has(ids[0])) mode = ids.shift()
  if (mode === 'pending' && ids[0] === '--sent-split') mode = ids.shift()
  if (mode === 'refund' && ids[0] === '--supply-cases') {mode=ids.shift();limit=14}
  if (mode === '--split-parents' || mode === '--split-references') limit = 12
  if (mode==='refund' && ids[0]==='--sent-partner') {
    const [flag,partner,name,...orders]=ids
    if (!/^[1-9]\d{0,15}$/.test(partner) || typeof name!=='string' || !/^[一-龥A-Za-z0-9（）()·-]{2,80}$/.test(name)
        || !orders.length || orders.length>10 || !orders.every(v=>/^[1-9]\d{0,15}$/.test(v))
        || new Set(orders).size!==orders.length) throw Error('CRM_INVALID_REQUEST')
    return {mode:flag,ids:ids.slice(1)}
  }
  const pattern = mode === '--split-parents' ? /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
    : mode === 'cost' ? /^[1-9]\d{0,17}$/ : /^[1-9]\d{0,15}$/
  if (!ids.length || ids.length > limit || new Set(ids).size !== ids.length ||
      ids.some(id => typeof id !== 'string' || !pattern.test(id))) throw Error('CRM_INVALID_REQUEST')
  return {mode, ids}
}

function results(mode, ids, rows) {
  const keys = rows.map(r => r.id)
  const parent = mode === '--split-parents'
  const partial = mode === 'pending' || mode === '--sent-split' || mode === 'refund'
  if (keys.length > ids.length || new Set(keys).size !== keys.length ||
      rows.some(r => parent ? !/^[1-9]\d{0,15}$/.test(r.id) || r.split : !ids.includes(r.id))) {
    throw Error('订单范围未核实')
  }
  if (parent) return {ids: keys}
  if (!partial && keys.length !== ids.length) {
    if (mode === '--pricing' && keys.length) throw Error('CRM_SCOPE_PARTIAL:' + keys.join(','))
    throw Error('未找到：指定订单的结果数')
  }
  if (mode === 'cost') {
    if (rows.some(r => !r.header || !r.formula)) throw Error('订单范围未核实')
    return rows.map(r => [r.id, r.formula])
  }
  if (mode === '--pricing') {
    const estimates = {}
    for (const r of rows) {
      if (r.matches.length === 1) estimates[r.id] = r.matches[0]
    }
    return {estimates}
  }
  if (mode === '--split-references') {
    return rows.filter(r => r.split && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(r.original || ''))
      .map(r => ({oid:r.id, original:r.original}))
  }
  if (mode === '--special-labels') {
    return rows.map(({id, ref, tags}) => {
      if (tags == null || ref == null) throw Error('订单标签范围不一致')
      const marked = !tags || /^(?:-|—|加载中|\.\.\.)$/.test(tags) ? null
        : tags.split(/[,，、;；|\s]+/).includes('特殊单') ? true : tags.includes('特殊单') ? null : false
      return {oid:id, ref, marked}
    })
  }
  if (mode === 'pending' || mode === '--sent-split') {
    if (!rows.every(r => /供销(?:Plus|\+)?/i.test(r.type))) throw Error('订单范围未核实')
    return keys
  }
  if (mode === 'refund') {
    return rows.filter(r => r.type === r.id + '已退款' && r.tags?.includes('月结（业务用）') &&
      r.status === '已发货' && /^[0-9]+-[0-9]+$/.test(r.ref) && r.amount && r.paid)
      .map(({id,ref,amount,paid}) => ({id,ref,refunded:true,sent:true,monthly:true,amount,paid}))
  }
  return {}
}

// Executed inside the current tab. The search form and the grid can be in different
// frames. Enumerate only visible same-origin documents and prefer no result to ambiguity.
async function orders({step, mode, ids, expected, template, native}) {
  const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
  const visible = el => el && el.getClientRects().length && el.ownerDocument.defaultView.getComputedStyle(el).visibility !== 'hidden'
  const all = (root, css) => [...root.querySelectorAll(css)].filter(visible)
  const text = el => el.innerText.trim()
  const docs = [document]
  for (const doc of docs) {
    for (const frame of all(doc, 'iframe')) {
      const d = frame.contentDocument
      if (d?.body && !docs.includes(d)) docs.push(d)
    }
  }
  const find = css => docs.flatMap(doc => all(doc, css))
  const unique = (els, reason) => {
    if (els.length !== 1) throw Error(reason)
    return els[0]
  }
  const labels = (els, label) => els.filter(e => text(e) === label)
  const has = pattern => docs.some(d => pattern.test(d.body.innerText))
  if (has(/账号密码登录|扫码登录/)) return {error:'CRM_LOGIN_REQUIRED'}
  if (has(/授权验证/)) return {error:'要求短信验证，暂停自动导出'}
  if (has(/相同的条件不要频繁导出/)) return {error:'同条件导出冷却中'}
  const filters = find('input#o_id,input[aria-label="内部订单号"],input[placeholder="内部订单号"]')
  if (step === 'state') return {ready:filters.length === 1, menu:has(/(?:^|\s)订单操作(?:$|\s)/)}
  if (step === 'failure') return {error:'服务器未按时收到文件'}
  const parent = mode === '--split-parents'
  const split = mode === '--sent-split'
  const pending = mode === 'pending' || split
  let phase='form'
  const fail = message => {throw Error(message)}
  try {
    if (!filters.length) return {wait:true,debug:'no-filter'}
    const main = unique(filters, '内部订单号筛选值不一致')
    const form = main.ownerDocument
    const filter = parent ? unique(all(form,'input#so_id'), '原单号精确组合查询入口不明确') : main
    const required = split ? ['非合并订单','拆分订单','已发货'] : ['非合并订单','非拆分订单','发货中(打单拣货)','已发货']
    const forbidden = split ? ['合并订单','非拆分订单','发货中(打单拣货)','待付款','已付款待审核','已客审待财审']
      : ['合并订单','拆分订单','待付款','已付款待审核','已客审待财审']
    function checkbox(name) {
      const label = unique(all(form, 'label').filter(e =>
        text(e).replace(/\s+/g,'').replace(/\d+$/,'') === name), '筛选条件无效')
      const field = label.control || form.getElementById(label.htmlFor)
      if (!field || field.type !== 'checkbox' || field.disabled) fail('筛选条件无效')
      return {field, label}
    }
    function verify() {
      if (!visible(filter) || filter.value.trim() !== ids.join(',')) fail('内部订单号筛选值不一致')
      if (parent && (main.value.trim() || !form.querySelector('#status_split')?.checked ||
          all(form,'#so_id_match_btn.on').length !== 1)) fail('原单号或被拆分筛选条件发生变化')
      if (pending && (required.some(name => !checkbox(name).field.checked) ||
          forbidden.some(name => checkbox(name).field.checked))) fail('筛选条件无效')
    }
    const grid = () => unique(find('#_jt_body'),'订单范围未核实')
    const cells = table => all(table,'._jt_row ._jt_cell_o_id .o_id')
    if (step === 'submit') {
      if (!find('#_jt_body').length) return {wait:true}
      if (parent) {
        const label = unique(all(form,'label[for="status_split"]'),'筛选条件无效')
        if (!form.querySelector('#status_split')?.checked) label.click()
      }
      if (pending) for (const name of required) {
        const {field, label} = checkbox(name)
        if (!field.checked) label.click()
      }
      filter.focus()
      filter.value = ids.join(',')
      for (const event of ['input','change']) filter.dispatchEvent(new form.defaultView.Event(event,{bubbles:true}))
      verify()
      for (const el of cells(grid())) el.dataset.crmPreviousOrder = text(el)
      unique(labels(all(form,'.btn_search'),'组合查询'),'未找到订单查询').click()
      return {ok:true}
    }
    verify()
    const table = grid()
    const owner = table.ownerDocument
    function count() {
      const totals = [...owner.body.innerText.matchAll(/总共\s*1\s*页\s*(\d+)\s*条记录/g)]
      return totals.length === 1 ? Number(totals[0][1]) : null
    }
    const total = count()
    if (total === null || total > ids.length || (!total && cells(table).length)) return {wait:true,debug:['count',total,docs.length,find('#template_dom').length]}
    const found = cells(table)
    // The modal can obscure the grid. IDs were checked in full before clicking
    // export. Keep checking the form, result count and any unobscured cells.
    if (total && ((!found.length && step!=='template') || found.some(el => el.dataset.crmPreviousOrder === text(el) ||
        (!parent && !ids.includes(text(el)))))) return {wait:true,debug:['cells',found.length]}
    if (expected && (total !== expected.length || found.some(el => !expected.includes(text(el)))))
      fail('订单范围未核实')
    if (step === 'read') {
      // The order grid recycles nodes. Correlate horizontally scrolled columns by
      // stable row index, verify the original IDs again, then continue down the page.
      const rows = new Map()
      const at = async (x, y) => {
        phase='scroll'
        if (x !== table.scrollLeft || y !== table.scrollTop) {
          const previousTop = table.scrollTop
          table.scrollLeft = x
          table.scrollTop = y
          // Edge may defer scroll events in a background window. The grid
          // recycles rows only after that event, even when scrollTop changes.
          if (table.scrollTop !== previousTop) table.dispatchEvent(new owner.defaultView.Event('scroll'))
          await pause(mode==='--split-references'?600:350)
        }
        verify()
        if (count() !== total || !visible(table)) fail('订单范围未核实')
      }
      const left = () => cells(table).map(el => {
        const row = el.closest('._jt_row')
        if (el.dataset.crmPreviousOrder === text(el)) fail('订单范围未核实')
        return {id:text(el), index:row.getAttribute('index'),
          split:!!row.querySelector('._jt_cell_o_id [title="拆分单"]'),
          type:text(el.closest('._jt_cell_o_id')).replace(/\s/g,'')}
      })
      const wanted = mode === '--split-references' ? ['pre_so_id']
        : mode === 'refund' ? ['labels','so_id','pay_amount','paid_amount','status']
        : mode === '--special-labels' ? ['labels','so_id'] : mode === 'cost' ? ['orderProfit'] : []
      await at(0, 0)
      for (let pass=0; rows.size < total && pass<=total; ++pass) {
        phase='start-row'
        const before = left()
        if (!before.length || new Set(before.map(r=>r.id)).size !== before.length ||
            before.some(r => !/^[1-9]\d{0,17}$/.test(r.id) || (!parent && !ids.includes(r.id))))
          fail('订单范围未核实')
        const y = table.scrollTop
        const items = before.map(r => ({...r, matches:[]}))
        const read = () => {
          phase='read-cells'
          const current = all(table,'._jt_row')
          for (const item of items) {
            const row = unique(current.filter(r => r.getAttribute('index') === item.index), '订单范围未核实')
            for (const key of wanted) {
              const cell = row.querySelector('._jt_cell_' + key)
              if (!visible(cell)) continue
              if (item[key] !== undefined && item[key] !== text(cell)) fail('订单范围未核实')
              item[key] = text(cell)
            }
            if (mode === '--pricing') {
              item.matches = all(row,'._jt_cell')
                .filter(c=>/^-?[\d.]+\([\d.]+-[\d.]+-[\d.]+\)$/.test(text(c)))
                .map(c=>({field:c.className,formula:text(c)}))
            }
          }
        }
        if (wanted.length || mode === '--pricing') {
          if (items.some(r => !/^\d+$/.test(r.index || ''))) fail('订单范围未核实')
          read()
          // When the original ID is hidden, the checked split export is faster
          // and safer than scanning every horizontal viewport of every page.
          const scan = mode !== '--split-references' || owner.querySelector('._jt_cell_head_pre_so_id')
          if (scan && items.some(item => wanted.some(k => item[k] === undefined))) {
            const width = table.clientWidth
            const limit = table.scrollWidth - width
            if (!width || limit <= 0) fail('订单范围未核实')
            // User profiles can reorder columns. Scan every viewport instead
            // of assuming the original reference is on the far right.
            const stride = Math.max(1,Math.floor(width*0.80))
            for (let x = Math.min(stride,limit); x<=limit; x = Math.min(limit,x+stride)) {
              await at(x, y)
              if (table.scrollTop !== y) fail('订单范围未核实')
              read()
              if (x === limit ||
                  items.every(item => wanted.every(k => item[k] !== undefined))) break
            }
            await at(0, y)
            phase='cross-check'
            if (table.scrollTop !== y || JSON.stringify(left()) !== JSON.stringify(before)) fail('订单范围未核实')
          }
        }
        for (const item of items) {
          phase='missing-column'
          if (mode !== '--split-references' && wanted.some(k=>item[k] === undefined)) fail('订单范围未核实')
          phase='repeated-row'
          const old = rows.get(item.id)
          if (old && JSON.stringify(old)!==JSON.stringify(item)) fail('订单范围未核实')
          rows.set(item.id, item)
        }
        if (rows.size >= total) break
        await at(0, y + Math.max(1, Math.floor(table.clientHeight * .8)))
        if (table.scrollTop === y) break
      }
      await at(0, 0)
      phase='total'
      if (rows.size !== total) fail('订单范围未核实')
      const header = owner.querySelector('._jt_cell_head_orderProfit')
      const result = [...rows.values()].map(r => {
        const base = {id:r.id,split:r.split}
        if (mode === 'cost') return {...base,formula:r.orderProfit,header:!!header?.title.includes('应付金额-商品总成本-运费支出')}
        if (mode === '--pricing') return {...base,matches:r.matches}
        if (mode === '--special-labels') return {...base,ref:r.so_id,tags:r.labels}
        if (mode === '--split-references') return {...base,original:r.pre_so_id}
        if (mode === 'refund') return {...base,ref:r.so_id,tags:r.labels,status:r.status,
          amount:r.pay_amount.split('\n')[0],paid:r.paid_amount,type:r.type}
        if (pending) return {...base,type:r.type}
        return base
      })
      return {rows:result}
    }
    if (!expected?.length) fail('订单范围未核实')
    const leaf = (regex, where = docs) => {
      const nodes = where.flatMap(doc => all(doc,'a,button,li,span,div,p,label,td'))
        .filter(n => !n.closest('._jt_row') && n.childElementCount < 15 && regex.test(text(n)))
      return nodes.filter(n => !nodes.some(child => child !== n && n.contains(child)))
    }
    if (step === 'export') {
      const entry = unique(labels(find('span#ExportOrder._jt_tool'),'导出订单'),'未找到：导出已筛订单')
      entry.click()
      if (native) return {ok:true}
      for (let i=0;i<25;i++) {
        await pause(180)
        // The export menu is in a transient iframe. Resolve its document again.
        const live=[document]
        for(const d of live) for(const f of all(d,'iframe')) {
          if(f.contentDocument?.body && !live.includes(f.contentDocument)) live.push(f.contentDocument)
        }
        const choice=leaf(/^导出所有符合条件的订单/, live)
        if(!choice.length) continue
        verify()
        unique(choice, '未找到：导出已筛订单').click()
        return {ok:true}
      }
      fail('未找到：导出已筛订单')
    }
    if (step === 'template') {
      const boxes = find('#template_dom')
      if (!boxes.length || !has(/正在操作导出订单/)) return {wait:true,debug:[boxes.length,has(/正在操作导出订单/), docs.length,find('._dialog_toolbar .tool_blue').length,has(/导出所有符合条件/)]}
      if(boxes.length!==1) return {error:'导出模板或确认按钮不唯一',debug:['boxes',boxes.length]}
      const box = boxes[0]
      const win = box.ownerDocument
      if (box.value !== template) {
        if (!find('input[name="_cbb_template_dom"]').length && !find('._cbb_item').length) {
          const W=win.defaultView
          for (const ev of ['mouseover','mousedown','focus','mouseup','click']) {
            if (ev==='focus') box.focus()
            else box.dispatchEvent(new W.MouseEvent(ev,{bubbles:true,cancelable:true,view:W,buttons:ev==='mousedown'?1:0}))
          }
        }
        for(let i=0;i<12&&!find('._cbb_item').length;i++) await pause(160)
        const options = find('._cbb_item').filter(e => e.querySelector('input[name="_cbb_template_dom"]'))
        const targets = options.filter(e => e.querySelector('label') && text(e.querySelector('label')) === template)
        if(targets.length!==1) return {error:'导出模板或确认按钮不唯一',debug:['choices',options.length,targets.length,find('._cbb_item').length,box.tagName,box.className,box.parentElement.className,box.value?.length,win.querySelectorAll('._cbb_item').length,options.map(e=>e.querySelector('label')?.innerText.match(/CRM[\u4e00-\u9fff]{1,10}/)?.[0]).filter(Boolean)]}
        const active=targets[0]
        const checked = el => el.querySelector('input[name="_cbb_template_dom"]').checked
        if (!checked(active)) active.querySelector('label').click()
        for (const el of options) if (el !== active && checked(el)) el.querySelector('label').click()
        if (options.some(el=>checked(el)!==(el===active))) return {error:'导出模板或确认按钮不唯一',debug:['checks',options.length]}
        unique(leaf(/正在操作导出订单/, [win]),'未找到：导出确认说明').click()
        await pause(300)
      }
      verify()
      if (box.value !== template || count() !== expected.length ||
          labels(all(win,'._dialog_toolbar .tool_blue'),'确定').length !== 1) return {error:'导出模板或确认按钮不唯一',debug:['selection',box.value===template,count(),expected.length,labels(all(win,'._dialog_toolbar .tool_blue'),'确定').length]}
      return {ok:true}
    }
    fail('CRM_INVALID_REQUEST')
  } catch (err) {
    const allowed = ['订单范围未核实','内部订单号筛选值不一致','未找到：导出已筛订单','未找到：导出确认说明',
      '导出模板或确认按钮不唯一','筛选条件无效','未找到订单查询','原单号或被拆分筛选条件发生变化',
      '原单号精确组合查询入口不明确']
    return {error:allowed.includes(err.message) ? err.message : 'CRM_ORDER_DOM_FAILED',debug:phase}
  }
}

async function collect(edge, script, args, input = '') {
  const {mode,ids} = specification(script,args,input)
  if (mode==='--sent-partner') return sentPartner(edge,ids)
  if (mode==='--supply-cases') return supplyCases(edge,ids)
  const delay = ms => new Promise(resolve => setTimeout(resolve,ms))
  const act = async (step, part=ids, extra={}) => {
    const end = Date.now()+ 32000
    let reread = false
    do {
      const value = await edge.act(orders, {step,mode,ids:part,...extra})
      // A badge may finish rendering while the same row crosses two viewports.
      // Discard the whole read. Never repeat a search, export click or download.
      if (step === 'read' && !reread && value?.error === '订单范围未核实' && value.debug === 'repeated-row') {
        reread = true
        await delay(400)
        continue
      }
      if (value?.error) throw Error(value.error)
      if (!value?.wait) return value
      await delay(350)
    } while (Date.now()<end)
    throw Error(step === 'read' ? '未找到：指定订单的结果数' : '未找到订单查询')
  }
  let state
  try {
    state = await act('state')
  } catch (error) {
    // Only this initial observation is safe to repeat. sync() checks the work
    // tab, URL and control state. Never replay menu clicks, searches or exports.
    if (error.message !== 'CRM_EDGE_ACTION_FAILED' || typeof edge.sync !== 'function') throw error
    await delay(900)
    const view = edge.sync()
    if (view.activity?.some(a => a.source === 'human')) throw Error('CRM_INTERVENTION')
    edge.next = view
    state = await act('state')
  }
  if (!state.ready) {
    if (!state.menu) await edge.click(await edge.ref(/link "订单"/))
    await edge.click(await edge.ref(/button "订单" \[ctx: 订单设置\]/,'last'))
    await edge.ref(/textbox "内部订单号"/)
  }
  const query = async part => {
    if (!(await act('submit',part)).ok) throw Error('未找到订单查询')
    await delay(mode === '--split-parents' ? 4500 : 750)
    const {rows} = await act('read',part)
    const value=results(mode,part,rows)
    if(mode==='--split-references' && rows.some(r=>r.split && !r.original)) {
      return {value:{split:rows.filter(r=>r.split).map(r=>r.id)},expected:rows.map(r=>r.id),rows}
    }
    return {value,expected:rows.map(r=>r.id)}
  }
  if (mode === 'cost') {
    const values = []
    try {
      for (let i=0;i<ids.length;i+=6) values.push(...(await query(ids.slice(i,i+6))).value)
    } catch (err) {
      if (SCOPE.includes(err.message)) err.code = 42
      throw err
    }
    return values
  }
  const {value,expected,rows} = await query(ids)
  if (Array.isArray(value) || !expected.length) return value
  const template = mode === '--split-references' ? 'CRM拆单核对' : mode === '--cost' ? 'CRM成本核对' :
    mode === '--pricing' ? 'CRM分销核价' : 'CRM供销金额核对'
  for (const step of ['export','template']) {
    const native=typeof edge.click==='function'
    const result = await act(step,ids,{expected,template,native})
    if (!result.ok) throw Error('未找到：导出确认说明')
    if(step==='export' && native) {
      await edge.click(await edge.ref(/@e\d+ (?:button|link|menuitem) "导出所有符合条件的订单(?:[（(]\d+条[)）])?"/))
      await delay(1300)
    }
  }
  if (mode === '--check-only') return 'EXACT_EXPORT_SCOPE_VERIFIED'
  // This is the sole action that submits an export. Never replay an uncertain click.
  const ref = await edge.ref(/button "确定"/)
  let target
  try {
    target = await edge.download(ref)
  } catch (err) {
    if (/aborted|cooperat|interrupt|intervention|login_required|company_mismatch/i.test(String(err.message))) throw err
    await act('failure')
    throw Error('服务器未按时收到文件')
  }
  if (typeof target !== 'string' || !target.startsWith('/')) throw Error('导出文件名异常')
  if (mode==='--split-references') return readSplit(target,ids,value.split,rows)
  return mode === '--pricing' || mode === '--split-parents' ? {target,...value} : target
}

function readSplit(target,ids,split,rows) {
  const fs=require('node:fs'),path=require('node:path')
  if (path.dirname(target)!==path.join(__dirname,'exports') || !/^订单_[0-9]+\.xlsx$/.test(path.basename(target)))
    throw Error('CRM_EXPORT_FAILED')
  const fd=fs.openSync(target,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW)
  try {
    const info=fs.fstatSync(fd)
    if (!info.isFile() || info.uid!==process.getuid() || info.nlink!==1 || info.size>12*1024*1024)
      throw Error('CRM_EXPORT_FAILED')
    const input=Buffer.concat([Buffer.from(JSON.stringify({ids,split})+'\n'),fs.readFileSync(fd)])
    const raw=require('node:child_process').execFileSync('/usr/bin/python3',
      ['-I','-B',path.join(__dirname,'split_sheet.py')],{input,timeout:6000,maxBuffer:65536})
    const refs=JSON.parse(raw)
    if(!Array.isArray(refs)||new Set(refs.map(x=>x.oid)).size!==refs.length||
       refs.some(x=>!split.includes(x.oid)||!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(x.original))||
       rows.some(r=>r.split && r.original && refs.find(x=>x.oid===r.id)?.original!==r.original))
      throw Error('CRM_INVALID_SPLIT_SHEET')
    return refs
  } finally {
    fs.closeSync(fd)
    fs.unlinkSync(target)
  }
}

module.exports = {collect, specification, results}

// Return only positive, scoped after-sale observations. A missing row cannot clear a hold.
async function supplyCases(edge,ids) {
  edge.step='cases.orders'
  await edge.click(await edge.ref(/link "订单"/))
  edge.step='cases.menu'
  await edge.click(await edge.ref(/button "售后\(退货退款\)"/,'last'))
  edge.step='cases.search'
  const field=/textbox "内部单号".*回车批量搜索/
  await edge.fill(await edge.ref(field),ids.join(','))
  edge.step='cases.submit'
  await edge.press(await edge.ref(field),'Enter')
  return edge.act(async function supplyReview(ids) {
    const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms))
    const columns=['售后单号','内部订单号','售后分类','状态','商品实退数量','实退金额']
    let previous, reason='CRM_CASE_FRAME'
    const seen=new Map()
    for(let i=0;i<40;i++){
      await wait(400)
      const frame=document.querySelector('iframe[id="iframe-47"],iframe[name="iframe-47"]')
      if(!frame?.getClientRects().length) continue
      const d=frame.contentDocument,grid=d?.querySelector('#_jt')
      const header=d?.querySelector('#_jt_row_head_list')
      if(!grid||!header) continue
      reason='CRM_CASE_HEADER'
      const names=[...header.children].map(x=>x.innerText.trim())
      const idx=columns.map(key=>names.indexOf(key))
      if(idx.some(k=>k<0||names.lastIndexOf(names[k])!==k)) continue
      // A short single-page result may have no footer. In that case require
      // exactly one distinct positive match for every requested order.
      const count=grid.innerText.match(/共\s*(\d+)条\s*(\d+)\s*\/\s*(\d+)页/)
      const rows=[...grid.querySelectorAll('._jt_row')].filter(r=>r.getClientRects().length&&r.querySelector('.event_delegation_o_id'))
      reason='CRM_CASE_COUNT'
      if(!rows.length || (count && (count[2]!=='1'||count[3]!=='1'))) continue
      reason='CRM_CASE_RANGE'
      const part=rows.map(r=>idx.map(k=>{
        const cell=r.children[k]
        const value=cell?.querySelector?.('select')?.selectedOptions[0]?.innerText || cell?.innerText
        return value?.trim().split('复')[0].trim()
      }))
      if(part.some(([c,o])=>!ids.includes(o)||!/^[1-9]\d+$/.test(c))) continue
      if(new Set(part.map(row=>row[0])).size!==rows.length) return {error:'CRM_CASE_REPEAT'}
      for(const row of part){
        if(seen.has(row[0]) && JSON.stringify(seen.get(row[0]))!==JSON.stringify(row))
          return {error:'CRM_CASE_CHANGED'}
        seen.set(row[0],row)
      }
      if(seen.size!==(count?Number(count[1]):ids.length)){
        reason='CRM_CASE_INCOMPLETE'
        rows.at(-1).scrollIntoView?.({block:'start'})
        continue
      }
      const result=[...seen.values()]
      if(!count && new Set(result.map(row=>row[1])).size!==ids.length) return {error:'CRM_CASE_INCOMPLETE'}
      const signature=JSON.stringify(result)
      if(previous===signature) return result
      previous=signature
    }
    return {error:reason}
  },ids).then(value=>{
    if(value?.error) throw Error(value.error)
    return value
  })
}

function partnerRows(text, partner, name, ids, selected) {
  const lines=text.split('\n').map(s=>s.trim())
  if (selected?.id!==partner || selected?.name!==name ||
      !lines.some(l=>l.includes('button "ellipsis" [ctx: '+name+']') ||
                     l.includes('button "ellipsis" [ctx: '+partner+' '+name+']')) ||
      !lines.some(l=>l.includes('textbox "订单号"') && l.endsWith('="'+ids.join(',')+'"')) ||
      !lines.includes('listitem "共'+ids.length+'条"')) return null
  const blocks=[]
  for (const line of lines) {
    const id=line.match(/^cell "(\d+) 供销\+"$/)
    if (id) blocks.push({id:id[1],lines:[]})
    else if (blocks.length && line.startsWith('cell "')) blocks.at(-1).lines.push(line)
  }
  if (blocks.length!==ids.length || new Set(blocks.map(b=>b.id)).size!==ids.length) return null
  const out=[]
  for (const b of blocks) {
    const amounts=b.lines.map(l=>l.match(/^cell "(\d+(?:\.\d{1,4})?) ellipsis \(含运费.*查看资金记录"$/)).filter(Boolean)
    if (!ids.includes(b.id) || amounts.length!==1 ||
        b.lines.filter(l=>l.startsWith('cell "'+name+' 业务员：')).length!==1) return null
    const numbers=b.lines.map(l=>l.match(/^cell "([1-9]\d{3,30})"$/)?.[1]).filter(Boolean)
    out.push([b.id,partner,name,amounts[0][1],numbers])
  }
  return out
}
module.exports.partnerRows=partnerRows

async function sentPartner(edge,[partner,name,...ids]) {
  const wait=ms=>new Promise(r=>setTimeout(r,ms))
  edge.step='partner.open'
  await edge.click(await edge.ref(/link "分销"/,'last'))
  await edge.click(await edge.ref(/button "供销订单"/,'last'))
  await wait(4000)
  await edge.useSupplyTab()
  edge.step='partner.filter'
  await edge.click(await edge.ref(/button "已发货"/,'last'))
  await wait(900)
  await edge.fill(await edge.ref(/textbox "订单号"/),ids.join(','))
  const box=/combobox "Supplier manage query channel co ids"/
  await edge.click(await edge.ref(box))
  await edge.fill(await edge.ref(box),name.slice(0,6))
  await wait(1500)
  await edge.click(await edge.ref(new RegExp('button "'+name.replace(/[()]/g,'\\$&')+'"'),'last'))
  await wait(350)
  const selected=await edge.act(()=>{
    const ids=[...document.querySelectorAll('[id^="supplierManageQuery_channelCoIds_list_"][role="option"][aria-selected="true"]')]
    const labels=[...document.querySelectorAll('.ant-select-item-option[aria-selected="true"]')].filter(x=>x.getClientRects().length)
    if(ids.length!==1 || labels.length!==1 || !labels[0].title || labels[0].title!==labels[0].innerText) return null
    return {id:ids[0].innerText,name:labels[0].title}
  })
  if(selected?.id!==partner || selected?.name!==name) throw Error('CRM_PARTNER_ID')
  edge.step='partner.submit'
  await edge.click(await edge.ref(/button "搜 索"/))
  await wait(1800)
  for(let i=0;i<4;i++) {
    const rows=edge.page ? await edge.act(visiblePartners,{partner,name,ids}) :
      partnerRows(edge.sync().observation.text,partner,name,ids,selected)
    if(rows) return rows
    await wait(700)
  }
  throw Error('CRM_PARTNER_SCOPE')
}

// A headless reader reads the filtered table directly, without a visible
// browser session or the accessibility text of the employee's desktop.
function visiblePartners({partner,name,ids}) {
  const visible=el=>el.getClientRects().length && getComputedStyle(el).visibility!=='hidden'
  const all=(el,sel)=>[...el.querySelectorAll(sel)].filter(visible)
  const box=all(document,'input[placeholder="订单号"]')
  const selected=all(document,'#supplierManageQuery_channelCoIds')[0]?.closest('.ant-select')
  if(box.length!==1 || box[0].value!==ids.join(',') || !selected ||
     !all(selected,'.ant-select-selection-item').some(e=>e.innerText.trim()===name || e.title===name) ||
     !all(document,'li').some(e=>e.innerText.replace(/\s/g,'')==='共'+ids.length+'条')) return null
  const rows=[]
  for(const row of all(document,'tr')){
    const fields=all(row,'td').map(x=>x.innerText.replace(/\s+/g,' ').trim())
    const oid=ids.find(id=>fields.some(x=>x.replace(/\s/g,'')===id+'供销+'))
    if(!oid) continue
    const amounts=fields.filter(x=>x.includes('查看资金记录')&&x.includes('含运费'))
    const value=amounts[0]?.match(/^(\d+(?:\.\d{1,4})?)(?=\s|[(（])/)
    if(!value || amounts.length!==1 || !fields.some(x=>x.startsWith(name+' 业务员：'))) return null
    rows.push([oid,partner,name,value[1],fields.filter(x=>/^[1-9]\d{3,30}$/.test(x))])
  }
  return rows.length===ids.length && new Set(rows.map(r=>r[0])).size===ids.length?rows:null
}
module.exports.visiblePartners=visiblePartners
