import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/modules/quote/WhatIfPanel.tsx', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const moneySource = readFileSync(new URL('../frontend/src/shared/components/money.ts', import.meta.url), 'utf8')
const money = {}
runInNewContext(ts.transpileModule(moneySource, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, { exports: money })

// Run the actual component and its event handlers; replace only hooks, API and UI dependencies.
function setup(unitCost = 1, versions = []) {
  const state = []
  let cursor = 0
  const exports = {}
  runInNewContext(compiled, {
    exports, module: { exports },
    require: (id) => {
      if (id === 'react') return {
        useMemo: (fn) => fn(),
        useState: (initial) => {
          const index = cursor++
          if (!(index in state)) state[index] = initial
          return [state[index], (value) => { state[index] = value }]
        },
      }
      if (id === '@tanstack/react-query') return { useQuery: () => ({ data: { versions } }) }
      if (id === '@douyinfe/semi-ui') return Object.fromEntries(['Button', 'Input', 'Slider', 'Table', 'Tag', 'Toast'].map((name) => [name, name]))
      if (id.endsWith('/SectionCard')) return { default: 'SectionCard' }
      if (id.endsWith('/HelpTip')) return { default: 'HelpTip' }
      if (id.endsWith('/money')) return money
      if (id.endsWith('/api/quote')) return {}
      return require(id)
    },
  })
  return () => {
    cursor = 0
    const tree = exports.default({ quoteId: 1, versionId: 1, items: [{ quantity: 10000, quoted_price: 1.2345, cost_snapshot: unitCost }] })
    const nodes = []
    const walk = (node) => {
      if (Array.isArray(node)) return node.forEach(walk)
      if (node && typeof node === 'object' && node.props) { nodes.push(node); walk(node.props.children) }
    }
    walk(tree)
    return {
      slider: nodes.find((node) => node.type === 'Slider').props,
      input: nodes.find((node) => node.type === 'Input').props,
      button: (label) => nodes.find((node) => node.type === 'Button' && node.props.children === label)?.props,
      save: (index) => nodes.filter((node) => node.type === 'Button' && Array.isArray(node.props.children) && node.props.children[0] === '记为方案 ')[index].props.onClick(),
      scenarios: () => nodes.find((node) => node.type === 'Table' && node.props.rowKey === 'label').props,
    }
  }
}

test('four-decimal baseline and saved scenario keep amount and profit', () => {
  const render = setup()
  let view = render()
  assert.equal(view.input.value, '1.2345')
  assert.equal(view.slider.step, 0.0001)
  assert.equal(view.slider.tipFormatter(1.2345), '¥1.2345')
  view.save(0)
  view = render()
  const row = view.scenarios().dataSource[0]
  assert.equal(row.price, 1.2345)
  assert.ok(Math.abs(row.amount - 12345) < 1e-8)
  assert.ok(Math.abs(row.profit - 2345) < 1e-8)
  assert.equal(view.scenarios().columns.find((col) => col.dataIndex === 'price').render(row.price), '¥1.2345')
})

test('slider, manual input, scenarios and reset use the same four-decimal price', () => {
  const render = setup()
  render().slider.onChange(1.2346)
  let view = render()
  assert.equal(view.input.value, '1.2346')
  view.save(1)
  assert.equal(render().scenarios().dataSource[1].price, 1.2346)
  render().input.onChange('1.23456')
  view = render()
  assert.equal(view.input.value, '1.2346')
  view.button('重置到当前价').onClick()
  assert.equal(render().input.value, '1.2345')
})

test('unknown cost remains unknown in saved four-decimal scenario', () => {
  const render = setup(null)
  render().save(0)
  const row = render().scenarios().dataSource[0]
  assert.equal(row.price, 1.2345)
  assert.equal(row.profit, null)
  assert.equal(row.margin, null)
})

test('slider range stays usable when suggested price is far above current price', () => {
  // 当前价 1 元、建议价 90 元：旧实现把 max 拉到 99，1 元附近只剩不到 1% 行程。
  // 现在滑杆上限最多收到当前价的 1.5 倍，基准线仍单独显示建议价。
  const version = {
    version_id: 1,
    version_no: 2,
    unit_cost: 9.53,
    unit_price: 1,
    unit_floor: 9.53,
    unit_standard: 90,
    unit_recommended: 90,
  }
  const view = setup(9.53, [version])()
  assert.equal(view.input.value, '1')
  assert.ok(view.slider.max <= 1.5 + 1e-9, `max=${view.slider.max}`)
  assert.ok(view.slider.max >= 1.15, `max=${view.slider.max}`)
  const fraction = (1 - view.slider.min) / (view.slider.max - view.slider.min)
  assert.ok(fraction > 0.2, `thumb at ${fraction}`)
})
