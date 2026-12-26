// 仅运行组件注册的同步回调，不会访问 OA。
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const src = readFileSync(new URL('../src/shared/components/AutoOaSync.tsx', import.meta.url), 'utf8')
const js = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const row = { id: 7, instance_id: 'T1', status: 'pending', provider: 'self_oa' }
const pendingKeys = [['inquiry-approvals', 9]]
const invalidateKeys = [...pendingKeys, ['custom-inquiries'], ['inquiry-history', 9], ['custom-inquiry-summary']]
async function check(latest, expected, options = { pendingKeys }) {
  let query
  const keys = []
  const exports = {}
  const mocks = {
    '@tanstack/react-query': {
      useQuery: config => { query = config; return { isError: false } },
      useQueryClient: () => ({ invalidateQueries: ({queryKey}) => keys.push(queryKey) }),
    },
    '../api/dingtalk': { syncOaInstance: async id => { assert.equal(id, row.id); return latest } },
  }
  runInNewContext(js, { exports, require: name => mocks[name] ?? require(name) })
  exports.default({ row, invalidateKeys, ...options })
  assert.equal(query.enabled, true)
  assert.equal(await query.queryFn(), latest)
  assert.deepEqual(keys, expected)
  assert.equal(query.refetchInterval({state:{data:latest}}), latest.status === 'pending' ? 10000 : false)
}
await check(row, pendingKeys)
await check({ ...row, instance_id: 'T2' }, invalidateKeys)
await check({ ...row, status: 'approved' }, invalidateKeys)
await check({ ...row, status: 'rejected' }, invalidateKeys)
await check(row, invalidateKeys, {})
console.log('PASS: OA pending details, replacement, approval, rejection and default refresh')
