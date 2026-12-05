import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
const require = createRequire(new URL('../frontend/package.json',import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/modules/agent/capabilityDescriptions.ts',import.meta.url),'utf8')
const { outputText }=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ESNext}})
const { CAPABILITY_DESCRIPTIONS, capabilityDescription }=await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
const catalog=JSON.parse(readFileSync(process.argv[2],'utf8')).admin
assert.equal(Object.keys(CAPABILITY_DESCRIPTIONS).length,catalog.length)
for(const t of catalog){assert.ok(CAPABILITY_DESCRIPTIONS[t.name],t.name);const text=capabilityDescription(t.name);assert.ok(!/[A-Za-z_`*{}]|数据库|字段|参数|口径/.test(text),text)}
assert.match(capabilityDescription('create_quote_draft'),/指定商机/)
assert.match(capabilityDescription('create_quote_draft'),/确认后才创建/)
assert.match(capabilityDescription('create_quote_draft'),/不会自动发送或提交审批/)
assert.match(capabilityDescription('list_my_followup_customers'),/不代表全部客户/)
assert.match(capabilityDescription('explain_quote_blocker'),/暂不支持/)
assert.ok(!capabilityDescription('unknown_internal_id').includes('unknown_internal_id'))
const dialog=readFileSync(new URL('../frontend/src/modules/agent/AgentCapabilityDialog.tsx',import.meta.url),'utf8')
assert.ok(!dialog.includes('tool.description'))
assert.ok(dialog.includes('content={capabilityDescription(tool.name)}'))
if(process.argv[3])writeFileSync(process.argv[3],JSON.stringify({passed:true,descriptions:CAPABILITY_DESCRIPTIONS},null,2))
console.log('PASS: 29项均有业务说明，无内部字段/英文规则，未知工具安全兜底，关键能力边界保留')
