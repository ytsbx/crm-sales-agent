import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')
function loadTs(path, mocks) {
  const exports = {}
  const js = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  runInNewContext(js, { exports, require: name => Object.hasOwn(mocks, name) ? mocks[name] : require(name) })
  return exports
}
const money = loadTs('../frontend/src/shared/components/money.ts', {})
const numbers = loadTs('../frontend/src/shared/number-input.ts', {})
const labels = loadTs('../frontend/src/shared/sku-label.ts', {})
const preview = loadTs('../frontend/src/modules/quote/quoteLinePreview.ts', {})
function component({ business = {}, applicable = {} } = {}) {
  const ready = data => ({ data, isPending: false, isError: false })
  const queries = []
  const mod = loadTs('../frontend/src/modules/quote/QuoteItemPrices.tsx', {
    '@tanstack/react-query': { useQuery: options => {
      queries.push(options)
      return options.queryKey[0] === 'quote-item-business-prices'
        ? { ...ready({ factory_price: 100, cost_price: 0, cost_price_visible: true }), ...business }
        : { ...ready({ status: 'ok', source: 'customer_specific', currency: 'CNY', unit_price: 90.1234, unit_price_exact: '90.1234' }), ...applicable }
    } },
    '@douyinfe/semi-ui': {
      Input: props => React.createElement('input', { ...props, readOnly: true }),
      Image: props => React.createElement('img', props),
    },
    '../../shared/api/pricing': { getBusinessPrices() {}, lookupPrice() {} },
    '../../shared/components/money': money,
    '../../shared/number-input': numbers,
    '../../shared/sku-label': labels,
    './quoteLinePreview': preview,
    '../../shared/store/auth': { useAuthStore: selector => selector({user:{id:7}}) },
  })
  const render = props => renderToStaticMarkup(React.createElement(mod.default, {
    sku: { id: 1, name: '商品', sku_code: 'SKU-1' }, customerId: 5, quantity: '1', onChange() {}, ...props,
  }))
  return { ...mod, render, queries }
}

test('三个价格同时显示；明确零成本保留，默认报价使用精确专属价', () => {
  const html = component().render()
  assert.match(html, /基本售价/)
  assert.match(html, /客户特殊价/)
  assert.match(html, /成本价/)
  assert.doesNotMatch(html, /只读/)
  assert.match(html, /¥0\.00/)
  assert.match(html, /value="90\.1234"/)
  assert.match(html, /has-special/)
  assert.match(component({applicable:{data:{status:'ok', source:'customer_specific', currency:'CNY', unit_price_exact:'0'}}}).render(), /客户特殊价/)
})
test('手填、历史报价和主动清空都不会被异步默认价覆盖', () => {
  for (const value of ['77.7777', '0', '']) {
    assert.match(component().render({value}), new RegExp(`value="${value}"`))
  }
})
test('没有适用专属价时隐藏该栏，并带入基本售价', () => {
  const html = component({applicable:{data:{status:'ok',source:'general',currency:'CNY',unit_price:100,unit_price_exact:'100.0000'}}}).render()
  assert.doesNotMatch(html, /客户特殊价|无适用专属价/)
  assert.doesNotMatch(html, /has-special/)
  assert.match(html, /value="100"/)
})
test('无图片和未维护价格不伪装成零', () => {
  const html = component({business:{data:{}},applicable:{data:{status:'pending',source:null}}}).render()
  assert.match(html, /暂无图片/)
  assert.match(html, /未维护/)
  assert.doesNotMatch(html, /¥0\.00/)
  assert.match(html, /value=""/)
})
test('无效数量不请求适用价；查询键包含客户、SKU、数量和操作者', () => {
  const h = component()
  h.render({ quantity: '1.2345' })
  assert.equal(h.queries[1].enabled, false)
  h.render({ quantity: '10.125' })
  assert.deepEqual(Array.from(h.queries.at(-1).queryKey), ['quote-item-applicable-price',7,5,1,'10.125'])
})
test('价格读取失败提供重试，非人民币不自动带入报价', () => {
  assert.match(component({business:{isError:true,error:new Error("读取失败")},applicable:{isError:true,error:new Error("读取失败")}}).render(), /重新读取价格/)
  const html = component({applicable:{data:{status:'ok',source:'customer_specific',currency:'USD',unit_price_exact:'90'}}}).render()
  assert.match(html, /仅支持人民币/)
  assert.match(html, /value=""/)
})
test('下拉只保留SKU名称与编码，缺SKU名时回退产品名', () => {
  const { quoteSkuLabel } = loadTs('../frontend/src/shared/sku-label.ts', {})
  assert.equal(quoteSkuLabel({id:1,name:'选中的型号',product_name:'重复系列',specification:'重复规格',sku_code:'ABC'}), '选中的型号（ABC）')
  assert.equal(quoteSkuLabel({id:2,product_name:'产品名',sku_code:'DEF'}), '产品名（DEF）')
})

test('自动带价只去多余尾零，不舍入真实精度或改变大额字符串', () => {
  for (const [raw, expected] of [['93.8000','93.8'],['93.8100','93.81'],['93.8123','93.8123'],['1000.0000','1000'],['0.0000','0'],['999999999999.9999','999999999999.9999']]) {
    const html=component({applicable:{data:{status:'ok',source:'general',currency:'CNY',unit_price_exact:raw}}}).render()
    assert.ok(html.includes(`value="${expected}"`), `${raw} should display ${expected}`)
  }
})
