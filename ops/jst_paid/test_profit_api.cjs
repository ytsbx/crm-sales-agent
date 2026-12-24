'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const {EventEmitter} = require('node:events')
const {makeReader, columns, reportRows, URL_LIST} = require('./profit_api.cjs')

const first = {start:'2026-11-01', end:'2026-11-20', orders:[{oid:'11',tracking:'AA11'}]}
const next = {start:'2026-12-01', end:'2026-12-21', orders:[
  {oid:'22',tracking:'BB22'}, {oid:'33',tracking:'CC33', offline:true}
]}
const request = () => ({page:{currentPage:1,pageSize:25}, data:{condition:{
  type:'oid',dateFld:'send_date',isCrossBorder:false,ruleId:7,
  beginDate:first.start,endDate:first.end,lIds:'AA11',
  combineDate:['2026-10-31T16:00:00.000Z','2026-11-19T16:00:00.000Z']
}}})

function fixture(batch) {
  const fldHeads = Object.values(columns).map(([id,titleGroup,title]) =>
    ({fld:'c_'+(900000+id),titleGroup,title,pointLen:2}))
  const dataList = batch.orders.map(({oid,offline}) => ({
    ...Object.fromEntries(fldHeads.map(h=>[h.fld,0])),
    c_900903:oid,c_900902:'R'+oid,c_900966:offline?'普通订单':'普通订单,供销Plus',
    c_900099:47,c_900299:31.5,c_900301:15.5,c_900930:2,c_900935:3
  }))
  return {code:0,page:{currentPage:1,pages:1,count:dataList.length},data:{fldHeads,dataList}}
}

test('returns both channels, distinct refund columns and explicit zero amounts', () => {
  const rows = reportRows(fixture(next),next.orders)
  assert.deepEqual(rows.map(r=>r.oid),['22','33'])
  const {netSales,salesCost,gross,preRefund,postRefund,adjustment} = rows[0]
  assert.deepEqual([netSales,salesCost,gross,preRefund,postRefund,adjustment],
    ['47.00','31.50','15.50','2.00','3.00','0.00'])
})

test('incomplete pages, ambiguous fields, wrong identities and uncertain amounts cannot be used', () => {
  for (const change of [
    b=>delete b.page, b=>b.page.pages++, b=>b.page.currentPage++, b=>b.page.count--,
    b=>b.data.dataList.pop(), b=>b.data.dataList[1].c_900903='22',
    b=>b.data.dataList[0].c_900966='普通订单',
    b=>b.data.fldHeads.push(b.data.fldHeads[0]), b=>b.data.fldHeads.pop(),
    b=>b.data.fldHeads.find(h=>h.fld==='c_900930').titleGroup='发货后退款',
    b=>b.data.fldHeads.find(h=>h.fld==='c_900299').pointLen=3,
    ...[undefined,null,'',false,'31.50',31.501,Infinity,NaN,1e13].map(v=>b=>b.data.dataList[0].c_900299=v)
  ]) {
    const body = fixture(next)
    change(body)
    assert.equal(reportRows(body,next.orders),null,String(change))
  }
})

function harness({capture=()=>{}, status=200, reply=()=>fixture(next), failWeb}={}) {
  const calls = {web:0, posts:[], disposed:0, logs:[]}
  const context = {request:{async post(url, options) {
    calls.posts.push({url,...options})
    return {status:()=>status, json:async()=>reply(), dispose:async()=>calls.disposed++}
  }}}
  const read = makeReader(async (page,batch) => {
    calls.web++
    if (calls.web===2 && failWeb) throw failWeb
    const payload = request()
    if (batch === next) Object.assign(payload.data.condition,{
      beginDate:next.start,endDate:next.end,lIds:'BB22,CC33',
      combineDate:['2026-11-30T16:00:00.000Z','2026-12-20T16:00:00.000Z']})
    const body = fixture(batch)
    const rows = reportRows(body,batch.orders)
    const event = {url:()=>URL_LIST,status:()=>200,json:async()=>body,
      request:()=>({method:()=>'POST',postDataJSON:()=>payload})}
    capture({payload,body,rows,event,page})
    page.emit('response',event)
    return rows
  },s=>calls.logs.push(s))
  async function run(batch, ctx=context) {
    const page = Object.assign(new EventEmitter(),{context:()=>ctx})
    try { return await read(page,batch) }
    finally { assert.equal(page.listenerCount('response'),0) }
  }
  return {calls,run,context}
}

test('matching first page permits request on a fresh page in same context with new filters', async () => {
  const {calls,run} = harness()
  await run(first)
  assert.equal(calls.posts.length,0)
  assert.deepEqual(await run(next),reportRows(fixture(next),next.orders))
  assert.equal(calls.web,1)
  assert.equal(calls.disposed,1)
  const expected = request()
  Object.assign(expected.data.condition,{beginDate:next.start,endDate:next.end,lIds:'BB22,CC33',
    combineDate:['2026-11-30T16:00:00.000Z','2026-12-20T16:00:00.000Z']})
  assert.deepEqual(calls.posts,[{url:URL_LIST,data:expected,timeout:30000,maxRedirects:0}])
  assert.doesNotMatch(calls.logs.join(' '),/AA11|BB22|CC33|ruleId/)
})

test('calibration fails closed for stale filters, mismatches or duplicate responses', async () => {
  for (const capture of [
    ({payload})=>payload.data.condition.lIds='STALE',
    ({payload})=>payload.data.condition.dateFld='pay_date',
    ({payload})=>payload.data.condition.combineDate.reverse(),
    ({payload})=>payload.data.condition.isCrossBorder=true,
    ({payload})=>payload.page.pageSize=50,
    ({body})=>body.page.pages++,
    ({body})=>body.data.dataList[0].c_900903='99',
    ({body})=>body.data.dataList[0].c_900301=0,
    ({rows})=>rows[0].ref='other',
    ({rows})=>rows[0].adjustment=null,
    ({rows})=>rows[0].adjustment='  ',
    ({page,event})=>page.emit('response',event)
  ]) {
    const {calls,run} = harness({capture})
    assert.deepEqual(await run(first),[],String(capture))
    await run(next)
    assert.equal(calls.posts.length,0,String(capture))
    assert.equal(calls.web,2)
  }
})

test('new browser context must independently calibrate', async () => {
  const {calls,run,context} = harness()
  await run(first)
  const other = {...context}
  await run(first,other)
  assert.equal(calls.posts.length,0)
  await run(next,other)
  assert.equal(calls.posts.length,1)
  await run(first)
  assert.equal(calls.web,3)
})

test('authorization failures, rate limits, redirects and business errors stop without web retry', async () => {
  for (const status of [401,403,429,302,307,200]) {
    const {calls,run} = harness({status,reply:()=>({code:1})})
    await run(first)
    await assert.rejects(run(next),/session paused/)
    assert.equal(calls.web,1)
    assert.equal(calls.disposed,1)
  }
})

test('fallback retains independently checked web rows when API data cannot be used', async () => {
  for (const options of [
    {status:503},{reply:()=>{throw Error('json')}},
    {reply:()=>fixture(first)},
    {reply:()=>{const b=fixture(next); b.data.dataList[1].c_900299=0.001; return b}}
  ]) {
    const {calls,run} = harness(options)
    await run(first)
    assert.deepEqual(await run(next),reportRows(fixture(next),next.orders))
    assert.equal(calls.web,2)
    assert.equal(calls.disposed,1)
  }
})

test('a complete page with fewer matches calibrates the next batch without filling missing rows', async () => {
  const partial = {...first,orders:[...first.orders,{oid:'44',tracking:'DD44'}]}
  const {calls,run} = harness({capture:({payload,rows,body})=>{
    payload.data.condition.lIds='AA11,DD44'
    rows.pop()
    body.data.dataList.pop()
    body.page.count=1
  }})
  assert.deepEqual((await run(partial)).map(r=>r.oid),['11'])
  const result = await run(next)
  assert.equal(calls.posts.length,1)
  assert.equal(result.length,2)
})

test('a foreign row or extra page cannot qualify a partial match', async () => {
  for(const mutate of [body=>body.page.pages++,body=>body.data.dataList[0].c_900903='77']){
    const {calls,run} = harness({capture:({payload,rows,body})=>{
      payload.data.condition.lIds='AA11,DD44'
      rows.pop()
      body.data.dataList.pop()
      body.page.count=1
      mutate(body)
    }})
    await run({...first,orders:[...first.orders,{oid:'44',tracking:'DD44'}]})
    await run(next)
    assert.equal(calls.posts.length,0)
  }
})

test('only a finished report can ignore another panel spinner', () => {
  const {reportState} = require('./supply_profit.cjs')
  const table = {rows:[{cells:Array(12)}],closest:()=>({querySelector:()=>true}),
    innerText:'暂无数据',querySelector:()=>true}
  global.document={querySelectorAll:()=>[{},table],querySelector:()=>true}
  try {
    assert.equal(reportState(),false)
    table.closest=()=>({querySelector:()=>null})
    assert.equal(reportState(),'ready')
    table.rows=[]
    assert.equal(reportState(),false)
    document.querySelector=()=>null
    assert.equal(reportState(),'empty')
  } finally { delete global.document }
})

test('confirmed multiple-order count mismatch plus web timeout splits without losing calibrated session', async () => {
  let n = 0
  const failWeb = Object.assign(Error('timeout'),{name:'TimeoutError'})
  const {calls,run} = harness({reply:()=> ++n === 1 ? fixture({...next,orders:next.orders.slice(0,1)}) : fixture(next),failWeb})
  await run(first)
  assert.deepEqual(await run(next),[])
  assert.equal((await run(next)).length,2)
  assert.equal(calls.posts.length,2)
  assert.equal(calls.web,2)
})

test('transport, single order or unknown response still pauses if web fails', async () => {
  const failWeb = Object.assign(Error('timeout'),{name:'TimeoutError'})
  for (const [options,batch] of [[{status:503},next],[{reply:()=>({code:0})},next],
      [{reply:()=>fixture(first)},next],[{reply:()=>fixture(next)},first]]) {
    const {run} = harness({...options,failWeb})
    await run(first)
    await assert.rejects(run(batch),/timeout/)
  }
})

test('render timeout after a scoped response splits partial results and stops on rate limit', async () => {
  for (const status of [200,429]) {
    const read = makeReader(async page => {
      const payload = request()
      Object.assign(payload.data.condition, require('./profit_api.cjs').filters(next))
      page.emit('response',{url:()=>URL_LIST,status:()=>status,
        request:()=>({method:()=>'POST',postDataJSON:()=>payload}),
        json:async()=>fixture({...next,orders:next.orders.slice(0,1)})})
      throw Object.assign(Error('timeout'),{name:'TimeoutError'})
    })
    const page = Object.assign(new EventEmitter(),{context:()=>({})})
    if (status === 429) await assert.rejects(read(page,next),/session paused/)
    else assert.deepEqual(await read(page,next),[])
  }
})

test('refund subsidy requires the total and both matching stage headers', () => {
  const body = fixture(first)
  const row = body.data.dataList[0]
  Object.assign(row, {c_900012:27.36, c_900930:0, c_900935:25.72})
  assert.equal(reportRows(body,first.orders),null)
  for (const [fld,titleGroup,title,value] of [
    ['c_1','退款合计','其中：退平台补贴',1.64],
    ['c_2','发货前退款','退平台补贴',0],
    ['c_3','发货后退款','退平台补贴',1.64]]) {
    body.data.fldHeads.push({fld,titleGroup,title})
    row[fld]=value
  }
  const [r]=reportRows(body,first.orders)
  assert.deepEqual([r.refundSubsidy,r.preRefundSubsidy,r.postRefundSubsidy],['1.64','0.00','1.64'])
  row.c_3=1.644
  assert.equal(reportRows(body,first.orders),null)
})

test('keeps signed other income separate from manual income', () => {
  const body=fixture(first)
  body.data.fldHeads.push({fld:'c_912345',titleGroup:'订单利润',title:'其中:其他调整收入'})
  const row=body.data.dataList[0]
  row.c_900019=19
  for (const value of [19,-19]) {
    row.c_912345=value
    const [result]=reportRows(body,first.orders)
    assert.equal(result.otherIncome,value.toFixed(2))
    assert.equal(result.adjustment,'19.00')
  }
})
