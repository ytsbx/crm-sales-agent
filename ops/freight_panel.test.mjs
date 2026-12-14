import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
const require=createRequire(new URL('../frontend/package.json',import.meta.url))
const ts=require('typescript'), React=require('react')
const {renderToStaticMarkup}=require('react-dom/server')
function load(path,mocks={}) {
 const exports={}
 const js=ts.transpileModule(readFileSync(new URL(path,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText
 runInNewContext(js,{exports,require:name=>Object.hasOwn(mocks,name)?mocks[name]:require(name)})
 return exports
}
const quantity=load('../frontend/src/modules/logistics/freight-quantity.ts')
const money=load('../frontend/src/shared/components/money.ts')
const fixture=JSON.parse(readFileSync(new URL('./evidence/freight-quantity-20261211/mixed-result.json',import.meta.url),'utf8'))
function render({city='杭州',count='27',mode='carton',tail={length_cm:'50',width_cm:'30',height_cm:'30',weight_kg:'22.7'},props={},result=fixture,quoteCarrier,packaging={unit:'件',length_cm:36,width_cm:28,height_cm:16,weight_kg:3.2,carton_qty:10,carton:{length_cm:60,width_cm:40,height_cm:50,weight_kg:32.5}}}={}) {
 const states=[1,'金华','浙江',city,count,mode,undefined,tail,{},quoteCarrier]
 let index=0;let request;const buttons=[]
 const ready=data=>({data,isError:false,isFetching:false})
 const {default:Panel}=load('../frontend/src/modules/logistics/ExpressFreightPanel.tsx',{
  react:{...React,useState:()=>[states[index++],()=>{}]},
  '@tanstack/react-query':{useQuery:options=>{
   const key=options.queryKey[0]
   if(key==='express-freight-catalog')return ready({origins:['金华','山东'],provinces:['浙江'],destination_cities:{浙江:['杭州','宁波']},version:'2026-12-11'})
   if(key==='skus-for-pricing')return ready([{id:1,name:'隔离SKU',sku_code:'S1',unit:'件'}])
   if(key==='express-freight-packaging')return ready(packaging)
   request={enabled:options.enabled,payload:JSON.parse(options.queryKey.at(-1))}
   return ready(options.enabled?result:undefined)
  }},
  '@douyinfe/semi-ui':{
   Input:props=>React.createElement('input',{value:props.value,'aria-label':props['aria-label'],readOnly:true}),
   Select:()=>React.createElement('span',null,'选择'),
   Button:props=>{buttons.push(props);return React.createElement('button',{disabled:props.disabled},props.children)},
   Banner:props=>React.createElement('aside',null,props.description,props.children),
  },
  '../../shared/api/client':{api:{}},
  '../../shared/api/pricing':{listSkusForPricing(){}},
  '../../shared/sku-label':{quoteSkuLabel:s=>s.name},
  '../../shared/components/optionMatch':{optionMatcher(){}},
  '../../shared/components/money':money,
  '../../shared/components/SectionCard':props=>React.createElement('section',null,props.children),
  '../../shared/use-debounced-value':{useDebouncedValue:value=>value},
  '../../shared/store/auth':{useAuthStore:select=>select({user:{id:7}})},
  './freight-quantity':quantity,
  './FreightHistory':()=>null,
  './express-freight.css':{},
 })
 const html=renderToStaticMarkup(React.createElement(Panel,props))
 return {html,request,buttons}
}
test('整箱加尾箱把两种真实包装都送往自动计算，不点按钮',()=>{
 const {html,request}=render()
 assert.equal(request.enabled,true)
 assert.equal(request.payload.packages.length,2)
 assert.equal(request.payload.packages[0].package_count,2)
 assert.equal(request.payload.packages[0].weight_kg,'32.5')
 assert.equal(request.payload.packages[1].package_count,1)
 assert.equal(request.payload.packages[1].weight_kg,'22.7')
 assert.match(html,/80.90/)
 assert.doesNotMatch(html,/查看计算明细|其他渠道为什么未报价/)
 assert.match(html,/尾箱：7 件合装1箱/)
 assert.doesNotMatch(html,/查包装尺寸参考表/)
})
test('缺尾箱资料停算，不套整箱数据，也不显示旧总价',()=>{
 const {html,request}=render({tail:{}})
 assert.equal(request.enabled,false)
 assert.equal(request.payload.packages[1].weight_kg,'')
 assert.match(html,/请补齐尾箱/)
 assert.doesNotMatch(html,/80.90/)
})
test('整20件只算2整箱；少于一箱只送尾箱数据',()=>{
 const whole=render({count:'20',tail:{}}).request
 assert.equal(whole.enabled,true);assert.equal(whole.payload.packages.length,1)
 assert.equal(whole.payload.packages[0].package_count,2)
 const tail=render({count:'7'}).request
 assert.equal(tail.enabled,true);assert.equal(tail.payload.packages.length,1)
 assert.match(tail.payload.packages[0].label,/尾箱/)
 assert.equal(tail.payload.packages[0].weight_kg,'22.7')
})
test('单件模式按商品数量发单件包装，不借用整箱毛重',()=>{
 const {request}=render({mode:'single'})
 assert.equal(request.enabled,true)
 assert.equal(request.payload.packages.length,1)
 assert.equal(request.payload.packages[0].package_count,27)
 assert.equal(request.payload.packages[0].weight_kg,'3.2')
})

test('单件发货缺包装时，结果区列明缺项并提示多件装箱的入口',()=>{
 const {html,request,buttons}=render({count:'13333',mode:'single',packaging:{unit:'个'}})
 assert.equal(request.enabled,false)
 assert.equal(request.payload.packages[0].package_count,13333)
 assert.match(html,/多件装在一箱，发货方式选「整箱发货」/)
 assert.match(html,/每包还缺外包装长（cm）、外包装宽（cm）、外包装高（cm）、单包毛重（kg）/)
 assert.ok(buttons.some(button=>button.children==='填写包装资料' && !button.disabled))
})

test('报价带入使用校正建议金额，但反馈保留原表基准且默认尚未核实',()=>{
 let applied
 const result=structuredClone(fixture)
 const first=result.options[0]
 first.calibration={used:true,sample_count:3,baseline_total:first.total,adjustment:'10',message:'参考3笔快递确认价'}
 const baseline=first.total
 first.total='90.90'
 const props={quoteItems:[{sku_id:1,quantity:'27',label:'报价SKU'}],onApply:value=>{applied=value}}
 const initial=render({result,props})
 assert.equal(initial.buttons.find(b=>b.children==='带入待确认运费').disabled,true)
 const quoteCarrier={provider:first.provider,payloadKey:JSON.stringify(initial.request.payload)}
 const {html,request,buttons}=render({result,props,quoteCarrier})
 assert.doesNotMatch(html,/查包装尺寸参考表/)
 const button=buttons.find(b=>b.children==='带入待确认运费')
 assert.equal(button.disabled,false)
 button.onClick()
 assert.equal(applied.amount,'90.90')
 assert.equal(applied.feedback.provider,first.provider)
 assert.equal(applied.feedback.baseline_total,baseline)
 assert.equal(applied.feedback.reason,'unknown')
 assert.equal(applied.feedback.estimate.sku_id,1)
 assert.equal(applied.feedback.estimate.sku_quantity,'27')
 assert.deepEqual(JSON.parse(JSON.stringify(applied.feedback.estimate.packages)),request.payload.packages)
})
test('多商品报价不能把所选一行运费带作整单价',()=>{
 const {html,buttons}=render({props:{quoteItems:[{sku_id:1,quantity:'27',label:'A'},{sku_id:2,quantity:'10',label:'B'}],onApply:()=>{throw Error('不能调用')}}})
 assert.match(html,/多商品运费请核对整单/)
 assert.ok(buttons.every(b=>b.children!=='带入待确认运费'))
})

test('有多个渠道时只显示总价区间，单渠道显示一个金额',()=>{
 const options=[
  {provider:'高价渠道',total:'4.80'},
  {provider:'低价渠道',total:'2.00'},
  {provider:'中间渠道',total:'2.30'},
 ]
 const {html}=render({result:{options}})
 assert.match(html,/¥2\.00 – ¥4\.80/)
 assert.match(html,/参考 3 个可用渠道/)
 assert.doesNotMatch(html,/中间渠道|2\.30/)
 const single=render({result:{options:[options[1]]}}).html
 assert.match(single,/¥2\.00<\/strong>/)
 assert.match(single,/仅 1 个渠道有参考价/)
 assert.match(render({result:{options:[]}}).html,/暂无运费参考价/)
})
test('继承报价的三位精确整数数量可直接自动试算',()=>{
 const {html,request}=render({count:'27.000'})
 assert.equal(request.enabled,true)
 assert.equal(request.payload.sku_quantity,'27.000')
 assert.equal(request.payload.packages[0].package_count,2)
 assert.match(html,/尾箱：7 件合装1箱/)
})

test('无效目的城市或未选城市不触发试算',()=>{
 for (const city of ['', '22223', '深圳']) {
  const {html,request}=render({city})
  assert.equal(request.enabled,false)
  assert.match(html,/请选择目的城市/)
  assert.doesNotMatch(html,/80.90/)
 }
})
