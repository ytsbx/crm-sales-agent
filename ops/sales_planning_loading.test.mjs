import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
function load(file, mocks) {
  const source = readFileSync(new URL(`../frontend/src/modules/analytics/${file}`, import.meta.url), 'utf8')
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  })
  const exports = {}
  runInNewContext(outputText, { exports, URLSearchParams, require: id => mocks[id] ?? {} })
  return exports
}

function render(tab, id = 8, can = () => true, week = '2027-01-02') {
  const calls = []
  let params = new URLSearchParams({ week })
  const jsx = (type, props) => ({ type, props })
  const signal = new AbortController().signal
  const api = { get(path, params, options) {
    assert.equal(options.signal, signal)
    calls.push([path, { ...params }])
    if (path.endsWith('/my-goal')) return { user_id: id, target_amount: '100', known_amount: '10' }
    return { people: [{ id, name: '员工' }], plans: [], rows: [], departments: [], can_manage: false }
  } }
  const page = load('SalesPlanningPage.tsx', {
    './planning-api': load('planning-api.ts', { '../../shared/api/client': { api } }),
    'react/jsx-runtime': { jsx, jsxs: jsx },
    react: { useState: val => [val, () => {}] },
    'react-router-dom': { useSearchParams: () => [params, next => { params = next }] },
    '@tanstack/react-query': {
      useMutation: () => ({}), useQueryClient: () => ({}),
      useQuery({ queryFn, enabled }) {
        if (enabled === false) return {}
        const data = queryFn({ signal })
        if (params.get('week') === '2021-11-01') return { isError: true }
        return { data, isSuccess: true }
      },
    },
    '../../shared/components/money': { formatMoney: value => value },
    '../../shared/beijing-time': { formatBeijingDate: () => '2026-12-24' },
    '../../shared/store/auth': { useAuthStore: fn => fn({ user: { id } }) },
    '../../shared/hooks/permissions': { usePermissions: () => ({ can }) },
  })
  if (tab === 'weeks' && week === '2021-11-01') {
    const tree = page.default({ tab })
    const findDate = node => {
      if (Array.isArray(node)) return node.map(findDate).find(Boolean)
      if (!node?.props) return
      if (node.props['aria-label'] === '计划所在周') return node.props
      return findDate(node.props.children)
    }
    const date = findDate(tree)
    assert.equal(date?.value, week)
    date.onChange({ target: { value: '2026-12-24' } })
    page.default({ tab })
  } else if (tab === 'mine') page.PersonalGoal()
  else page.default({ tab, initialMonth: '2026-11' })
  return calls
}

test('task list requests just the signed-in user’s current goal', () => {
  assert.deepEqual(render('mine'), [['/sales-planning/my-goal', { period: '2026-12' }]])
  assert.deepEqual(render('mine', null), [])
})

test('weekly tab requests plans and staff together without the monthly report', () => {
  assert.deepEqual(render('weeks'), [['/sales-planning/weeks', { week_start: '2026-12-28', with_people: true }]])
  assert.deepEqual(render('weeks', 8, () => false), [])
})

test('weekly date stays editable after an out-of-range error and refetches a valid week', () => {
  assert.deepEqual(render('weeks', 8, () => true, '2021-11-01'), [
    ['/sales-planning/weeks', { week_start: '2021-11-01', with_people: true }],
    ['/sales-planning/weeks', { week_start: '2026-12-21', with_people: true }],
  ])
})

test('monthly tab still loads the selected period’s full summary without detail rows', () => {
  assert.deepEqual(render('goals'), [['/sales-planning/overview', { period: '2026-11', include_details: false }]])
})
