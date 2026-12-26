import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const { QueryClient, QueryObserver } = require('@tanstack/react-query')
const scripts = {}
for (const name of ['SettingsPage', 'AuditLogPanel']) {
  const source = readFileSync(new URL(`../frontend/src/modules/settings/${name}.tsx`, import.meta.url), 'utf8')
  scripts[name] = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
}

// 模拟组件输入与下拉操作，用实际查询参数核对请求。
function panel(name, tab = 'audit', can = () => true) {
  const queries = {}, state = [], users = [], logs = []
  let cursor, tree
  const jsx = (type, props) => ({ type, props })
  const components = new Proxy({}, { get: (_, key) => key })
  const mocks = {
    'react/jsx-runtime': { jsx, jsxs: jsx },
    react: { useRef: () => ({}), useEffect() {}, useState(initial) {
      const i = cursor++
      if (!(i in state)) state[i] = initial
      return [state[i], value => { state[i] = value }]
    } },
    'react-router-dom': { useSearchParams: () => [new URLSearchParams({ tab })] },
    '@tanstack/react-query': { useMutation: () => ({}), useQueryClient: () => ({}), useQuery(query) {
      queries[query.queryKey[0]] = query
      return {}
    } },
    '../../shared/hooks/permissions': { usePermissions: () => ({ can, isAdmin: false }) },
    '../../shared/store/auth': { useAuthStore: fn => fn({ user: { id: 11 } }) },
    '../../shared/components/NotePromptModal': { useNotePrompt: () => ({}) },
    '../../shared/components/EmptyState': { emptyTextNode: () => '' },
    '../../shared/api/client': { ApiError: Error },
    '../../shared/setting-labels': { settingLabel: k => k, settingDescription: k => k },
    '../../shared/audit-labels': { auditActionLabel: k => k },
    '../../shared/api/analytics': { listAuditLogs: async params => { logs.push(params); return { items: [] } } },
    '../../shared/api/system': { listUsers: async params => {
      users.push(params)
      const items = params.page === 1 ? Array.from({ length: 200 }, (_, id) => ({ id, name: '员工' }))
        : [{ id: 201, status: 'archived', username: '历史员工' }]
      return { items, total: 201 }
    } },
  }
  const exports = {}
  runInNewContext(scripts[name], { exports, Date, require: id => mocks[id] ?? components })
  function render() {
    cursor = 0
    tree = exports.default({ active: true, viewerId: 11 })
    return Object.keys(queries).filter(key => queries[key].enabled !== false)
  }
  function find(label, node) {
    if (Array.isArray(node)) return node.map(child => find(label, child)).find(Boolean)
    if (!node?.props) return
    const { props } = node
    if ([props.placeholder, props.children, node.type].includes(label)) return props
    if (props.children) return find(label, props.children)
  }
  return { render, queries, find: label => find(label, tree), users, logs }
}

test('settings loads only the selected tab and editor dependencies', () => {
  for (const tab of ['audit', 'notifications', 'profile']) {
    assert.deepEqual(panel('SettingsPage', tab).render(), [])
  }
  assert.deepEqual(panel('SettingsPage', 'roles').render(), ['settings-roles'])
  assert.deepEqual(panel('SettingsPage', 'departments').render(), ['settings-departments'])
  const page = panel('SettingsPage', 'users')
  assert.deepEqual(page.render(), ['settings-users', 'settings-departments'])
  page.find('新建用户').onClick()
  assert.deepEqual(page.render(), ['settings-users', 'settings-roles', 'settings-departments'])
})

test('audit operator options are lazy, paginated and limited to accounts allowed to read users', async () => {
  const limited = panel('AuditLogPanel', 'audit', code => code === 'audit:view')
  assert.deepEqual(limited.render(), ['audit-logs'])
  assert.equal(limited.find('全部操作人'), undefined)
  assert.ok(limited.find('中文可搜对象、人名、编号'))
  for (const permission of ['user:manage', 'customer:assign', 'lead:assign']) {
    const page = panel('AuditLogPanel', 'audit', code => [permission, 'audit:view'].includes(code))
    assert.deepEqual(page.render(), ['audit-logs'])
    page.find('全部操作人').onDropdownVisibleChange(true)
    assert.ok(page.render().includes('audit-operator-options'))
    const options = await page.queries['audit-operator-options'].queryFn({ signal: new AbortController().signal })
    assert.deepEqual(page.users.map(q => q.page), [1, 2])
    assert.ok(page.users.every(q => !q.omit_archived))
    assert.equal(options.at(-1).label, '历史员工')
    page.find('全部操作人').onChange(201)
    page.find('全部操作人').onDropdownVisibleChange(false)
    assert.deepEqual(page.render(), ['audit-logs'])
    await page.queries['audit-logs'].queryFn()
    assert.equal(page.logs[0].operator_id, 201)
  }
})

test('one date selection issues one audit request, preserves inputs and resets pagination', async () => {
  const page = panel('AuditLogPanel')
  page.render()
  page.find('Table').pagination.onPageChange(3)
  page.render()
  const dates = [new Date(2026, 11, 23), new Date(2026, 11, 24)]
  const original = dates.map(d => d.getTime())
  page.find('DatePicker').onChange(dates)
  const options = () => { page.render(); return page.queries['audit-logs'] }
  const client = new QueryClient()
  const observer = new QueryObserver(client, options())
  const stop = observer.subscribe(() => {})
  await new Promise(resolve => setImmediate(resolve))
  observer.setOptions(options())
  assert.equal(page.logs.length, 1)
  assert.equal(page.logs[0].page, 1)
  assert.equal(page.logs[0].start, new Date(2026, 11, 23).toISOString())
  assert.equal(page.logs[0].end, new Date(2026, 11, 24, 23, 59, 59, 999).toISOString())
  assert.deepEqual(dates.map(d => d.getTime()), original)
  stop()
  client.clear()
  for (const empty of [undefined, null, [], [dates[0]], [dates[0], null], [dates[0], new Date(NaN)]]) {
    page.find('DatePicker').onChange(empty)
    await options().queryFn()
    assert.equal(page.logs.at(-1).start, undefined)
    assert.equal(page.logs.at(-1).end, undefined)
  }
})
