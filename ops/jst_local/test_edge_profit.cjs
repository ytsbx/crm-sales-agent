'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const os = require('node:os')
const fs = require('node:fs')
const vm = require('node:vm')

// Reproduce the installed, private package. No real browser or network access.
const dir = fs.mkdtempSync(path.join(os.tmpdir(),'edge-profit-test-'))
test.after(()=>fs.rmSync(dir,{recursive:true,force:true}))
for (const name of ['supply_profit.cjs','sales_report.cjs']) {
  fs.copyFileSync(path.join(__dirname,'../jst_paid',name),path.join(dir,name))
}
fs.appendFileSync(path.join(dir,'sales_report.cjs'),'\nmodule.exports={readReport}\n')
fs.copyFileSync(path.join(__dirname,'edge_profit.cjs'),path.join(dir,'edge_profit.cjs'))
const {collect} = require(path.join(dir,'edge_profit.cjs'))
const {readEvidence} = require(path.join(dir,'supply_profit.cjs'))
const {readReport} = require(path.join(dir,'sales_report.cjs'))
const sample = {start:'2026-11-19',end:'2026-11-19',orders:[{oid:'11',tracking:'A11'}]}
const row = {ref:'S22',oid:'11',type:'供销Plus',gross:'0.1234'}

function fake(rows, {stale=false, changed=false, more=false, prior='', empty=false}={}) {
  let now = 1, busy = 0, reads = 0
  const events = []
  const field = (value='')=>({value,getClientRects:()=>[{}]})
  const picker = id=>({closest:()=>({querySelector:()=>({innerText:modes[id]})})})
  const modes = {'#dateFld':'支付时间','#type':'内部单号'}
  const form = {
    '#idType':field(prior),'#type':picker('#type'),'#dateFld':picker('#dateFld'),
    'input[placeholder="开始日期"]':field(sample.start),'input[placeholder="结束日期"]':field(sample.end)
  }
  const makeTable = (n, text)=>({
    ...field(),rows:Array.from({length:n},()=>({cells:Array(40)})),innerText:text,
    querySelector:()=>n ? null : {},closest:()=>({querySelector:()=>now < busy})
  })
  const initial = makeTable(1,'old row')
  let table = initial, open
  const button = {...field(),innerText:'查 询',classList:{contains:()=>false},click(){
    events.push('query')
    busy=now+250
    if (!stale) table=empty ? makeTable(0,'暂无数据') : makeTable(rows.length,'new row')
  }}
  const advanced = {...field(),textContent:'高级筛选',click:()=>{form['#lIds']=field()}}
  const doc = {
    querySelector:selector=>form[selector],
    querySelectorAll(selector) {
      if (selector==='button') return [button]
      if (selector==='a,button,span,div') return [advanced]
      if (selector==='table') return [{},table]
      if (selector.includes('pagination-next')) return more ? [field()] : []
      if (selector==='.ant-select-item-option') {
        const title=open==='#type' ? '线上单号' : '发货时间'
        return [{...field(),title,innerText:title,click:()=>{modes[open]=title}}]
      }
      return form[selector] ? [form[selector]] : []
    }
  }
  const edge = {
    goto:async url=>{assert.equal(url,'https://ss.erp321.com/profit-report/order-profit');events.push('goto')},
    fill:async (selector,value)=>{form[selector].value=value},
    click:async selector=>{open=selector.match(/:has\((#[^)]+)\)/)?.[1]},
    press:async (selector,key)=>events.push([selector,key]),
    async act(fn,arg) {
      if (fn===readEvidence || fn===readReport) {
        reads++
        if (changed) form['#idType'].value='changed'
        if (fn===readReport) assert.equal(arg,!!rows[0]?.review)
        return rows
      }
      const sandbox={arg,document:doc,getComputedStyle:()=>({visibility:'visible'}),
        setTimeout:(resolve,ms)=>{now+=ms; resolve()},Date:{now:()=>now}}
      return vm.runInNewContext('('+fn.toString()+')(arg)',sandbox)
    }
  }
  return {edge,events,modes,form,reads:()=>reads}
}

test('profit flow checks shipment mode and exact tracking, preserving raw figures',async()=>{
  const {edge,events,modes,form} = fake([row])
  const data = await collect(edge,'profit_fetch.cjs',[],JSON.stringify(sample)+'\n')
  assert.deepEqual(data,[row])
  assert.equal(modes['#dateFld'],'发货时间')
  assert.equal(form['#lIds'].value,'A11')
  assert.equal(form['#idType'].value,'')
  assert.equal(events.filter(x=>x==='query').length,1)
})
test('offline exact internal number selects no tracking filter',async()=>{
  const offline = {...row,type:'普通订单'}
  const {edge,form} = fake([offline])
  const byOid={...sample,byOid:true,orders:[{oid:'11',offline:true}]}
  assert.deepEqual(await collect(edge,'supply_profit.cjs',[],byOid),[offline])
  assert.equal(form['#idType'].value,'11')
  assert.ok(!form['#lIds'])
})
test('stale grid even after a spinner, filters changed during read, and stale inputs fail closed',async()=>{
  const stale = fake([row],{stale:true})
  await assert.rejects(collect(stale.edge,'profit_fetch.cjs',[],sample),/超时/)
  assert.equal(stale.reads(),0)
  for (const opt of [{changed:true},{prior:'stale'}]) {
    await assert.rejects(collect(fake([row],opt).edge,'profit_fetch.cjs',[],sample),/filter/)
  }
})
test('no partial evidence on pagination, unexpected orders, duplicate rows or channel conflict',async()=>{
  for (const [rows,opt] of [[[row],{more:true}],[[],{empty:true}],[[{...row,oid:'18'}]],[[row,row]],[[{...row,type:'普通订单'}]]]) {
    assert.deepEqual(await collect(fake(rows,opt).edge,'profit_fetch.cjs',[],sample),[])
  }
})
test('sales reference mode validates every reference and representative',async()=>{
  const raw=['S22','11','1','3','3','0','0']
  for (const profit of [false,true]) {
    const results = [profit ? {review:raw,salesCost:'1.0',grossProfit:'2.0'} : raw]
    const {edge,modes,form}=fake(results)
    assert.deepEqual(await collect(edge,'sales_report.cjs',profit?['--profit','S22']:['S22'],''),results)
    assert.equal(modes['#type'],'线上单号')
    assert.equal(modes['#dateFld'],'支付时间')
    assert.equal(form['#idType'].value,'S22')
  }
  await assert.rejects(collect(fake([raw]).edge,'sales_report.cjs',['S22','S23'],''),/scope/)
  await assert.rejects(collect(fake([raw]).edge,'sales_report.cjs',['S12'],''),/scope/)
})
test('only an exact online number query can preserve a blank date range',async()=>{
  const rows=[['S22','11','1','3','3','0','0']]
  const {edge,form}=fake(rows)
  form['input[placeholder="开始日期"]'].value=''
  await assert.rejects(collect(edge,'sales_report.cjs',['S22'],''),/dates/)
  form['input[placeholder="结束日期"]'].value=''
  assert.deepEqual(await collect(edge,'sales_report.cjs',['S22'],''),rows)
})
test('reject invalid scope before opening the tab',async()=>{
  const {edge,events}=fake([])
  await assert.rejects(collect(edge,'profit_fetch.cjs',[],{...sample,end:'2026-12-31'}),/scope/)
  await assert.rejects(collect(edge,'sales_report.cjs',['S12','S12'],''),/scope/)
  await assert.rejects(collect(edge,'another.cjs',[],sample),/scope/)
  assert.deepEqual(events,[])
})

test('reuse only complete batches and discard a changed filter',async()=>{
  const rows=[row]
  const {edge,events,form}=fake(rows)
  const read=()=>collect(edge,'profit_fetch.cjs',[],{...sample,orders:[{oid:rows[0].oid,tracking:'A'+rows[0].oid}]})
  await read()
  const nextReportAt = edge.nextReportAt
  assert.ok(Number.isFinite(nextReportAt))
  rows[0]={...row,oid:'12'}
  assert.deepEqual(await read(),rows)
  assert.ok(edge.nextReportAt >= nextReportAt + 9990)
  assert.equal(events.filter(x=>x==='goto').length,1)
  assert.equal(form['#lIds'].value,'A12')
  assert.equal(edge.lastProfitFilter,undefined)
  rows[0]={...row,oid:'13'}
  form['#lIds'].value=''
  assert.deepEqual(await read(),rows)
  assert.equal(events.filter(x=>x==='goto').length,2)
  form['#lIds'].value='unexpected'
  rows[0]={...row,oid:'14'}
  await assert.rejects(read(),/filter/)
  assert.equal(events.filter(x=>x==='goto').length,3)
})
