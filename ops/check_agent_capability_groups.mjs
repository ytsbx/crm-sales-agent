import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/modules/agent/capabilityGroups.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } })
const { groupAgentTools } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
const tool = (name, risk_level = 'L1') => ({ name, risk_level, label: name, description: name })
const input = [tool('search_customers'), tool('list_my_followup_customers'), tool('get_contact'),
  tool('get_customer_overview'), tool('compare_quote_versions'), tool('request_quote_approval', 'L3'),
  tool('get_approval_progress'), tool('create_task', 'L2'), tool('get_satisfaction_summary'), tool('future_tool')]
const groups = groupAgentTools(input)
assert.equal(groups.find((group) => group.title === '客户与跟进').tools.length, 5)
assert.deepEqual(groups.find((group) => group.title === '商机与审批').tools.map((row) => row.name),
  ['request_quote_approval', 'get_approval_progress'])
assert.equal(groups.find((group) => group.title === '其他操作').tools[0], input.at(-1))
assert.deepEqual(groups.flatMap((group) => group.tools).map((row) => row.name).sort(), input.map((row) => row.name).sort())
assert.equal(groups.flatMap((group) => group.tools).find((row) => row.name === 'request_quote_approval').risk_level, 'L3')
assert.equal(groups.flatMap((group) => group.tools).find((row) => row.name === 'create_task').risk_level, 'L2')
assert.ok(!groupAgentTools(input.filter((row) => row.name !== 'get_satisfaction_summary')).some((group) => group.title === '回款与评价'))
assert.deepEqual(groupAgentTools([]), [])
console.log('PASS: 同类分组、审批标识、权限过滤、风险标识保留、未知工具可见、无重复遗漏')
