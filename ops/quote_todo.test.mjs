import assert from 'node:assert'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

/**
 * 报价「这一步还差什么」清单的判据单测。
 *
 * 主人 2026-10-13：把阻塞原因收成一个待办区，每项直接链接到处理位置。
 * 这份清单的价值全在**判得准**上：
 *   - 漏一项 → 用户又回到"自己找卡在哪"；
 *   - 编一项 → 用户去点了发现能点（或点了没用），就不信这个区了。
 * 所以这里把每个阶段的入口/出口都钉住，包括终态与"前面还没处理完"的组合。
 *
 * 手法照 `ops/blocked_hint.test.mjs`：直接编译前端 TS 在 vm 里跑，
 * 不用浏览器、不用测试框架。跑法：
 *   cd frontend && node --test ../ops/quote_todo.test.mjs
 */

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/shared/quote-todo.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

function load() {
  const exports = {}
  runInNewContext(compiled, { exports, module: { exports } })
  return exports
}

/** 已有明细的草稿，费用和主数据均已确认。 */
const base = {
  itemCount: 1,
  masterWarnings: [],
  freightUnconfirmedReason: null,
  approvalStatus: 'not_submitted',
  sentAt: null,
  acceptedAt: null,
  declinedAt: null,
  converted: false,
}

const keys = (todos) => todos.map((t) => t.key)

test('空草稿先录明细，录入后再提示确认运费', () => {
  const { quoteTodos, currentStage } = load()
  const empty = { ...base, itemCount: 0, freightUnconfirmedReason: '运费未确认' }
  const todos = quoteTodos(empty)
  assert.deepEqual(Array.from(keys(todos)), ['items_missing'])
  assert.equal(currentStage(todos), 'master')
  assert.equal(todos[0].action, '添加明细')
  assert.equal(currentStage(quoteTodos({ ...empty, itemCount: 1 })), 'cost')
  assert.equal(currentStage(quoteTodos({ ...empty, approvalStatus: 'pending', freightUnconfirmedReason: null })), 'approving')
})

test('成本缺项优先于已审批状态，并给出常驻提示的定位入口', () => {
  const { quoteTodos, currentStage, quoteActions } = load()
  const todos = quoteTodos({ ...base, approvalStatus: 'approved', costProblems: ['SKU-A：成本未维护'] })
  assert.equal(todos[0].key, 'cost_incomplete')
  assert.equal(todos[0].anchor, 'quote-cost-status')
  assert.ok(todos[0].reason.includes('SKU-A'))
  assert.equal(currentStage(todos), 'cost')
  assert.equal(quoteActions('cost').primary, null)
})

test('材料齐全的草稿：提示确认报价', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos(base)
  assert.deepEqual(keys(todos), ['submit_approval'])
  assert.equal(currentStage(todos), 'draft')
  assert.match(todos[0].reason, /点击「确认报价」/)
})

test('明细标记需审批时给出改价入口及确认报价步骤', () => {
  const { quoteTodos } = load()
  const [todo] = quoteTodos({ ...base, approvalItemCount: 1, approvalRequired: false })
  assert.equal(todo.key, 'submit_approval')
  assert.equal(todo.anchor, 'quote-items')
  assert.match(todo.reason, /1 条明细需审批/)
  assert.match(todo.reason, /调整单价.*确认报价.*校验送审条件/)

  const [wholeQuote] = quoteTodos({ ...base, approvalRequired: true })
  assert.match(wholeQuote.reason, /请核对单价和优惠/)
})

test('主数据未确认排在最前，且给出可跳转的锚点', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({ ...base, masterWarnings: ['SKU-A：（没有可引用的已确认主数据版本）'] })
  assert.deepEqual(keys(todos), ['master_unconfirmed', 'submit_approval'])
  assert.equal(currentStage(todos), 'master', '主数据是准备阶段，必须先处理')
  assert.ok(todos[0].anchor, '每一项处理不了的事都要有去处，否则等于把问题换个地方放着')
  assert.ok(todos[0].reason.includes('1 条'), '要把"几条"说清，不能只说"有明细没确认"')
})

test('运费未确认单列一项，且理由直接用后端给的，不自己编', () => {
  const { quoteTodos, currentStage } = load()
  const reason = '尚未填写运费：请在「附加费用」里以「物流」类型填写已确认的实际运费金额。'
  const todos = quoteTodos({ ...base, freightUnconfirmedReason: reason })
  assert.deepEqual(keys(todos), ['freight_unconfirmed', 'submit_approval'])
  assert.equal(currentStage(todos), 'cost')
  assert.equal(todos[0].reason, reason, '前端不许自己造一套运费口径')
})

test('主数据与运费同时没处理：两项都在，且主数据在前（先有明细再谈费用）', () => {
  const { quoteTodos } = load()
  const todos = quoteTodos({
    ...base,
    masterWarnings: ['SKU-A：未确认'],
    freightUnconfirmedReason: '尚未确认运费',
  })
  assert.deepEqual(keys(todos), ['master_unconfirmed', 'freight_unconfirmed', 'submit_approval'])
})

test('审批中：提示等审批 + 可撤回，且不再提示提交', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({ ...base, approvalStatus: 'pending' })
  assert.deepEqual(keys(todos), ['approval_pending'])
  assert.equal(currentStage(todos), 'approving')
  assert.equal(todos[0].action, '撤回审批')
})

test('审批被拒：引导新建版本（这一版已经不可改）', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({ ...base, approvalStatus: 'rejected' })
  assert.deepEqual(keys(todos), ['approval_rejected'])
  assert.equal(currentStage(todos), 'rejected')
  assert.equal(todos[0].action, '新建版本')
})

test('审批已通过：提示发出报价后确认', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({ ...base, approvalStatus: 'approved' })
  assert.deepEqual(keys(todos), ['send_to_customer'])
  assert.equal(currentStage(todos), 'approved')
  assert.equal(todos[0].action, '确认已发给客户')
  assert.equal(todos[0].reason, '通过企微或邮件等渠道发送本版报价后，请点击「确认已发给客户」')
})

test('已发送未答复：等客户，不再提示发送', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({
    ...base,
    approvalStatus: 'approved',
    sentAt: '2026-10-13T02:00:00+00:00',
  })
  assert.deepEqual(keys(todos), ['await_customer'])
  assert.equal(currentStage(todos), 'sent')
})

test('客户已接受：提示线下大货和定制订单的 CRM 下单入口', () => {
  const { quoteTodos, currentStage } = load()
  const todos = quoteTodos({
    ...base,
    approvalStatus: 'approved',
    sentAt: '2026-10-13T02:00:00+00:00',
    acceptedAt: '2026-10-13T03:00:00+00:00',
  })
  assert.deepEqual(keys(todos), ['record_in_jst'])
  assert.equal(currentStage(todos), 'accepted')
  assert.equal(todos[0].action, null)
  assert.match(todos[0].reason, /线下大货和定制订单.*CRM 下单.*收货信息.*店铺/)
})

test('客户已拒绝：终态，不再提示任何推进动作', () => {
  const { quoteTodos, currentStage, stageProgress } = load()
  const todos = quoteTodos({
    ...base,
    sentAt: '2026-10-13T02:00:00+00:00',
    declinedAt: '2026-10-13T03:00:00+00:00',
  })
  assert.deepEqual(keys(todos), ['declined'])
  assert.equal(currentStage(todos), 'declined')
  assert.equal(stageProgress('declined'), null, '终态不该出现在进度条里')
})

test('已转订单：终态，引导去订单页', () => {
  const { quoteTodos, currentStage, stageProgress } = load()
  const todos = quoteTodos({
    ...base,
    approvalStatus: 'approved',
    sentAt: '2026-10-13T02:00:00+00:00',
    acceptedAt: '2026-10-13T03:00:00+00:00',
    converted: true,
  })
  assert.deepEqual(keys(todos), ['converted'])
  assert.equal(currentStage(todos), 'converted')
  assert.equal(stageProgress('converted'), null)
})

test('终态优先于未处理的提醒：已拒绝的单不该还在喊"去确认主数据"', () => {
  const { quoteTodos } = load()
  const todos = quoteTodos({
    ...base,
    declinedAt: '2026-10-13T03:00:00+00:00',
    masterWarnings: ['SKU-A：未确认'],
    freightUnconfirmedReason: '尚未确认运费',
  })
  // 提醒仍然列出（历史事实，页面别的地方也在显示），但**第一项必须是终态**
  assert.equal(todos[todos.length - 1].key, 'declined')
  assert.equal(todos[0].key, 'master_unconfirmed')
})

test('每一项都必须写清来源，且 key 不重复（渲染要按 key 去重）', () => {
  const { quoteTodos } = load()
  const cases = [
    base,
    { ...base, masterWarnings: ['x'] },
    { ...base, freightUnconfirmedReason: 'y' },
    { ...base, approvalStatus: 'pending' },
    { ...base, approvalStatus: 'rejected' },
    { ...base, approvalStatus: 'approved' },
    { ...base, approvalStatus: 'approved', sentAt: 's' },
    { ...base, approvalStatus: 'approved', sentAt: 's', acceptedAt: 'a' },
    { ...base, declinedAt: 'd' },
    { ...base, converted: true },
  ]
  for (const input of cases) {
    const todos = quoteTodos(input)
    assert.ok(todos.length > 0, `每个状态都该有话说：${JSON.stringify(input)}`)
    const seen = new Set()
    for (const todo of todos) {
      assert.ok(todo.source && todo.source.trim(), `缺 source：${todo.key}`)
      assert.ok(todo.reason && todo.reason.trim(), `缺 reason：${todo.key}`)
      assert.ok(!seen.has(todo.key), `key 重复：${todo.key}`)
      seen.add(todo.key)
    }
  }
})

test('进度：拿得到"第几步/共几步"，且推进阶段都在表里', () => {
  const { stageProgress, STAGE_ORDER } = load()
  assert.deepEqual(stageProgress('master'), { step: 1, total: STAGE_ORDER.length })
  assert.deepEqual(stageProgress('accepted'), { step: 7, total: STAGE_ORDER.length })
  assert.equal(stageProgress(null), null)
})

test('按钮分层：每个阶段的主动作唯一，且与"下一步"一致', () => {
  const { quoteActions } = load()
  // 推进阶段的主动作：由阶段推出，页面只消费，不自己判
  const expected = {
    draft: '确认报价',
    rejected: '新建版本',
    approved: '确认已发给客户',
    sent: '记录客户反馈',
  }
  for (const [stage, label] of Object.entries(expected)) {
    const actions = quoteActions(stage)
    assert.ok(actions.primary, `${stage} 该有主动作`)
    assert.equal(actions.primary.label, label, `${stage} 的主动作文案`)
  }
})

test('按钮分层：准备阶段没有页面级主动作（该去处理的是明细里的锚点）', () => {
  const { quoteActions } = load()
  for (const stage of ['master', 'cost', 'accepted']) {
    assert.equal(
      quoteActions(stage).primary,
      null,
      `${stage} 的主动作在页面内容里（待办项带 anchor），顶部不该硬塞一个按钮`,
    )
  }
})

test('按钮分层：终态不再突出任何推动作', () => {
  const { quoteActions } = load()
  assert.equal(quoteActions('converted').primary, null, '已转订单不该还劝用户点下一步')
})

test('审批中等待，撤回和再次发送都作为次要操作', () => {
  const { quoteActions } = load()
  assert.equal(quoteActions('approving').primary, null)
  assert.deepEqual(Array.from(quoteActions('approving').secondary, action => action.label), ['撤回审批'])
  assert.deepEqual(Array.from(quoteActions('sent').secondary, action => action.label), ['登记再次发送'])
})

test('按钮分层：收起的是低频入口，且不含任何推进动作', () => {
  const { SECONDARY_ACTIONS } = load()
  const pushing = ['确认报价', '确认已发给客户', '转销售订单', '记录客户反馈']
  for (const label of pushing) {
    assert.ok(
      !SECONDARY_ACTIONS.includes(label),
      `「${label}」是推进动作，不能收进"更多操作"，否则用户又找不到下一步`,
    )
  }
  assert.ok(SECONDARY_ACTIONS.includes('新建版本'), '新建版本属于低频，应该收起来')
})

test('按钮分层：handler 不许为空串（页面靠它接线，空串会静默点不动）', () => {
  const { quoteActions } = load()
  const stages = ['draft', 'approving', 'rejected', 'approved', 'sent', 'accepted']
  for (const stage of stages) {
    const { primary, secondary } = quoteActions(stage)
    if (primary) assert.ok(primary.handler && primary.handler.trim(), `${stage} primary.handler 为空`)
    for (const item of secondary) {
      assert.ok(item.handler && item.handler.trim(), `${stage} secondary.handler 为空：${item.label}`)
    }
  }
})

test('分期金额：与后端 split_amounts 同一套算法（半分进偶数 + 末期补差）', () => {
  const { splitAmountsLikeBackend } = load()
  // 这些**期望值**是拿后端 `payment/service.split_amounts` 逐例跑出来的
  // （第九批问题 ⑤：修之前前端 `Math.round` 给 0.03/0.02，后端给 0.02/0.03）
  assert.deepEqual(splitAmountsLikeBackend(0.05, [0.5, 0.5]), [0.02, 0.03])
  // 原来的浮点乘法把 3.5 分算成 3.4999999999999996，误判为向下舍入。
  assert.deepEqual(splitAmountsLikeBackend(0.05, [0.7, 0.3]), [0.04, 0.01])
  assert.deepEqual(splitAmountsLikeBackend(100, [0.3, 0.7]), [30, 70])
  assert.deepEqual(splitAmountsLikeBackend(10080, [0.2, 0.3, 0.5]), [2016, 3024, 5040])
  assert.deepEqual(splitAmountsLikeBackend(0.06, [0.5, 0.5]), [0.03, 0.03])
  assert.deepEqual(splitAmountsLikeBackend(0.07, [0.5, 0.5]), [0.04, 0.03])
  assert.deepEqual(splitAmountsLikeBackend(0.02, [0.5, 0.5]), [0.01, 0.01])
  assert.deepEqual(
    splitAmountsLikeBackend(1, [0.333, 0.333, 0.334]),
    [0.33, 0.33, 0.34],
  )
})

test('分期金额：分出不大于 0 的期时返回 null（前后端都会拦）', () => {
  const { splitAmountsLikeBackend } = load()
  // 0.03 分 5×20%：前四期各 0.01，末期成了 -0.01 —— 实测后端会 422
  assert.equal(splitAmountsLikeBackend(0.03, [0.2, 0.2, 0.2, 0.2, 0.2]), null)
  assert.equal(splitAmountsLikeBackend(0, [0.5, 0.5]), null)
  assert.equal(splitAmountsLikeBackend(100, []), null)
  assert.equal(splitAmountsLikeBackend(100, [NaN, 0.5]), null)
  assert.equal(splitAmountsLikeBackend(100, [Infinity, 0.5]), null)
  assert.equal(splitAmountsLikeBackend(100, [-0.5, 1.5]), null)
})

test('分期金额：各期之和严格等于总额（不允许差一分钱）', () => {
  const { splitAmountsLikeBackend } = load()
  const cases = [
    [10080, [0.2, 0.3, 0.5]],
    [0.07, [0.5, 0.5]],
    [100, [0.333, 0.333, 0.334]],
    [999.99, [0.1, 0.2, 0.3, 0.4]],
  ]
  for (const [total, ratios] of cases) {
    const split = splitAmountsLikeBackend(total, ratios)
    assert.ok(split, `${total} 应能分出正数期`)
    const sum = split.reduce((a, b) => a + b, 0)
    assert.ok(
      Math.abs(sum - total) < 0.005,
      `${total} 的合计应等于总额，实际 ${sum}（${split.join('/')}）`,
    )
  }
})

test('exact installment preview preserves large totals and half-even cent tails', () => {
  const { splitAmountsExact } = load()
  assert.deepEqual(Array.from(splitAmountsExact('99999999999999.99', [0.5, 0.5])), ['50000000000000.00', '49999999999999.99'])
  assert.deepEqual(Array.from(splitAmountsExact('0.05', [0.5, 0.5])), ['0.02', '0.03'])
  assert.deepEqual(Array.from(splitAmountsExact('100.00', [0.3, 0.7])), ['30.00', '70.00'])
  assert.equal(splitAmountsExact('0.03', [0.2, 0.2, 0.2, 0.2, 0.2]), null)
})
