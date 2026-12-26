import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/modules/workbench/WorkbenchPage.tsx', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText

function render({ fail = false, summary = {}, trend = [], team = { is_team_view: false }, activities = [], taskView = true } = {}) {
  const calls = { completed: [], refreshed: [], queries: [], errors: [] }
  const task = { id: 7, title: '需确认的任务', due_at: new Date().toISOString(), priority: 'normal' }
  const jsx = (type, props) => ({ type, props: props ?? {} })
  const components = new Proxy({}, { get: (_, name) => name })
  const query = ({ queryKey }) => {
    calls.queries.push(queryKey[0])
    return {
      data: queryKey[0] === 'customer-margin' ? undefined : queryKey[0] === 'dashboard-tasks' ? [task]
        : queryKey[0] === 'dashboard-summary' ? summary
          : queryKey[0] === 'dashboard-trend' ? trend
          : queryKey[0] === 'dashboard-team' ? team
          : queryKey[0] === 'dashboard-activities' ? activities
            : queryKey[0] === 'workbench-opportunities' ? { items: [] } : [],
      refetch: async () => { calls.refreshed.push(queryKey[0]) },
    }
  }
  const mocks = {
    '../../shared/audit-labels': { AUDIT_ACTION_LABEL: JSON.parse(readFileSync(
      new URL('../backend/app/core/audit_action_labels.json', import.meta.url), 'utf8')) },
    'react/jsx-runtime': { jsx, jsxs: jsx },
    react: { useState: (value) => [value, () => {}] },
    '@tanstack/react-query': { useQuery: query, useQueryClient: () => ({ invalidateQueries: async () => {} }) },
    '@douyinfe/semi-ui': { ...Object.fromEntries(['Banner', 'Button', 'Checkbox', 'Pagination', 'Popconfirm', 'SideSheet', 'Tag'].map(name => [name, name])),
      Toast: { success() {}, error(message) { calls.errors.push(message) } } },
    'react-router-dom': { Link: 'Link', useNavigate: () => () => {} },
    '../../shared/components/AppPagination': { useRememberedPageSize: () => [20, () => {}] },
    '../../shared/store/auth': { useAuthStore: selector => selector({ user: { name: '测试用户' } }) },
    '../../shared/store/copilot': { useCopilotStore: selector => selector({ openWith() {} }) },
    '../../shared/hooks/permissions': { usePermissions: () => ({ can: code => code !== 'task:view' || taskView }) },
    // 「标签全家」：mock 必须覆盖 WorkbenchPage 实际用到的 beijing-time 全部导出。
    // 2026-11-17 教训：日期统一新增 formatBeijingWeekdayCN 后 mock 没跟上，
    // 调用即 TypeError（is not a function），两条用例连环红。
    '../../shared/beijing-time': {
      formatBeijingDate: () => '2026-10-19',
      formatBeijingClock: () => '12',
      formatBeijingTime: () => '12:00',
      formatBeijingDateTime: () => '2026-10-19 12:00',
      formatBeijingWeekdayCN: () => '周一',
    },
    '../../shared/components/money': {
      // 工作台卡片走 formatMoney(toTwoDecimals(...)) 两段；mock 只需形状对，
      // 金额长相不在本用例的断言范围内。漏了这两项会 TypeError（2026-12-01 CI 红）。
      toTwoDecimals: (value) => (typeof value === 'number' && Number.isFinite(value) ? value.toFixed(2) : value),
      formatMoney: (value, currency) => (value === null || value === undefined ? '-' : `${currency ?? ''}${value}`),
    },
    '../../shared/api/task': { completeTask: async id => {
      calls.completed.push(id)
      if (fail) throw new Error('完成失败')
    } },
  }
  const exports = {}
  runInNewContext(compiled, { exports, module: { exports }, require: name => mocks[name] ?? components, Date })
  const board = {}
  if (team?.is_team_view) {
    const boardSource = readFileSync(new URL('../frontend/src/modules/analytics/SalesBoard.tsx', import.meta.url), 'utf8')
    const code = ts.transpileModule(boardSource, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    }).outputText
    runInNewContext(code, { exports: board, module: { exports: board }, require: name => mocks[name] ?? components, Date })
  }
  return { tree: exports.default(), teamTree: board.TeamOverview?.(), calls }
}

function find(node, predicate) {
  if (!node || typeof node !== 'object') return undefined
  if (Array.isArray(node)) return node.map(child => find(child, predicate)).find(Boolean)
  if (predicate(node)) return node
  return find(node.props?.children, predicate)
}

for (const fail of [false, true]) {
  test(`workbench completion requires confirmation and refreshes after ${fail ? 'failure' : 'success'}`, async () => {
    const { tree, calls } = render({ fail })
    const gate = find(tree, node => node.type === 'Popconfirm' && find(node.props.children, child => child.type === 'Checkbox'))
    assert.ok(gate, 'today task checkbox must be protected by confirmation')
    const checkbox = find(gate.props.children, node => node.type === 'Checkbox')
    await checkbox.props.onChange?.({ target: { checked: true } })
    assert.equal(calls.completed.length, 0, 'opening confirmation must not complete')
    await gate.props.onCancel?.()
    assert.equal(calls.completed.length, 0, 'cancelling must not complete')
    await gate.props.onConfirm()
    assert.deepEqual(calls.completed, [7])
    assert.deepEqual(calls.refreshed.sort(), ['dashboard-summary', 'dashboard-tasks'])
    assert.equal(calls.errors.length, fail ? 1 : 0)
  })
}


test('workbench requests personal counts with the summary', () => {
  const apiSource = readFileSync(new URL('../frontend/src/shared/api/analytics.ts', import.meta.url), 'utf8')
  const script = ts.transpileModule(apiSource, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText
  const exports = {}
  const api = { get: (path, options) => ({ path, options }) }
  runInNewContext(script, { exports, require: () => ({ api }) })
  const { path, options } = exports.getDashboardSummary()
  assert.equal(path, '/dashboard/summary')
  assert.equal(options.personal_tasks_only, true)
  assert.equal(options.include_receivables, false)
})

test('workbench shows personal counts without a team request or a fallback to scoped totals', () => {
  const summary = { todo_count: 83, overdue_task_count: 12, my_todo_count: 15, my_overdue_task_count: 2 }
  const { tree, calls } = render({ summary })
  assert.ok(!calls.queries.includes('dashboard-team'))
  const card = tree => find(tree, node => node.props?.items?.some?.(item => item.label === '我的待办'))
    ?.props.items.find(item => item.label === '我的待办')
  assert.equal(card(tree).value, '15')
  assert.equal(card(tree).hint, '逾期 2 项')
  assert.equal(card(tree).tone, 'error')
  assert.equal(card(render({ summary: { my_todo_count: 0, my_overdue_task_count: 0 } }).tree).value, '0')
  assert.equal(card(render({ summary: { todo_count: 83 } }).tree).value, '—')
  assert.equal(card(render({ summary, taskView: false }).tree), undefined)
})

test('workbench uses JST monthly totals, preserves cents and distinguishes unverified sales', () => {
  const { tree } = render({ summary: {
    jst_month: { amount: 123.45, count: 2, missing: 3 },
    month_won_amount: 999, month_received_amount: 12.34, pending_unverified: 3,
    pending_receivable_amount: 40.25,
  } })
  const strip = find(tree, node => node.props?.items?.some?.(item => item.label === '本月销售业绩（截至昨日）'))
  const cards = strip.props.items
  const sales = cards.find(item => item.label === '本月销售业绩（截至昨日）')
  assert.equal(sales.value, '¥123.45')
  assert.match(sales.hint, /已计 2 笔.*3 笔待核/)
  assert.equal(sales.tone, 'warning')
  assert.match(sales.help, /出库单建单月/)
  assert.match(sales.help, /退款扣回原销售月/)
  assert.ok(!cards.some(item => item.label.includes('累计实付')))
  assert.doesNotMatch(JSON.stringify(sales), /40\.25|12\.34/)

})


test('supervisor sees JST orders, unassigned orders and complete shipment action labels', () => {
  const { tree, teamTree } = render({
    team: { is_team_view: true, data_scope: 'all', month_order_amount: '392.03',
      members: [{ user_id: 1, name: '测试', month_order_amount: '136.03' }],
      disabled_members: { month_order_amount: '38.00' }, unattributed_month_order_amount: '20.00' },
    activities: ['shipment_claim 记录', 'shipment_unknown 记录'].map((title, id) => ({ title, id, operator: '测试' })),
  })
  const strip = find(teamTree, node => node.props?.items?.some?.(item => item.label === '本月团队销售业绩'))
  assert.equal(strip.props.items.find(item => item.label === '本月团队销售业绩').value, 'CNY392.03')
  const rendered = JSON.stringify([tree, teamTree])
  for (const value of ['136.03', '38.00', '20.00', '出库单认领', 'shipment_unknown']) {
    assert.ok(rendered.includes(value), value)
  }
  assert.ok(!rendered.includes('发货 · ment'))
})
