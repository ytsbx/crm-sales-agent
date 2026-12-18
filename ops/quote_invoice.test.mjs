import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
const require=createRequire(new URL('../frontend/package.json',import.meta.url))
const React=require('react'),ts=require('typescript')
const {renderToStaticMarkup}=require('react-dom/server')
function load(path,mocks={}){
 const exports={};const js=ts.transpileModule(readFileSync(new URL(path,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText
 runInNewContext(js,{exports,require:n=>Object.hasOwn(mocks,n)?mocks[n]:require(n)})
 return exports
}
const money=load('../frontend/src/shared/components/money.ts')
function harness({kind='special',rate='8',included=false,replace=false,manual=false}={}) {
 let i=0;let config,modal,saved
 const states=[kind,rate,replace,included]
 const Input=p=>React.createElement('input',{value:p.value,disabled:p.disabled,'aria-label':p['aria-label'],readOnly:true})
 const mod=load('../frontend/src/modules/quote/QuoteInvoiceEditor.tsx',{
  './invoice-tax':load('../frontend/src/modules/quote/invoice-tax.ts'),
  react:{...React,useState:()=>[states[i++],()=>{}]},
  '@tanstack/react-query':{useMutation:c=>{config=c;return {isPending:false,mutate:()=>c.mutationFn()}}},
  '@douyinfe/semi-ui':{Input,Select:p=>React.createElement('span',null,p.value),Checkbox:p=>React.createElement('span',null,p.children),Banner:p=>React.createElement('aside',null,p.description),Toast:{success(){},error(){}},Modal:p=>{modal=p;return React.createElement('section',null,p.children)}},
  '../../shared/api/quote':{setQuoteInvoice:(id,payload)=>{saved={id,payload};return Promise.resolve({})}},
  '../../shared/components/money':money,
 })
 const html=renderToStaticMarkup(React.createElement(mod.default,{version:{id:7,invoice_type:kind,invoice_tax_rate:rate},goods:'1000.00',hasManualTax:manual,onClose(){},onSaved(){}}))
 return {html,modal,mod,save:async()=>{await config.mutationFn();return saved}}
}
test('税点表单展示自动税额，无税费金额输入，并发送票种和税点',async()=>{
 const h=harness();assert.match(h.html,/80.00/);assert.match(h.html,/税点（%）/)
 assert.equal((h.html.match(/<input/g)||[]).length,1)
 assert.equal(h.modal.okButtonProps.disabled,false)
 const saved=await h.save();assert.equal(saved.id,7);assert.equal(saved.payload.tax_rate,'8');assert.equal(saved.payload.invoice_type,'special');assert.equal(saved.payload.amount,undefined)
})
test('不开票税点为0；有手填税费必须明确确认替换',()=>{
 const h=harness({kind:'none',rate:'0'});assert.match(h.html,/disabled/);assert.match(h.html,/0.00/)
 assert.equal(harness({manual:true}).modal.okButtonProps.disabled,true)
 assert.equal(harness({manual:true,replace:true}).modal.okButtonProps.disabled,false)
})
test('税点预览使用精确整数运算、到分四舍五入，与后端范围一致',()=>{
 const calc=load('../frontend/src/modules/quote/invoice-tax.ts').previewInvoiceTax
 assert.equal(calc('100.00','6.35'),'6.35')
 assert.equal(calc('0.10','5'),'0.01')
 assert.equal(calc('99999999999999.99','0.01'),'10000000000.00')
 for(const rate of ['-1','100.01','1.234','NaN',''])assert.equal(calc('100',rate),undefined)
 assert.equal(calc('100','100'),'100.00')
})

test('合同预览先按行到分，再汇总算税，与报价和后端一致',()=>{
 const {contractTotals}=load('../frontend/src/modules/contract/contract-totals.ts',{'../quote/invoice-tax':load('../frontend/src/modules/quote/invoice-tax.ts')})
 const value=contractTotals([{单价:'0.0050',数量:'1.000'},{单价:'0.0050',数量:'1.000'}],'50')
 assert.equal(value.subtotal,'0.02');assert.equal(value.tax,'0.01');assert.equal(value.total,'0.03')
 const normal=contractTotals([{单价:'33.3333',数量:'3.000'}],'8')
 assert.equal(normal.subtotal,'100.00');assert.equal(normal.tax,'8.00');assert.equal(normal.total,'108.00')
})
test('含税货款反算税额，不对含税金额重复加税',()=>{
 const calc=load('../frontend/src/modules/quote/invoice-tax.ts').previewInvoiceTax
 assert.equal(calc('110.00','10',true),'10.00')
 assert.equal(calc('10000','10',true),'909.09')
 assert.equal(calc('0.01','100',true),'0.01')
 assert.equal(calc('106.35','6.35',true),'6.35')
 assert.equal(calc('100','0',true),'0.00')
 assert.equal(calc('110','10',false),'11.00')
})
test('含税单价仅展示内含税额并提交标记',async()=>{
 const h=harness({included:true,rate:'10'})
 assert.match(h.html,/其中税额/)
 assert.match(h.html,/90.91/)
 assert.equal((await h.save()).payload.price_includes_tax,true)
})
