import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { spawnSync } from 'node:child_process'
const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(new URL('../frontend/src/shared/components/money.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext } })
const { formatUnitPrice } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`)
const values = ['1.0000','2121.0000','33.3333','0.0001','0.0010','0.0000','-12.3400']
const result = spawnSync(process.argv[2], ['-c', `import json;from app.modules.agent.tools import _comparison_display;print(json.dumps([_comparison_display(x,'quoted_price') for x in ${JSON.stringify(values)}]))`], { cwd:new URL('../backend',import.meta.url), encoding:'utf8' })
assert.equal(result.status,0,result.stderr)
const backend = JSON.parse(result.stdout.trim())
const samples = values.map((value,i)=>({value,backend:backend[i],frontend:formatUnitPrice(value,'CNY').replace(/^¥\s*/, '')}))
for(const row of samples)assert.equal(row.backend,row.frontend,JSON.stringify(row))
if(process.argv[3])writeFileSync(process.argv[3],JSON.stringify({passed:true,samples},null,2))
console.log('PASS: 7组AI价格展示与报价页面格式完全一致，保留有效小数')
