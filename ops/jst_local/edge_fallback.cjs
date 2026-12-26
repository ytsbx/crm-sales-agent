'use strict'
// Only the public order table is available in this adapter. In particular the
// server treats an omitted split flag as confirmed false and missing items as
// empty, so incomplete rows cannot be sent as successful snapshots.
const order = require('./edge_order.cjs')
const INCOMPLETE = 'CRM_ORDER_EVIDENCE_INCOMPLETE'
const common = ['线上订单号','店铺编号','店铺名称','下单时间','订单状态','订单类型',
  '是否拆单','是否合并','币种','应付金额','已付金额','运费','商品编码','商品名称',
  '商品数量','商品单价','商品金额','商品类型','是否赠品','原组合装商品编码','明细行数','原始单号']
const distributors = ['分销商编号','分销商名称']

// Called in the work tab after a non-exporting scope check. Do not use image
// captions or a mixed buyer/shop cell as a substitute for a shop identifier.
function visibleRows({ids,fields}) {
  const visible = node => node?.getClientRects().length &&
    node.ownerDocument.defaultView.getComputedStyle(node).visibility === 'visible'
  const all = (root,css) => [...root.querySelectorAll(css)].filter(visible)
  const docs = [document]
  for (const doc of docs) for (const frame of all(doc,'iframe')) {
    const child = frame.contentDocument
    if (child?.body && !docs.includes(child)) docs.push(child)
  }
  const text = el=>el.innerText.trim()
  const grids = docs.flatMap(d=>all(d,'#_jt_body'))
  const boxes = docs.flatMap(d=>all(d,'input#o_id'))
  if (grids.length!==1 || boxes.length!==1 || boxes[0].value.trim()!==ids.join(',')) return null
  const grid = grids[0]
  const owner = grid.ownerDocument
  const pages = [...owner.body.innerText.matchAll(/总共\s*1\s*页\s*(\d+)\s*条记录/g)]
  if (pages.length!==1 || Number(pages[0][1])!==ids.length) return null
  const headers = all(owner,'[class*="_jt_cell_head_"]')
  const columns = []
  for (const name of fields) {
    const match = headers.filter(el=>text(el)===name)
    if (match.length!==1) return null
    const codes = [...match[0].classList].filter(c=>/^_jt_cell_head_[A-Za-z0-9_]+$/.test(c))
    if (codes.length!==1) return null
    columns.push([name,'.'+codes[0].replace('_head_', '_')])
  }
  const rows = all(grid,'._jt_row')
  if (rows.length!==ids.length) return null
  const output = []
  for (const row of rows) {
    const key = all(row,'._jt_cell_o_id .o_id')
    const labels = all(row,'._jt_cell_labels')
    if (key.length!==1 || !ids.includes(text(key[0])) || labels.length!==1 ||
        all(row,'._jt_cell_o_id [title="拆分单"],._jt_cell_o_id [title="合并单"]').length) return null
    const result = {id:text(key[0]), labels:text(labels[0])}
    for (const [field,css] of columns) {
      const matches = all(row,css)
      if (matches.length!==1 || matches[0].scrollWidth>matches[0].clientWidth+1 ||
          matches[0].scrollHeight>matches[0].clientHeight+1) return null
      result[field] = text(matches[0])
    }
    output.push(result)
  }
  return output
}

function check(ok) {
  if (!ok) throw Error(INCOMPLETE)
}

function normalize(rows, scope, ids, supply) {
  check(Array.isArray(rows) && rows.length===ids.length && Array.isArray(scope) && scope.length===ids.length)
  const expected = new Set(ids)
  const ref = x=>typeof x==='string' && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/.test(x)
  const positive = x=>typeof x==='string' && /^[1-9][0-9]{0,18}$/.test(x) && BigInt(x)<2n**63n
  const plain = x=>typeof x==='string' && x && x.length<=300 && !/[\n\r…]|\.\.\.|加载中|^\s*[-—]+\s*$/.test(x)
  const amount = x => {
    check(typeof x==='string' && /^[0-9]{1,14}(?:\.[0-9]{1,6})?$/.test(x))
    const [whole,part=''] = x.split('.')
    return BigInt(whole+part.padEnd(6,'0'))
  }
  const items = rows.map(row=>{
    check(row && expected.delete(row.id))
    const hits = scope.filter(s=>s.oid===row.id && s.ref===row.线上订单号 && s.marked===false)
    check(hits.length===1 && ref(row.线上订单号) && ref(row.原始单号))
    check(positive(row.店铺编号) && plain(row.店铺名称) && plain(row.labels) &&
      !row.labels.includes('特殊单') && row.订单状态==='已发货' && row.是否拆单==='否' &&
      row.是否合并==='否' && ['CNY','RMB','人民币'].includes(row.币种))
    check(row.订单类型===(supply?'普通订单,供销Plus':'普通订单'))
    check(/^20\d\d-\d\d-\d\d \d\d:\d\d:\d\d$/.test(row.下单时间))
    const iso = row.下单时间.replace(' ','T')+'.000Z'
    check(Number.isFinite(Date.parse(iso)) && new Date(iso).toISOString()===iso)
    if (supply) check(positive(row.分销商编号) && plain(row.分销商名称))
    // Single ordinary item only. Never back-calculate SKU prices, shipping or
    // a quantity from the order total. Preserve the site's original precision.
    check(row.明细行数==='1' && row.是否赠品==='否' && row.商品类型==='普通商品' &&
      row.原组合装商品编码==='' && plain(row.商品编码) && plain(row.商品名称) && positive(row.商品数量))
    const due = amount(row.应付金额)
    check(due>0n && due===amount(row.已付金额) && due===amount(row.运费)+amount(row.商品金额) &&
      BigInt(row.商品数量)*amount(row.商品单价)===amount(row.商品金额))
    if (supply) return {
      oid:row.id, soId:row.线上订单号, rawSoId:row.原始单号, shopId:row.店铺编号, shopName:row.店铺名称,
      orderStatus:'Sent', orderTime:row.下单时间, orderType:row.订单类型, currency:'CNY',
      payAmount:row.应付金额, paidAmount:row.已付金额, freight:row.运费, labels:row.labels,
      isSplit:false, isMerge:false, channelCoId:row.分销商编号, channelName:row.分销商名称,
      disInnerOrderGoodsViewList:[{itemCode:row.商品编码,itemName:row.商品名称,itemCount:row.商品数量,
        price:row.商品单价,totalPrice:row.商品金额,isGift:false,skuType:'normal'}]
    }
    return {
      o_id:row.id, so_id:row.线上订单号, shop_id:row.店铺编号, shop_name:row.店铺名称,
      src_status:'Sent', order_date:row.下单时间, type:row.订单类型, currency:'CNY',
      pay_amount:row.应付金额, paid_amount:row.已付金额, freight:row.运费, labels:row.labels,
      is_split:false, is_merge:false, items:[{sku_id:row.商品编码,name:row.商品名称,qty:row.商品数量,
        price:row.商品单价,amount:row.商品金额,is_gift:false,sku_type:'normal',raw_so_id:row.原始单号}]
    }
  })
  return {ok:true,items,requested:ids.length,matched:items.length}
}

// Supply results are read in the existing verified company session. Never send
// the full supplier response (addresses, contacts, etc.) over the bridge.
function supplySnapshot(rows, ids) {
  const wanted = new Set(ids)
  const keep = (src, keys) => Object.fromEntries(keys.split(' ').filter(k=>src[k]!=null).map(k=>[k,src[k]]))
  check(Array.isArray(rows))
  const items = []
  for (const row of rows) {
    check(row && wanted.delete(String(row.oid)))
    check(['','CNY','RMB'].includes(String(row.currency??'').trim().toUpperCase()))
    const goods = row.disInnerOrderGoodsViewList
    if (typeof row.isSplit!=='boolean' || typeof row.isMerge!=='boolean' ||
        row.orderStatus!=='Sent' || !String(row.orderType).includes('供销Plus') ||
        !row.rawSoId || !row.soId || !row.shopId || !row.orderTime ||
        !(row.topDrpCoIdFrom || row.channelCoId) || !Array.isArray(goods) || !goods.length ||
        goods.some(g=>!g?.itemCode || !g.itemCount || !g.skuType || typeof g.isGift!=='boolean' ||
          (g.price==null && g.drpPrice==null) || g.totalPrice==null)) continue
    const result = keep(row,'oid soId rawSoId shopId shopName orderTime orderStatus orderType labels currency payAmount freight freeAmount shopFreeAmount platformFreeAmount paidAmount payTime buyerId topDrpCoIdFrom channelCoId channelName isSplit isMerge wmsCoId')
    result.disInnerOrderGoodsViewList=goods.map(g=>keep(g,'oiId itemCode itemName itemCount price drpPrice totalPrice isGift skuType'))
    items.push(result)
  }
  if (!items.length) throw Error(INCOMPLETE)
  return {ok:true,items,requested:ids.length,matched:items.length}
}

async function collect(edge,script,args,input) {
  const supply = script==='jst_supply_browser.cjs'
  let ids
  try {
    if ((!supply && script!=='jst_order_web_browser.cjs') || !Array.isArray(args) || args.length)
      throw Error()
    const data = typeof input==='string' || Buffer.isBuffer(input) ? JSON.parse(input) : input
    ids = data.oid_list
    if (Object.keys(data).length!==1 || !Array.isArray(ids) || !ids.length || ids.length>(supply?300:50) ||
        ids.some(id=>typeof id!=='string' || !/^[1-9][0-9]{0,18}$/.test(id) || BigInt(id)>=2n**63n) ||
        new Set(ids).size!==ids.length) throw Error()
  } catch { throw Error('CRM_INVALID_REQUEST') }
  check(ids.every(id=>id.length<=16))
  if (supply && edge.context) {
    const {readSupply} = require('./jst_supply_browser.cjs')
    try {
      return supplySnapshot(await readSupply(edge.context,ids),ids)
    } catch (err) {
      if (err.exitCode===21) throw Error('CRM_LOGIN_REQUIRED')
      throw Error(INCOMPLETE)
    }
  }
  // The supply reader can request 300 IDs, the order grid accepts 50 at a time.
  // Keep one worker deadline and release no partial results if any page fails.
  const fields = supply ? common.concat(distributors) : common
  const items = []
  for (let start=0; start<ids.length; start+=50) {
    const part = ids.slice(start,start+50)
    let scope
    try {
      scope = await order.collect(edge,'export.cjs',['--special-labels', ...part],'')
    } catch (err) {
      if (['订单标签范围不一致','订单范围未核实','未找到：指定订单的结果数'].includes(err.message))
        throw Error(INCOMPLETE)
      throw err
    }
    const rows = await edge.act(visibleRows,{ids:part,fields})
    items.push(...normalize(rows,scope,part,supply).items)
  }
  return {ok:true,items,requested:ids.length,matched:items.length}
}

module.exports = {collect, normalize, supplySnapshot}
