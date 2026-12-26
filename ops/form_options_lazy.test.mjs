import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const { QueryClient, QueryObserver } = require('@tanstack/react-query')

// 单独执行合同页的真实查询配置和下拉数据源，不加载页面组件或访问业务接口。
const source = readFileSync(new URL('../frontend/src/modules/contract/DocumentsPage.tsx', import.meta.url), 'utf8')
const file = ts.createSourceFile('DocumentsPage.tsx', source, ts.ScriptTarget.Latest, true)
const names = ['customerLocked', 'customersQuery', 'customerOptions', 'genQuotesQuery', 'genVersionsQuery', 'contractOaFieldsQuery']
const declarations = []
function visit(node) {
  if (ts.isVariableDeclaration(node) && names.includes(node.name.getText(file))) {
    declarations.push('const ' + node.getText(file))
  }
  ts.forEachChild(node, visit)
}
visit(file)
const js = ts.transpileModule([...declarations, '({' + names.join(',') + '})'].join(';\n'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022 },
}).outputText

function form(state = {}) {
  return runInNewContext(js, {
    currentUserId: 7, uploadVisible: false, uploadForm: {}, customerKeyword: '',
    originRow: null, savedNewContract: null,
    useQuery: options => options,
    getContractOaFieldOptions: () => ({}),
    optionsWithCodeOnDuplicate: (rows, label, value) => rows.map(row => ({ label: label(row), value: value(row) })),
    ...state,
  })
}

test('合同列表不请求客户，打开、搜索和再次打开时按当前条件读取', async () => {
  const calls = []
  const client = new QueryClient()
  const options = state => form({ ...state, listCustomers: async query => {
    calls.push([query.keyword, query.page, query.page_size])
    return { items: [] }
  } }).customersQuery
  const observer = new QueryObserver(client, options({}))
  const stop = observer.subscribe(() => {})
  try {
    assert.equal(calls.length, 0)
    observer.setOptions(options({ uploadVisible: true }))
    await new Promise(setImmediate)
    observer.setOptions(options({ uploadVisible: true, customerKeyword: '上海' }))
    await new Promise(setImmediate)
    observer.setOptions(options({ customerKeyword: '上海' }))
    await client.invalidateQueries({ queryKey: ['contract-customers'] })
    assert.deepEqual(calls, [['', 1, 50], ['上海', 1, 50]])
    observer.setOptions(options({ uploadVisible: true }))
    await new Promise(setImmediate)
    assert.deepEqual(calls.at(-1), ['', 1, 50])
    assert.equal(calls.length, 3)
  } finally {
    stop()
    client.clear()
  }
})

test('从原合同发起审批保留原客户和报价版本，保存后重试继续加载审批模板', () => {
  const uploadForm = { customer_id: 321, quote_id: 87, quote_version_id: 91 }
  const originRow = { ...uploadForm, customer_name: '原客户' }
  const page = form({ uploadVisible: true, uploadForm, originRow })
  assert.equal(page.customersQuery.enabled, false)
  assert.equal(page.customerOptions[0].value, 321)
  assert.equal(page.customerOptions[0].label, '原客户')
  assert.equal(page.genQuotesQuery.enabled, true)
  assert.equal(page.genQuotesQuery.queryKey[1], 321)
  assert.equal(page.genVersionsQuery.enabled, true)
  assert.equal(page.genVersionsQuery.queryKey[1], 87)
  assert.equal(page.contractOaFieldsQuery.enabled, true)
  const retry = form({ uploadVisible: true, uploadForm, savedNewContract: originRow })
  assert.equal(retry.customersQuery.enabled, false)
  assert.equal(retry.contractOaFieldsQuery.enabled, true)
})
