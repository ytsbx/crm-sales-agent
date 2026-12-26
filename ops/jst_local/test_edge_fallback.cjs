'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const {collect,normalize} = require('./edge_fallback.cjs')
const web = 'jst_order_web_browser.cjs'
const supplier = 'jst_supply_browser.cjs'
const evidence = /CRM_ORDER_EVIDENCE_INCOMPLETE/
const labels = '月结（业务用）'
const sequence = n=>Array.from({length:n},(_,i)=>String(i+1))
const scope = [{oid:'42',ref:'S1',marked:false}]
const fields = {
  id:'42', labels, 线上订单号:'S1', 店铺编号:'9', 店铺名称:'测试', 下单时间:'2026-12-11 13:14:15',
  订单状态:'已发货', 订单类型:'普通订单', 是否拆单:'否', 是否合并:'否', 币种:'人民币',
  应付金额:'15.0042', 已付金额:'15.0042', 运费:'4', 商品金额:'11.0042', 商品数量:'2',
  商品编码:'X-1', 商品名称:'测试商品', 商品单价:'5.5021', 商品类型:'普通商品', 是否赠品:'否',
  原组合装商品编码:'', 明细行数:'1', 原始单号:'T1'
}
const supplyFields = {...fields,订单类型:'普通订单,供销Plus',分销商编号:'77',分销商名称:'测试分销商'}

test('reject malformed or unsupported input without touching the page',async()=>{
  const edge={act(){throw Error('unexpected query')}}
  for (const [script,args,input] of [
    [web,['--cost'],{oid_list:['42']}],[web,[],{oid_list:['42'],account:'1'}],
    ['other',[],{}],[supplier,[],{oid_list:['42','42']}],[supplier,[],{oid_list:[42]}],
    [web,[],{oid_list:['42;']}],[web,[],'{'],[web,[],{oid_list:[]}],
    [web,[],{oid_list:sequence(51)}],[supplier,[],{oid_list:sequence(301)}],
    [supplier,[],{oid_list:[...sequence(50),'1']}]
  ]) await assert.rejects(()=>collect(edge,script,args,input), /CRM_INVALID_REQUEST/)
  await assert.rejects(()=>collect(edge,supplier,[],{oid_list:[...sequence(50),'10000000000000001']}),evidence)
})

test('supply reads disjoint pages in order under a single request and never returns partial evidence',async t=>{
  const order = require('./edge_order.cjs')
  const pages = []
  let current, failure
  t.mock.method(order,'collect',async (reader,script,args)=>{
    assert.equal(reader,edge)
    assert.equal(current,undefined)
    const {mode,ids} = order.specification(script,args)
    assert.equal(mode,'--special-labels')
    current=ids
    pages.push(ids)
    return ids.map(oid=>({oid,ref:'S'+oid,marked:false}))
  })
  const edge={async act(fn,{ids}) {
    assert.equal(fn.name,'visibleRows')
    assert.deepEqual(ids,current)
    current=undefined
    const rows=ids.map(id=>({...supplyFields,id,线上订单号:'S'+id}))
    if (failure && pages.length===2) failure(rows)
    return rows
  }}
  for (const n of [51,300]) {
    pages.length=0
    const ids=sequence(n)
    const result=await collect(edge,supplier,[],{oid_list:ids})
    assert.equal(result.matched,n)
    assert.equal(result.requested,n)
    assert.deepEqual(result.items.map(r=>r.oid),ids)
    assert.deepEqual(pages.flat(),ids)
    assert.equal(pages.length,Math.ceil(n/50))
  }
  for (const [problem,reason] of [[rows=>rows.pop(),evidence],[rows=>{rows[0].id='1'},evidence],
      [rows=>{rows[0].已付金额='0'},evidence],[()=>{throw Error('CRM_INTERVENTION')},/CRM_INTERVENTION/]]) {
    failure=problem
    pages.length=0
    await assert.rejects(()=>collect(edge,supplier,[],{oid_list:sequence(101)}),reason)
    assert.equal(pages.length,2)
  }
})

test('missing or ambiguous evidence defers the whole group',()=>{
  for (const field of Object.keys(fields)) {
    const row = {...fields}
    delete row[field]
    assert.throws(()=>normalize([row],scope,['42'],false), evidence,field)
  }
  for (const changed of [
    {币种:'USD'},{是否合并:'是'},{是否拆单:'是'},{订单类型:'补发订单'},{商品类型:'组合装'},
    {商品数量:'1'},{是否赠品:'是'},{商品名称:'模糊…'},{明细行数:'2'},{原组合装商品编码:'SKU'},
    {订单状态:'待付款'},{下单时间:'2025-02-29 00:00:00'},{店铺编号:'不详'},{labels:'特殊单'},
    {线上订单号:'S2'},{已付金额:'15.0040'},{商品单价:'5.5020'},{运费:'-1'}
  ]) assert.throws(()=>normalize([{...fields,...changed}],scope,['42'],false), evidence)
  for (const marked of [true,null,undefined])
    assert.throws(()=>normalize([fields],[{...scope[0],marked}],['42'],false),evidence)
  assert.throws(()=>normalize([fields,fields],[...scope,{...scope[0],oid:'43'}],['42','43'],false),evidence)
  assert.throws(()=>normalize([fields],scope,['42'],true),evidence)
  assert.throws(()=>normalize([{...supplyFields,分销商编号:''}],scope,['42'],true),evidence)
})

// Simulate a completed grid query. The subsequent evidence reader runs without
// its parent process's globals and sees only the rendered cells in an iframe.
function fixture(data,{omit,partial,clipped}={}) {
  const actions=[]
  const panel = {body:{innerText:'总共 1 页 1 条记录'},defaultView:{getComputedStyle:()=>({visibility:'visible'})}}
  const node = (innerText='',extra={})=>({ownerDocument:panel,innerText,getClientRects:()=>[{}],...extra})
  const root = {querySelectorAll:key=>key==='iframe'?[node('',{contentDocument:panel})]:[]}
  const columns = Object.keys(data)
  const headers = columns.map((key,i)=>node(key,{classList:['_jt_cell_head_col'+i]}))
  const row = node('',{querySelectorAll:key=>{
    if (key==='._jt_cell_o_id .o_id') return [node(data.id)]
    if (key==='._jt_cell_labels') return [node(data.labels)]
    const name = columns[Number(key.match(/^\._jt_cell_col(\d+)$/)?.[1])]
    return name ? [node(data[name],{scrollWidth:100,clientWidth:name===clipped?80:100})] : []
  }})
  const grid = node('',{querySelectorAll:key=>key==='._jt_row'?[row]:[]})
  panel.querySelectorAll = key=>key==='#_jt_body'?[grid]:key==='input#o_id'?[node('',{value:'42'})]
    :key.includes('_jt_cell_head_')?headers.filter(h=>h.innerText!==omit):[]
  return {actions,async act(fn,arg) {
    actions.push(arg.step || fn.name)
    if (arg.step==='state') return {ready:true}
    if (arg.step==='submit') return {ok:true}
    if (arg.step==='read') return {rows:partial?[]:[{id:'42',ref:'S1',tags:labels}]}
    assert.equal(fn.name,'visibleRows')
    return vm.runInNewContext('('+fn.toString()+')(arg)',{document:root,arg})
  }}
}

test('both server payloads preserve original decimals and identifiers, no workbook', async()=>{
  const ordinary = fixture(fields), supply = fixture(supplyFields)
  const input = JSON.stringify({oid_list:['42']})
  const [a,b] = await Promise.all([collect(ordinary,web,[],input),collect(supply,supplier,[],input)])
  assert.equal(a.items[0].o_id,'42')
  assert.equal(a.items[0].items[0].raw_so_id,'T1')
  assert.equal(a.items[0].items[0].price,'5.5021')
  assert.equal(b.items[0].oid,'42')
  assert.equal(b.items[0].channelCoId,'77')
  assert.equal(b.items[0].paidAmount,'15.0042')
  assert.equal(b.items[0].disInnerOrderGoodsViewList[0].totalPrice,'11.0042')
  for (const edge of [ordinary,supply]) assert.deepEqual(edge.actions,['state','submit','read','visibleRows'])
})

test('missing headers, truncated cells and partial results never become empty successful reads',async()=>{
  await Promise.all([{omit:'店铺编号'},{omit:'商品单价'},{clipped:'商品编码'},{partial:true}].map(options=>
    assert.rejects(()=>collect(fixture(fields,options),web,[],{oid_list:['42']}),evidence)))
})

test('never conceal human intervention or login loss',async()=>{
  for (const message of ['CRM_INTERVENTION','CRM_LOGIN_REQUIRED','CRM_COMPANY_MISMATCH'])
    await assert.rejects(()=>collect({act(){throw Error(message)}},web,[],{oid_list:['42']}),{message})
})

test('supplier snapshot preserves explicit flags, rejects conflicting identities and strips private fields',()=>{
  const {supplySnapshot}=require('./edge_fallback.cjs')
  const item={itemCode:'K',itemCount:1,price:0,totalPrice:0,isGift:false,skuType:'combine',secret:1}
  const row={oid:42,soId:'3',rawSoId:'4',orderTime:'2026-12-01',shopId:9,isSplit:true,isMerge:false,
    orderStatus:'Sent',orderType:'补发订单,供销Plus',topDrpCoIdFrom:55,phone:'secret',disInnerOrderGoodsViewList:[item]}
  const run=(rows)=>supplySnapshot(rows,['42','43'])
  const r=run([row,{...row,oid:43,isSplit:undefined}])
  assert.equal(r.matched,1)
  assert.equal(r.items[0].isSplit,true)
  assert.equal(r.items[0].disInnerOrderGoodsViewList[0].price,0)
  assert.ok(!JSON.stringify(r).includes('secret'))
  for(const bad of [[],[row,row],[{...row,oid:47}],[{...row,currency:'USD'}],[{...row,isMerge:null}],
      [{...row,disInnerOrderGoodsViewList:[]}],[{...row,disInnerOrderGoodsViewList:[{...item,isGift:null}]}]])
    assert.throws(()=>run(bad),evidence)
})
