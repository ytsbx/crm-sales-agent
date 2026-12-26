import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')

function component(path, mocks) {
  const source = readFileSync(new URL(`../frontend/src/${path}.tsx`, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  })
  const exports = {}
  runInNewContext(outputText, { exports, require: id => mocks[id] ?? require(id) })
  return exports
}

function monthlyView() {
  const state = []
  let cursor, response, request
  const mocks = {
    react: { useEffect() {}, useState(initial) {
      const i = cursor++
      if (!(i in state)) state[i] = initial
      return [state[i], value => { state[i] = value }]
    } },
    '@douyinfe/semi-ui': { Table: 'table', Tabs: { TabPane: 'tab' }, Button: 'button', Input: 'input' },
    '@douyinfe/semi-icons': {},
    'react-router-dom': { useSearchParams: () => [new URLSearchParams()] },
    '@tanstack/react-query': { useQuery(options) { request = options.queryFn({}); return response } },
    '../../shared/api/client': { api: { get: (url, params) => ({ url, params }) } },
    '../../shared/components/AppPagination': { useRememberedPageSize: () => [20, () => {}] },
    '../../shared/components/money': { formatMoney: String },
    './verification': {},
    './jst-orders.css': {},
  }
  mocks['../../shared/components/EmptyState'] = component('shared/components/EmptyState', mocks)
  const Page = component('modules/order/JstReceivables', mocks).default
  function render(result) {
    cursor = 0
    response = result
    const children = Page({ canViewOrder: true }).props.children
    return { children, table: children.find(child => child?.type === 'table'), request }
  }
  render({}).children.find(child => child?.type === mocks['@douyinfe/semi-ui'].Tabs).props.onChange('monthly')
  return render
}

test('月结查看订单时切换表格实例，等待明细时不沿用汇总行', () => {
  const render = monthlyView()
  const group = { key: 'buyer:601', name: '客户甲', amount: '100.00', count: 1 }
  const summary = render({ data: { groups: [group], items: [] } }).table
  const action = summary.props.columns.find(column => column.title === '操作').render(null, group)
  assert.equal(action.props.children, '查看订单')
  action.props.onClick()
  const { table, request } = render({ isLoading: true })
  assert.equal(request.url, '/receivables/jst')
  assert.equal(request.params.ledger_tab, 'monthly')
  assert.equal(request.params.group_key, group.key)
  // Semi 在更新列后才刷新行缓存，rowKey 不同不能阻止复用旧表格。
  assert.notEqual(table.key, summary.key)
  assert.equal(table.props.dataSource.length, 0)
  assert.equal(table.props.empty, null)
  const issueColumn = table.props.columns.find(col => col.dataIndex === 'issues')
  assert.equal(issueColumn.render(undefined, group), '—')
  const order = { jst_order_id: '61', issues: [], batches: [] }
  const loaded = render({ data: { items: [order] } }).table
  assert.equal(loaded.props.dataSource[0], order)
})

test('月结汇总成功返回空列表时不误报失败，真实请求失败仍需提示', () => {
  const render = monthlyView()
  const empty = render({ data: { groups: [], items: [] } }).table.props.empty.props
  assert.doesNotMatch(empty.title, /失败/)
  assert.match([empty.title, empty.hint].join(' '), /暂无|没有/)
  const failed = render({ error: { message: '请求超时' } }).table.props.empty.props
  assert.match(failed.title, /失败/)
  assert.equal(failed.hint, '请求超时')
})

test('普通单只显示聚水潭金额核对结果，月结单单独显示财务状态', () => {
  const render = monthlyView()
  const { children } = render({ data: { groups: [], items: [] } })
  children.find(child => child?.props?.activeKey === 'monthly').props.onChange('all')
  const { table } = render({ data: { items: [] } })
  const status = table.props.columns.find(col => col.dataIndex === 'payment_status').render
  assert.equal(status('已付清'), '应付与已付相符')
  assert.equal(status('未结清'), '月结未结清')
  assert.equal(status('已结清').props.children, '月结已结清')
  assert.equal(status('历史未打标'), '月结历史未打标')
})
