import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
const require=createRequire(new URL('../frontend/package.json',import.meta.url))
const ts=require('typescript'), React=require('react')
const {renderToStaticMarkup}=require('react-dom/server')
// Semi 图标入口会同时加载样式表，Node 无 CSS 加载器。
const icon=()=>null
const icons={IconBox:icon,IconInbox:icon,IconMapPin:icon,IconSend:icon,
 IconComment:icon,IconInfoCircle:icon,IconList:icon}
function load(path,mocks={}) {
 mocks={'@douyinfe/semi-icons':icons,...mocks}
 const exports={}
 const js=ts.transpileModule(readFileSync(new URL(path,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText
 runInNewContext(js,{exports,URLSearchParams,require:name=>Object.hasOwn(mocks,name)?mocks[name]:require(name)})
 return exports
}
const quantity=load('../frontend/src/modules/logistics/freight-quantity.ts')
const money=load('../frontend/src/shared/components/money.ts')
const productChoice={ProductChoice:({children})=>children}
const skuOptions=load('../frontend/src/shared/components/useSkuOptions.tsx',{
 '../sku-label':load('../frontend/src/shared/sku-label.ts'),
 './ProductChoice':productChoice,
})
const freightAddress=load('../frontend/src/modules/logistics/freightAddress.ts',{
 'china-division/dist/pca.json':require('china-division/dist/pca.json'),
 '../../../../backend/app/modules/pricing/freight_destinations.json':require('../backend/app/modules/pricing/freight_destinations.json'),
})
function render({overrides={},cartonQtyOverride,rates=[{provider:'金华申通',total:11.69}],city='杭州',count='27',mode='carton',tail={length_cm:'50',width_cm:'30',height_cm:'30',weight_kg:'22.7'},props={},packaging={unit:'件',length_cm:36,width_cm:28,height_cm:16,weight_kg:3.2,carton_qty:10,carton:{length_cm:60,width_cm:40,height_cm:50,weight_kg:32.5}}}={}) {
 const states=[1,'金华','',{province:'浙江',city,district:''},count,'2',mode,cartonQtyOverride,tail,overrides]
 let payload;let index=0;let request;const buttons=[], enabledRates=[]
 const ready=data=>({data,isError:false,isFetching:false})
 const {default:Panel}=load('../frontend/src/modules/logistics/ExpressFreightPanel.tsx',{
  react:{...React,useState:()=>[states[index++],()=>{}]},
  '@tanstack/react-query':{useQuery:options=>{
   const key=options.queryKey[0]
   if(options.enabled && (key==='parcel-rate'||key==='parcel-bill-rate'))enabledRates.push(key)
   if(key==='express-freight-catalog')return ready({origins:['金华','山东'],provinces:['浙江'],destination_cities:{浙江:['杭州','宁波']},version:'2026-12-11'})
   if(key==='skus-for-pricing')return ready([{id:1,name:'隔离SKU',sku_code:'S1',unit:'件'}])
   if(key==='express-freight-packaging')return ready(packaging)
   if(key==='parcel-rate' && options.enabled)payload=JSON.parse(options.queryKey[2])
   if(key==='parcel-bill-rate')return ready(options.enabled?rates.find(r=>r.provider===options.queryKey[4]):null)
   if(key==='parcel-rate')return ready({options:options.enabled?rates:[]})
   throw new Error('未知请求：'+key)
  }},
  '@douyinfe/semi-ui':{
   Input:props=>React.createElement('input',{value:props.value,'aria-label':props['aria-label'],readOnly:true}),
   Select:()=>React.createElement('span',null,'选择'),
   Button:props=>{buttons.push(props);return React.createElement('button',{disabled:props.disabled},props.children)},
   Banner:props=>React.createElement('aside',null,props.description,props.children),
  },
  '../../shared/api/client':{api:{}},
  '../../shared/api/pricing':{listSkusForPricing(){}},
  '../../shared/components/useSkuOptions':skuOptions,
  '../../shared/components/ProductChoice':productChoice,
  '../../shared/components/optionMatch':{optionMatcher(){}},
  '../../shared/components/money':money,
  '../../shared/components/SectionCard':props=>React.createElement('section',null,props.children),
  '../../shared/use-debounced-value':{useDebouncedValue:value=>value},
  '../../shared/store/auth':{useAuthStore:select=>select({user:{id:7}})},
  './freight-quantity':quantity,
  './freightAddress':freightAddress,
  './FreightHistory':props=>{request=props;return null},
  './express-freight.css':{},
 })
 const html=renderToStaticMarkup(React.createElement(Panel,props))
 return {html,request,buttons,payload,enabledRates}
}
test('整箱加尾箱按各自包装累计方数，缺少尾箱资料时仍可查历史单',()=>{
 const {request,html}=render()
 assert.equal(request.quantity,'27');assert.equal(request.packageCount,3)
 assert.equal(request.packedVolume,0.24+0.045)
 assert.match(html,/尾箱：7 件合装1箱/)
 assert.equal(render({tail:{}}).request.packedVolume,undefined)
 assert.equal(render({count:'20',tail:{}}).request.packedVolume,0.24)
 assert.equal(render({count:'7'}).request.packedVolume,0.045)
})
test('按包手填时包数和商品数分开，按件发货支持整数小数形式',()=>{
 const blank=render({mode:'manual'})
 assert.equal(blank.request.quantity,'27')
 assert.equal(blank.request.packedVolume,undefined)
 assert.equal(blank.payload,undefined)
 const custom=render({mode:'manual',overrides:{length_cm:'36',width_cm:'28',height_cm:'16',weight_kg:'3.2'}})
 assert.equal(custom.request.packedVolume,0.032256)
 assert.equal(custom.payload.packages[0].package_count,2)
 assert.equal(render({mode:'single',count:'27.000'}).request.quantity,'27.000')
})
test('仅允许与报价商品数量一致的单商品报价带入',()=>{
 const item={sku_id:1,quantity:'27',label:'报价SKU'}
 const props={quoteItems:[item],onApply:()=>{}}
 assert.equal(render({props}).request.onApply,props.onApply)
 assert.equal(render({props,count:'28'}).request.onApply,undefined)
 assert.equal(render({props:{...props,quoteItems:[item,item]}}).request.onApply,undefined)
})
test('报价页非法目的地不传给历史查询，不启用快递计费或展示旧价格',()=>{
 const props={quoteItems:[{sku_id:1,quantity:'27',label:'报价SKU'}],onApply:()=>{}}
 for(const city of ['','22223','深圳']){
  const {html,request,enabledRates}=render({city,props})
  assert.equal(request.city,'')
  assert.deepEqual(enabledRates,[])
  assert.doesNotMatch(html,/快递试算|金华极兔|可用渠道/)
 }
})
test('独立试算页非法目的地仅显示空态，不启用快递计费或展示旧价格',()=>{
 for(const city of ['','22223','深圳']){
  const {html,request,enabledRates}=render({city})
  assert.equal(request.city,'')
  assert.deepEqual(enabledRates,[])
  assert.match(html,/freight-placeholder" aria-label="线上快递试算"/)
  assert.match(html,/选好商品、数量和目的地后自动试算/)
  assert.doesNotMatch(html,/金华申通|金华极兔|可用渠道|11\.69|¥/)
 }
})

test('两处试算按单件内箱和毛重自动带值，手改一边不影响原值',()=>{
 const packaging={length_cm:'36.000',width_cm:'28.00',height_cm:'16.000',weight_kg:'3.200',single_size_source:'inner',single_weight_source:'unit'}
 for(const props of [{},{quoteItems:[{sku_id:1,quantity:'3',label:'商品'}]}]){
  const opts={mode:'single',count:'3',props,packaging}
  const original=render(opts)
  assert.match(original.html,/已带入内箱尺寸/)
  assert.match(original.html,/已带入单件毛重/)
  assert.deepEqual(original.payload.packages[0],{label:'单件包裹',length_cm:'36',width_cm:'28',height_cm:'16',weight_kg:'3.2',package_count:3})
  const edited=render({...opts,overrides:{length_cm:'42'}})
  assert.equal(edited.payload.packages[0].length_cm,'42')
  assert.equal(edited.payload.packages[0].width_cm,'28')
  assert.match(edited.html,/恢复原值/)
  assert.equal(render(opts).payload.packages[0].length_cm,'36')
  assert.equal(render({...opts,overrides:{width_cm:''}}).payload,undefined)
 }
})
test('整箱自动取外箱和装箱数，改装数后重新核对毛重，尾箱分开填写',()=>{
 const full=render({count:'20',tail:{}})
 assert.match(full.html,/已带入外箱尺寸/)
 assert.deepEqual(full.payload.packages,[{label:'整箱（10件/箱）',length_cm:'60',width_cm:'40',height_cm:'50',weight_kg:'32.5',package_count:2}])
 const short=render({count:'1',tail:{}})
 assert.match(short.html,/标准外箱 60 × 40 × 50 cm/)
 assert.match(short.html,/不足一整箱/)
 assert.equal(short.payload,undefined)
 for(const cartonQtyOverride of ['','30']){
  const partial=render({count:'20',cartonQtyOverride,tail:{}})
  assert.match(partial.html,/恢复原值/)
  assert.equal(partial.payload,undefined)
 }
 const changed={count:'20',cartonQtyOverride:'5',tail:{}}
 assert.equal(render(changed).payload,undefined)
 assert.equal(render({...changed,overrides:{weight_kg:'17'}}).request.grossKg,68)
 const mixed=render({count:'27'})
 assert.equal(mixed.payload.packages[0].package_count,2)
 assert.equal(mixed.payload.packages[1].weight_kg,'22.7')
 assert.equal(mixed.payload.packages[1].length_cm,'50')
})
test('有多种装箱方案时不擅自取第一套外箱或代入单件重量',()=>{
 const choices=[{carton_qty:10,length_cm:60,width_cm:40,height_cm:30},{carton_qty:12,length_cm:70,width_cm:45,height_cm:32}]
 const r=render({packaging:{carton_options:choices,sku_weight_kg:1.5,unit:'个'},tail:{}})
 assert.match(r.html,/装箱方案/)
 assert.equal(r.payload,undefined)
 assert.equal(r.request.packedVolume,undefined)
})

test('单件缺包装毛重时取聚水潭单重，缺尺寸只发送重量',()=>{
 const {html,payload}=render({mode:'single',count:'1',packaging:{sku_weight_kg:4.83}})
 assert.match(html,/聚水潭单重 4.83 kg/)
 assert.deepEqual(Object.keys(payload.packages[0]).sort(),['label','package_count','weight_kg'])
 assert.match(html,/11.69/)
})
test('账单参考重只在匹配线路提示，默认仍按产品单重',()=>{
 const packaging={sku_weight_kg:4.83,parcel_adjustment:{origin:'山东',provinces:['浙江'],weight_kg:4.791,samples:68}}
 const options={mode:'single',count:'1',packaging}
 assert.doesNotMatch(render(options).html,/历史参考重/)
 packaging.parcel_adjustment.origin='金华'
 assert.match(render(options).html,/历史参考重 4.791 kg，承运商未核实，未用于计费/)
 assert.equal(render(options).payload.packages[0].weight_kg,'4.83')
 packaging.parcel_adjustment.provinces=['福建']
 assert.doesNotMatch(render(options).html,/历史参考重/)
})
test('金华圆通只在核对过的商品和线路按首重试算，并保留历史账单上限',()=>{
 const contract={origin:'金华',provider:'金华圆通',reference_kg:'1.75',first_fee:'2.35',routes:{浙江:{samples:11,max_bill:'2.50'}}}
 const packaging={sku_weight_kg:1.75,parcel_contract:contract}
 const rates=[{provider:'金华圆通',total:'4.70'},{provider:'金华中通',total:14}]
 const options={mode:'single',count:'2',packaging,rates}
 const {html}=render(options)
 assert.match(html,/金华圆通/)
 assert.match(html,/¥4\.70/);assert.match(html,/最高价折算 ¥5\.00/)
 assert.match(html,/中通/);assert.match(html,/¥14/)
 packaging.sku_weight_kg=3
 assert.doesNotMatch(render(options).html,/最高价折算/)
})
test('单件优先产品单重，报价与独立试算均允许手改和清空',()=>{
 for(const props of [{},{quoteItems:[{sku_id:1,quantity:'1',label:'商品'}]}]){
  const options={props,mode:'single',count:'1',packaging:{sku_weight_kg:4.2,weight_kg:5}}
  assert.equal(render(options).payload.packages[0].weight_kg,'4.2')
  const edited=render({...options,overrides:{weight_kg:'3.7'}})
  assert.equal(edited.payload.packages[0].weight_kg,'3.7')
  assert.match(edited.html,/恢复原重 4.2 kg/)
  assert.equal(render({...options,overrides:{weight_kg:''}}).payload,undefined)
 }
})
test('账单重不跨线路，手改重量仍优先',()=>{
 const packaging={sku_weight_kg:4.2,parcel_adjustment:{origin:'金华',provinces:['浙江'],weight_kg:5,samples:24,provider:'金华申通',route_counts:{浙江:24}}}
 const options={mode:'single',count:'1',packaging}
 assert.match(render(options).html,/按 5 kg 计费/);assert.equal(render(options).payload.packages[0].weight_kg,'4.2')
 packaging.parcel_adjustment.origin='山东'
 assert.doesNotMatch(render(options).html,/按 5 kg 计费/)
 assert.equal(render(options).payload.packages[0].weight_kg,'4.2')
 assert.equal(render({...options,overrides:{weight_kg:'3.5'}}).payload.packages[0].weight_kg,'3.5')
})
test('无效重量不请求报价，缺重量时明确提示',()=>{
 const options={mode:'single',count:'1',packaging:{}}
 assert.match(render(options).html,/请填写单件包裹毛重/)
 for(const weight_kg of ['0','-2','1.2345','10001','0x10']){
  const result=render({...options,overrides:{weight_kg}})
  assert.equal(result.payload,undefined)
  assert.match(result.html,/最多三位小数/)
 }
 assert.ok(render({...options,overrides:{weight_kg:'1.2300'}}).payload)
})
test('尾箱尺寸超精度时不发送快递请求，也不使用错误方数',()=>{
 const result=render({tail:{length_cm:'50',width_cm:'30.1234',height_cm:'30',weight_kg:'22.7'}})
 assert.equal(result.payload,undefined)
 assert.equal(result.request.packedVolume,undefined)
 assert.match(result.html,/尾箱（7件）外包装宽.*最多三位小数/)
})
test('单件提示缺失尺寸，全部留空仍可按重量算',()=>{
 const options={mode:'single',packaging:{sku_weight_kg:1}}
 assert.match(render({...options,overrides:{length_cm:'20'}}).html,/请补齐单件包裹外包装宽、高/)
 assert.ok(render(options).payload)
})

test('整票账单只允许同仓同线路同数量单品带入，综合区间不带入', () => {
  const bill = {origin:'山东', province:'浙江', city:'金华', quantity:30, total:190, source_row:2}
  let query
  function history(change, projection={}) {
    const data = {available:true, records:[{...bill,...change}], projection:{
      status:'estimated',amount:150,lower:100,upper:200,route_samples:10,packing_samples:0,...projection}}
    const page = load('../frontend/src/modules/logistics/FreightHistory.tsx', {
      './FreightInquiry':()=>null, './freight-volume':load('../frontend/src/modules/logistics/freight-volume.ts'),
      '@tanstack/react-query':{useQuery:({queryKey})=>{query=new URLSearchParams(queryKey[2]);return {data}}},
      '../../shared/use-debounced-value':{useDebouncedValue:x=>x},
      '../../shared/api/client':{}, '../../shared/components/money':money,
      '@douyinfe/semi-ui':{Button:'button',Input:()=>null},
    })
    return renderToStaticMarkup(React.createElement(page.default,{...bill,quantity:'30',
      skuId:1,projectionAvailable:true,packedVolume:2,packageCount:3,onApply:()=>{}}))
  }
  assert.match(history({}),/使用此运费/)
  assert.equal(query.get('package_count'),'3')
  assert.equal(query.get('quantity'),'30')
  assert.match(history({}, {packages_used:3}),/线路和 3 包估算/)
  assert.match(history({}, {route_samples:0}), /借用其他地区估算/)
  assert.match(history({}, {route_level:'省内样本'}), /按省内账单估算/)
  assert.match(history({}, {origin:'山东',route_level:'本市样本',outside_route_volume:true,
    route_volume_bounds:[1,3]}), /超出金华历史范围（1 m³–3 m³）/)
  assert.doesNotMatch(history({}, {route_level:'本市样本',outside_route_volume:false}), /超出/)
  for (const item of [{origin:null},{origin:'金华'},{province:'江苏'},{city:'杭州'},{quantity:29},
    {mixed_items:[{sku_code:'abc',quantity:30}]}]) {
    assert.doesNotMatch(history(item),/使用此运费|使用估算值/)
  }
})

test('询价总毛重按包汇总，尾箱缺重不当零，快递建议计费重不代入',()=>{
  assert.equal(render().request.grossKg,87.7)
  assert.equal(render({tail:{}}).request.grossKg,undefined)
  assert.equal(render({count:'20'}).request.grossKg,65)
  assert.equal(render({count:'7'}).request.grossKg,22.7)
  assert.equal(render({mode:'manual',overrides:{weight_kg:'2.125'}}).request.grossKg,4.25)
  const item={mode:'single',count:'3',packaging:{sku_weight_kg:1.1,parcel_adjustment:{origin:'金华',provinces:['浙江'],weight_kg:0.01}}}
  assert.equal(render(item).request.grossKg,3.3)
  assert.equal(render({...item,overrides:{weight_kg:'2'}}).request.grossKg,6)
  item.packaging.parcel_adjustment.provider='金华申通'
  item.packaging.parcel_adjustment.route_counts={浙江:24}
  assert.equal(render(item).request.grossKg,3.3)
})
