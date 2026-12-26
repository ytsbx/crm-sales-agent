'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const vm = require('node:vm')
const fs = require('node:fs')
const {collect,specification,results} = require('./edge_order.cjs')

test('only permits fixed order readers, modes, scopes and unique IDs', () => {
  for (const [name,args] of [
    ['../export.cjs',['1']], ['export.cjs',['--check-only','--pricing','1']],
    ['export.cjs',['--split-parents','/bad']], ['pending_scope.cjs',['1','1']],
    ['export.cjs',['--split-references',...Array.from({length:13},(_,i)=>String(i+1))]],
    ['refund_scope.cjs',Array.from('1234567')], ['export.cjs',['--special-labels']],
    ['outbound_cost.cjs',['1;true']]
  ]) assert.throws(()=>specification(name,args), /INVALID_REQUEST/)
  assert.equal(specification('pending_scope.cjs',['--sent-split','1']).mode,'--sent-split')
})

test('partial and ambiguous rows cannot be used as order evidence', () => {
  assert.throws(()=>results('--pricing',['1','2'],[{id:'2'}]),/CRM_SCOPE_PARTIAL:2/)
  assert.throws(()=>results('--pricing',['1','2'],[{id:'3'}]),/订单范围/)
  assert.throws(()=>results('export',['1','2'],[{id:'1'},{id:'1'}]),/订单范围/)
  assert.throws(()=>results('cost',['1'],[{id:'1',formula:'123'}]),/订单范围/)
  assert.throws(()=>results('--split-parents',['P1'],[{id:'1',split:true}]),/订单范围/)
  assert.throws(()=>results('pending',['1'],[{id:'1',type:'普通订单'}]),/订单范围/)
  assert.deepEqual(results('--pricing',['1'],[{id:'1',matches:[{},{}]}]), {estimates:{}})
  assert.deepEqual(results('--split-parents',['P1'],[]),{ids:[]})
})

test('special labels preserve unclear status, legal split references only', () => {
  const tags = ['特殊单','取消特殊单','加载中','','普通订单','普通订单,特殊单']
    .map((tags,i)=>({id:String(i+1),ref:'A1',tags}))
  assert.deepEqual(results('--special-labels',tags.map(t=>t.id),tags).map(t=>t.marked),
    [true,null,null,null,false,true])
  assert.deepEqual(results('--split-references',['1','2','3'], [
    {id:'1',split:true,original:'A-1'}, {id:'2',split:false,original:'A-2'},
    {id:'3',split:true,original:'A-3,B-4'}
  ]),[{oid:'1',original:'A-1'}])
})

test('only fully refunded, shipped monthly orders return the original strings', () => {
  const r = {id:'1',type:'1已退款',tags:'月结（业务用）',status:'已发货',ref:'32-1',amount:'5.2030',paid:'0'}
  const run = change=>results('refund',['1'],[{...r,...change}])
  assert.deepEqual(run({}),[{id:'1',ref:'32-1',amount:'5.2030',paid:'0',refunded:true,sent:true,monthly:true}])
  for (const invalid of [{tags:'月结'},{type:'1退款中'},{status:'已取消'},{ref:'123'},{amount:''}])
    assert.deepEqual(run(invalid),[])
})

// Drive the worker with only the visible fields available in the work tab.
function fixture({template='CRM供销金额核对', wrongFilter=false, fail=false, lost=false, stale=false, middle=false, hiddenSplit=false, virtual=false}={}) {
  const actions=[]
  const view = {getComputedStyle:()=>({visibility:'visible'}),Event:class {}}
  const doc = {body:{innerText:'首页'},defaultView:view}
  const panel = {body:{innerText:'查询'},defaultView:view}
  const gridDoc = {body:{innerText:'总共 1 页 1 条记录'},defaultView:view}
  const element = (d,innerText='',extra={})=>({ownerDocument:d,innerText,getClientRects:()=>[{}],
    querySelector:()=>null,closest:()=>null,contains:()=>false,childElementCount:0,...extra})
  const filter = element(panel,'',{value:'',focus(){},dispatchEvent(){}})
  const head = element(gridDoc,'',{title:'按应付金额-商品总成本-运费支出'})
  const price = element(gridDoc,'11.9(20-7.1-1)',{className:'_jt_cell _jt_cell_orderProfit'})
  const row = element(gridDoc,'1',{getAttribute:()=>'0',
    querySelector:k=>k==='._jt_cell_orderProfit'?price:
      k==='._jt_cell_o_id [title="拆分单"]'?middle||hiddenSplit:
      k==='._jt_cell_pre_so_id' && middle && grid.scrollLeft===80?element(gridDoc,'S42'):null,
    querySelectorAll:k=>k==='._jt_cell'?[price]:[]})
  const id = element(gridDoc, '1',{dataset:{},closest:k=>k==='._jt_row'?row:element(gridDoc,'1供销+')})
  const grid = element(gridDoc,'',{scrollTop:0,scrollLeft:0,clientWidth:100,scrollWidth:hiddenSplit?100:400,
    querySelectorAll:k=>k==='._jt_row'?[row]:[id]})
  if (virtual) {
    gridDoc.body.innerText = '总共 1 页 3 条记录'
    grid.clientHeight = 100
    const ids = [id,...['2','3'].map(value=>element(gridDoc,value,{dataset:{},closest:id.closest}))]
    let offset = 0
    grid.dispatchEvent = () => { offset = grid.scrollTop ? 1 : 0 }
    grid.querySelectorAll = () => actions.length ? ids.slice(offset,offset+2) : []
  }
  const confirm = element(gridDoc,'确定')
  let selection=false
  const choice = element(gridDoc,'导出所有符合条件的订单',{click(){
    actions.push('select')
    gridDoc.body.innerText += '\n正在操作导出订单'
  }})
  const menu = element(gridDoc,'导出订单',{click(){actions.push('export'); selection=true}})
  const submit = element(panel,'组合查询',{click(){
    actions.push('submit')
    if (!stale) id.dataset={}
    if (wrongFilter) filter.value='0'
  }})
  const picker = element(gridDoc,'',{value:template,click(){throw Error('unexpected template')}})
  const checkbox = name=>{
    const control = {type:'checkbox',checked:false}
    return element(panel,name,{control,click(){control.checked=true}})
  }
  const labels = ['非合并订单','拆分订单','已发货','非拆分订单','发货中(打单拣货)',
    '合并订单','待付款','已付款待审核','已客审待财审'].map(checkbox)
  doc.querySelectorAll = key=>key==='iframe'?[element(doc,'',{contentDocument:panel})]:[]
  panel.querySelectorAll = key=>key==='iframe'?[element(panel,'',{contentDocument:gridDoc})]:
    key.includes('input#o_id')?[filter]:key==='.btn_search'?[submit]:key==='label'?labels:[]
  gridDoc.querySelector = key=>key==='._jt_cell_head_orderProfit'||
    (middle && key==='._jt_cell_head_pre_so_id')?head:null
  gridDoc.querySelectorAll = key=>key==='#_jt_body'?[grid]:key==='span#ExportOrder._jt_tool'?[menu]:
    key.includes('a,button')&&selection?[choice]:key==='#template_dom'?[picker]:
    key==='._dialog_toolbar .tool_blue'?[confirm]:[]
  return {
    actions,
    async act(fn,arg){
      if (lost) return {error:'CRM_LOGIN_REQUIRED'}
      const value = await vm.runInNewContext('('+fn.toString()+')(arg)',{document:doc,arg,setTimeout})
      if (stale && arg.step==='read') {
        assert.equal(value.wait,true)
        throw Error('stale table')
      }
      return JSON.parse(JSON.stringify(value))
    },
    async ref(re){assert.match('button "确定"',re); return '@e8'},
    async download(key){
      assert.equal(key,'@e8')
      actions.push('download')
      if (fail) throw Error('unknown result')
      return '/private/tmp/sample.xlsx'
    }
  }
}

test('only the initial read can retry an Edge failure, once, in the same unattended tab', async () => {
  async function probe(step, message, recover, human = false) {
    const edge = fixture()
    const original = edge.act.bind(edge)
    let failures = 0
    edge.sync = () => ({activity:human ? [{source:'human'}] : []})
    edge.act = (fn, arg) => {
      if (arg.step === step && (!failures || !recover)) {
        failures++
        throw Error(message)
      }
      return original(fn,arg)
    }
    const job = collect(edge,'pending_scope.cjs',['--sent-split','1'])
    if (recover && !human && step==='state' && message==='CRM_EDGE_ACTION_FAILED') {
      assert.deepEqual(await job,['1'])
      assert.deepEqual(edge.actions,['submit'])
    } else {
      await assert.rejects(job, {message:human?'CRM_INTERVENTION':message})
      assert.deepEqual(edge.actions,[])
    }
    return failures
  }
  assert.equal(await probe('state','CRM_EDGE_ACTION_FAILED',true),1)
  assert.equal(await probe('state','CRM_EDGE_ACTION_FAILED',false),2)
  assert.equal(await probe('state','CRM_EDGE_ACTION_FAILED',true,true),1)
  assert.equal(await probe('submit','CRM_EDGE_ACTION_FAILED',true),1)
  for (const error of ['CRM_INTERVENTION','CRM_DOCUMENT_CHANGED','CRM_LOGIN_REQUIRED'])
    assert.equal(await probe('state',error,true),1)
})

test('same origin grid, header and selected template, single download only', async () => {
  const f = fixture({template:'CRM分销核价'})
  const got = await collect(f,'export.cjs',['--pricing','1'])
  assert.deepEqual(got,{target:'/private/tmp/sample.xlsx',estimates:{1:{
    field:'_jt_cell _jt_cell_orderProfit',formula:'11.9(20-7.1-1)'}}})
  assert.deepEqual(f.actions,['submit','export','select','download'])
})

test('check only, pending, and cost paths never trigger downloads', async () => {
  const [check,scope,cost] = [fixture(),fixture(),fixture()]
  const values = await Promise.all([
    collect(check,'export.cjs',['--check-only','1']),
    collect(scope,'pending_scope.cjs',['--sent-split','1']),
    collect(cost,'outbound_cost.cjs',['1'])
  ])
  assert.deepEqual(values,['EXACT_EXPORT_SCOPE_VERIFIED',['1'],[['1','11.9(20-7.1-1)']]])
  for (const f of [check,scope,cost]) assert.equal(f.actions.includes('download'),false)
})

test('will not export when login, filter or rows are uncertain; failed download never repeats', async () => {
  const [lost,wrong,stale,failed] = [fixture({lost:true}),fixture({wrongFilter:true}),fixture({stale:true}),fixture({fail:true})]
  await Promise.all([
    assert.rejects(()=>collect(lost,'export.cjs',['1']),/CRM_LOGIN_REQUIRED/),
    assert.rejects(()=>collect(wrong,'outbound_cost.cjs',['1']),e=>e.code===42),
    assert.rejects(()=>collect(stale,'export.cjs',['1']),/stale table/),
    assert.rejects(()=>collect(failed,'export.cjs',['1']),/服务器未按时收到文件/)
  ])
  for (const f of [lost,wrong,stale]) assert.equal(f.actions.includes('export'),false)
  assert.equal(failed.actions.filter(s=>s==='download').length,1)
})

test('split references can be in a middle column and must realign after scrolling',async()=>{
  const f=fixture({middle:true})
  assert.deepEqual(await collect(f,'export.cjs',['--split-references','1']),[{oid:'1',original:'S42'}])
  assert.deepEqual(f.actions,['submit'])
})

test('no original column and no horizontal scroll still uses the dedicated split export',async()=>{
  const f=fixture({hiddenSplit:true,template:'CRM拆单核对',fail:true})
  await assert.rejects(collect(f,'export.cjs',['--split-references','1']),/服务器未按时收到文件/)
  assert.deepEqual(f.actions,['submit','export','select','download'])
})

test('background grid renders overlapping rows only on scroll notification',async()=>{
  const f = fixture({virtual:true})
  assert.equal(await collect(f,'export.cjs',['1','2','3']),'/private/tmp/sample.xlsx')
  assert.deepEqual(f.actions,['submit','export','select','download'])
  const bad = fixture({virtual:true})
  await assert.rejects(()=>collect(bad,'export.cjs',['1','2','4']),/订单范围未核实/)
  assert.deepEqual(bad.actions,['submit'])
})

test('a changing overlap is re-read in full once before export, never merged',async()=>{
  for (const consistent of [true,false]) {
    const f=fixture()
    const act=f.act.bind(f)
    let reads=0
    f.act=async(fn,arg)=>{
      if (arg.step==='read' && (++reads===1 || !consistent))
        return {error:'订单范围未核实',debug:'repeated-row'}
      return act(fn,arg)
    }
    const result=collect(f,'export.cjs',['1'])
    if (consistent) assert.equal(await result,'/private/tmp/sample.xlsx')
    else await assert.rejects(result,/订单范围未核实/)
    assert.equal(reads,2)
    assert.deepEqual(f.actions,consistent?['submit','export','select','download']:['submit'])
  }
})

test('dedicated export fallback only requests checked IDs and does not retry ambiguous download',async()=>{
  const clicks=[]
  const edge={
    async act(_fn,arg) {
      if(arg.step==='state') return {ready:true}
      if(arg.step==='read') return {rows:[{id:'11',split:true},{id:'12',split:false}]}
      if(arg.step==='template'){
        assert.deepEqual(arg.expected,['11','12'])
        assert.equal(arg.template,'CRM拆单核对')
        clicks.push('new-template')
      }
      return {ok:true}
    },
    async ref(){return '@e5'},
    async download(){clicks.push('download');throw Error('unknown')}
  }
  await assert.rejects(collect(edge,'export.cjs',['--split-references','11','12']),/服务器未按时收到文件/)
  assert.deepEqual(clicks,['new-template','download'])
  await assert.rejects(collect(edge,'export.cjs',['--split-references','11','14']),/订单范围/)
  assert.equal(clicks.length,2)
})
test('no direct network, account storage or arbitrary navigation',()=>{
  const text = fs.readFileSync(require.resolve('./edge_order.cjs'),'utf8')
  assert.doesNotMatch(text, /fetch\(|XMLHttpRequest|cookie|localStorage|sessionStorage|authorization|https?:\/\//i)
})

test('supply after-sales scope is distinct, bounded, and requires repeated stable evidence', async()=>{
  for(const ids of [[],['2','2'],Array.from({length:15},(_,i)=>String(i+1))])
    assert.throws(()=>specification('refund_scope.cjs',['--supply-cases',...ids]),/INVALID_REQUEST/)
  const edge={ref:async()=>'',click:async()=>{},fill:async()=>{},press:async()=>{},act:async(fn,ids)=>{
    const cells=names=>names.map(innerText=>({innerText}))
    const row={getClientRects:()=>[1],querySelector:()=>true,children:cells(['999复','23\n复','拒收退货','待确认','1','5'])}
    const grid={innerText:ids[0]==='26'?'共 10条 1/2页':'',querySelectorAll:()=>[row]}
    const header={children:cells(['售后单号','内部订单号','售后分类','状态','商品实退数量','实退金额'])}
    const document={querySelector:()=>({getClientRects:()=>[1],contentDocument:{querySelector:s=>s==='#_jt'?grid:header}})}
    return vm.runInNewContext('('+fn.toString()+')(ids)',{document,ids,setTimeout:cb=>cb()})
  }}
  const read=id=>collect(edge,'refund_scope.cjs',['--supply-cases',id])
  assert.equal(JSON.stringify(await read('23')),JSON.stringify([['999','23','拒收退货','待确认','1','5']]))
  await assert.rejects(read('25'),/CRM_CASE_RANGE/)
  await assert.rejects(read('26'),/CRM_CASE_COUNT/)
  await assert.rejects(collect(edge,'refund_scope.cjs',['--supply-cases','23','24']),/CRM_CASE_INCOMPLETE/)
})

test('partner filter requires exact id, name, count, order scope and excludes merged rows',()=>{
  const {partnerRows}=require('./edge_order.cjs')
  const text=['@e1 button "123"','@e2 button "ellipsis" [ctx: 123 甲公司]',
    '@e3 textbox "订单号" [default] placeholder="订单号" ="456"',
    'cell "456 供销+"','cell "30.2400 ellipsis (含运费0.00) 查看资金记录"',
    'cell "8866"','cell "甲公司 业务员：张"','listitem "共1条"'].join('\n')
  const read=s=>partnerRows(s,'123','甲公司',['456'],{id:'123',name:'甲公司'})
  assert.equal(partnerRows(text,'123','甲公司',['456'],{id:'321',name:'甲公司'}),null)
  assert.deepEqual(read(text),[['456','123','甲公司','30.2400',['8866']]])
  for (const token of ['456 供销+', '123 甲公司','甲公司 业务员','共1条','含运费','="456"'])
    assert.equal(read(text.replace(token,'x')),null)
  assert.equal(read(text.replace('456 供销+','456 合 供销+')),null)
})
