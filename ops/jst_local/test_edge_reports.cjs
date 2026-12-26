'use strict'

const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const {collect} = require('./edge_reports.cjs')

// No browser, external account, file or server. Evaluate the serialized function
// in a fresh context on every call, sharing only the fixture's visible controls.
const named = 'button,a,span,div,label,li,[role="button"]'
const dates = ['2026-10-01','2026-10-31']
function fixture() {
  const dom = {}, field = class { get value(){return this.v || ''} set value(v){this.v=v} }
  const d = {
    querySelectorAll:css => dom[css] || [],
    defaultView:{
      getComputedStyle:() => ({visibility:'visible'}), HTMLInputElement:field, HTMLTextAreaElement:field,
      Event:class {},KeyboardEvent:class {}
    }
  }
  function el(innerText='', extra={}) {
    return Object.assign(new field(),{
      innerText, ownerDocument:d, querySelectorAll:() => [], getClientRects:() => [{}], contains:() => false,
      getAttribute:() => null, click(){},focus(){},blur(){},dispatchEvent(){},closest:() => null
    },extra)
  }
  d.body = el()
  const calls = []
  const edge = {
    async ref(re){ assert.ok(re instanceof RegExp); return '@e1' },
    async click(ref){ assert.equal(ref,'@e1') },
    async act(fn,q){
      calls.push(q)
      const value = await vm.runInNewContext('('+fn+')(q)',{document:d,q,setTimeout:f=>f()})
      return JSON.parse(JSON.stringify(value))
    }
  }
  return {d,dom,el,calls,edge}
}

const row = {'发货时间':'2026-10-16 10:20:12','物流单号':'A1','内部订单号':'21','出库单号':'11',
  '账单运费支出':'1.2345 已采用 修改运费','运费':'1.2345','店铺ID':'7','系统运费支出':'3.0000','币种':'CNY'}
const row2 = {...row,'出库单号':'12','物流单号':'A2'}
function freight(pages,{stale=false,change=false,art='',extra=false}={}) {
  const {dom,d,el,edge} = fixture()
  dom.iframe = [el('',{contentDocument:d,getAttribute:()=>'iframe-DinDanYunFeiChaXun'})]
  const start = el(), end = el()
  dom['input[placeholder="开始日期"]'] = [start]
  dom['input[placeholder="结束日期"]'] = [end]
  let checked = false
  const toggle = el('',{getAttribute:()=>String(checked),click:()=>{checked=!checked}})
  const tracks = el('请输入物流单号',{click(){
    let open=true
    const confirm=el('确认',{click(){open=false}})
    dom.textarea=[el('',{tagName:'TEXTAREA',getClientRects:()=>open?[{}]:[],
      parentElement:el('',{querySelectorAll:()=>[confirm]})})]
  }})
  dom[named] = [el('订单发货时间'),tracks,el('只看有账单',{querySelectorAll:()=>[toggle]})]
  function page(i) {
    const {total,rows} = pages[i]
    if (change) start.value = '2026-10-15'
    const count = el('共'+total+'条')
    dom['.ant-pagination-total-text'] = [count]
    if (!stale) dom['.ant-pagination-total-text,tbody tr,.ant-empty'] = [count]
    dom['.ant-pagination-item-active'] = [el(String(i+1))]
    dom['.ant-pagination-next'] = [el('',{getAttribute:()=>String(i+1===pages.length),click:()=>page(i+1)})]
    if (!rows.length && !art) dom['.ant-empty,.ant-table-placeholder'] = [el('暂无数据')]
    const headers = Object.keys(rows[0] || row)
    const tr = rows.map(r=>el('row',{cells:headers.map(k=>el(r[k]))}))
    const placeholder=el(art)
    if(art) tr.push(el(art,{cells:[placeholder],contains:e=>e===placeholder}))
    if(extra) tr.push(el('未加载完整',{cells:[]}))
    dom.table = [el('',{querySelectorAll:css=>css.startsWith('thead') ? headers.map(h=>el(h)) : []}),
                 el('',{querySelectorAll:css=>css==='tbody tr' ? tr :
                   css==='tbody .art-empty-wrapper' && art ? [placeholder] : []})]
  }
  dom.button = [el('搜 索',{click:()=>page(0)})]
  return edge
}

test('art empty state must be fresh, scoped, stable and the sole body row',async()=>{
  const pages=[{total:0,rows:[]}]
  const art='暂无数据'
  assert.equal(await collect(freight(pages,{art}),'report.cjs',dates,''),'{"total":0}\n')
  for(const fault of [{art,stale:true},{art,change:true},{art,extra:true},{art:'加载失败'}])
    await assert.rejects(collect(freight(pages,fault),'report.cjs',dates,''))
})
test('bill accepts split header/body and verified pages, preserving decimal strings and terminal total',async()=>{
  const pages = [{rows:[row],total:2},{rows:[row2],total:2}]
  const result = await collect(freight(pages),'report.cjs',dates,'')
  assert.deepEqual(result.trim().split('\n').map(s=>JSON.parse(s)),[{rows:[row]},{rows:[row2]},{total:2}])
})
test('a verified empty query is distinguished from a stale zero or changed filter',async()=>{
  const pages=[{total:0,rows:[]}]
  assert.equal(await collect(freight(pages),'report.cjs',dates,''),'{"total":0}\n')
  for (const fault of [{stale:true},{change:true}])
    await assert.rejects(collect(freight(pages,fault),'report.cjs',dates,''))
})
test('reject duplicates, truncation, changed totals, foreign currencies and wrong shipping dates',async()=>{
  for (const pages of [
    [{rows:[row],total:2},{rows:[row],total:2}], [{rows:[row],total:2}],
    [{rows:[row],total:2},{rows:[row2],total:3}],
    [{rows:[{...row,'币种':'USD'}],total:1}], [{rows:[{...row,'发货时间':'2026-11-01'}],total:1}]
  ]) await assert.rejects(collect(freight(pages),'report.cjs',dates,''))
})
test('estimates are bounded to requested tracking numbers',async()=>{
  const args = [...dates,'--estimates']
  const first = [{rows:[row],total:1}]
  const answer = await collect(freight(first),'report.cjs',args,Buffer.from('["A1"]'))
  assert.deepEqual(JSON.parse(answer.split('\n')[0]).rows,[row])
  await assert.rejects(collect(freight(first),'report.cjs',args,['A2']))
  await assert.rejects(collect(freight([{rows:[row,{...row2,'物流单号':'A1'}],total:2}]),'report.cjs',args,['A1','A2']))
})

const partner = {id:'123',name:'测试商',codes:['sku-a','sku-b']}
function prices({id='123',name=partner.name,sku='sku-b',price='11.0001',stale=false}={}) {
  const {dom,el,edge} = fixture()
  dom[named] = [el('请输入商品编码和分销商进行查询，此两项为必填项')]
  const selection = []
  dom['#DistributionRegularNoSale_channelCoId'] = [el('',{closest:()=>el('',{querySelectorAll:()=>selection})})]
  dom['input[name="itemCodes"]'] = [el()]
  dom['.ant-select-item-option'] = [el(name,{getAttribute:k=>({label:name,'data-value':id}[k]),
    click:()=>selection.push(el(name))})]
  const tr = (code,status,value)=>el('',{cells:['',code,status,'',value,''].map(v=>el(v))})
  const show = ()=>{dom.tr=[tr('商品编码','是否可售','分销价'),tr('sku-a','是',price),tr(sku,'否','-')]}
  if (stale) show()
  dom.button = [el('搜 索',{click:show})]
  return edge
}
test('supply checks exact partner id/name, available status and SKU scope',async()=>{
  const result = await collect(prices(),'supply_prices.cjs',[],JSON.stringify([partner]))
  assert.deepEqual(result,[{id:'123',items:[{sku:'sku-a',available:true,price:'11.0001'},
    {sku:'sku-b',available:false,price:'-'}]}])
  for (const bad of [{id:'333'},{name:'同名分店'},{sku:'sku-a'},{price:'$14'},{stale:true}])
    await assert.rejects(collect(prices(bad),'supply_prices.cjs',[],[partner]))
})

const receipt = 'f'.repeat(32)
function ledger({shared=false,stale=false,partial=false,wrong=false}={}) {
  const {dom,d,el,edge,calls} = fixture()
  const boxes = Array.from({length:6},()=>el())
  for (const [i,name] of [[2,'回车输入多个'],[4,'操作记录']]) {
    boxes[i].placeholder=name
    dom['input[placeholder="'+name+'"]']=[boxes[i]]
  }
  dom['input[type="text"],input:not([type]),textarea,[role="textbox"]']=boxes
  dom[named]=[el('分销付款',{click(){boxes[3].value='分销付款'}})]
  const key = 'tr,[role="row"]'
  dom['a,[role="link"]']=[el('搜索',{click(){
    if (stale && dom[key]) return
    const reverse = !!boxes[4].value
    const ids = reverse && shared ? ['91','92'] : ['91']
    const ref = reverse && wrong ? 'b'.repeat(32) : receipt
    dom[key] = ids.map(id=>el('供销支付',{querySelectorAll:()=>[
      '',id,'分销付款','供销支付 19.1234#d#ext_pay:'+ref,'2026-10-12 09:45:00'].map(v=>el(v))}))
    d.body.innerText = '操作合计数：'+ids.length+' 共'+ids.length+'条记录 1/'+(partial ? 2 : 1)+'页'
  }})]
  return {edge,calls}
}
test('reverse payment check clears the order filter and preserves shared ownership',async()=>{
  const {edge,calls} = ledger({shared:true})
  const logs = await collect(edge,'split_logs.cjs',[...dates,'91'],'')
  assert.deepEqual(logs,[{oid:'91',receipt,amount:'19.1234',time:'2026-10-12 09:45:00',owners:['91','92']}])
  assert.deepEqual(calls.map(q=>[q.scope,q.receipt]),[['91',''],['',receipt]])
})
test('stale, incomplete and unrelated payment evidence never grants ownership',async()=>{
  for (const bad of [{stale:true},{partial:true},{wrong:true}])
    await assert.rejects(collect(ledger(bad).edge,'split_logs.cjs',[...dates,'91'],''))
  await assert.rejects(collect(ledger().edge,'split_logs.cjs',[...dates,'91','92'],''))
})
test('invalid requests are rejected before opening any menu',async()=>{
  let touched=false
  const edge={async ref(){touched=true; throw Error()}}
  for (const args of [
    ['report.cjs',['2026-10-01','2026-11-01'],''],['report.cjs',[...dates,'--estimates'],'null'],
    ['supply_prices.cjs',[],[partner,partner]],['split_logs.cjs',[...dates,'1','1'],''],
    ['split_logs.cjs',[...dates,'a'],''],['other.cjs',dates,'']
  ]) await assert.rejects(collect(edge,...args))
  assert.equal(touched,false)
})
