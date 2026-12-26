import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
function compile(name) {
  const source = readFileSync(new URL('../frontend/src/modules/analytics/' + name + '.tsx', import.meta.url), 'utf8')
  return ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText
}
const page = compile('AnalyticsPage')
const board = compile('SalesBoard')

function render(scope, view, customers = true, id = 7) {
  const queries = []
  const user = { id, roles: [], permissions: customers ? ['customer:view'] : [], data_scope: scope }
  const jsx = (type, props) => ({ type, props })
  const mocks = {
    'react/jsx-runtime': { jsx, jsxs: jsx },
    'react-router-dom': { useSearchParams: () => [new URLSearchParams({ view })], useNavigate: () => {} },
    './PeriodFilter': { usePeriod: () => ({ start: '2026-12-01', end: '2026-12-25' }) },
    './SpecialOrders': { useSpecialOrders: () => ({}) },
    '../satisfaction/api': { surveyLinkRoles: [] },
    '../../shared/store/auth': { useAuthStore: f => f({ user }) },
    '../../shared/hooks/permissions': { usePermissions: () => ({ can: key => key !== 'customer:view' || customers }) },
    '@tanstack/react-query': { useQuery: opts => {
      if (opts.enabled !== false) queries.push(opts.queryKey)
      return { isPending: true }
    } },
  }
  function load(source) {
    const exports = {}
    runInNewContext(source, { exports, require: name => mocks[name] ?? {}, URLSearchParams })
    return exports
  }
  const { TeamOverview } = mocks['./SalesBoard'] = load(board)
  const tree = load(page).default()
  const team = []
  function inspect(node) {
    if (Array.isArray(node)) return node.forEach(inspect)
    if (node?.type === TeamOverview) TeamOverview()
    if (node?.props?.children === '团队概览') team.push(node)
    if (node?.props?.children) inspect(node.props.children)
  }
  inspect(tree)
  return { visible: team.length > 0, queries: queries.filter(k => k[0] === 'dashboard-team') }
}

test('经营概览不读取团队，部门和全公司账号进入团队页才读取', () => {
  for (const scope of ['department', 'department_and_sub', 'all']) {
    assert.deepEqual(render(scope, 'overview'), { visible: true, queries: [] })
    const team = render(scope, 'team')
    assert.equal(team.queries.length, 1)
    assert.notDeepEqual(team.queries, render(scope, 'team', true, 8).queries)
  }
})
test('本人范围或缺客户查看权限时，直接访问团队页也不读取团队', () => {
  for (const args of [['self', 'team'], ['all', 'team', false], [undefined, 'team']]) {
    assert.deepEqual(render(...args), { visible: false, queries: [] })
  }
})
