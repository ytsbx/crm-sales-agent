import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { QueryClient, QueryObserver } from '@tanstack/react-query'
import ts from 'typescript'

const source = readFileSync(new URL('../src/modules/shipment/claim-result.ts', import.meta.url), 'utf8')
const js = ts.transpileModule(source, { compilerOptions: {module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022} }).outputText
const { claimMessage, refreshClaimViews } = await import('data:text/javascript,' + encodeURIComponent(js))
assert.equal(claimMessage(1, 0, 0), '已认领 1 张')
assert.match(claimMessage(2, 1, 3), /历史出库单 1 张。另有 3 张未确认结果/)
const client = new QueryClient()
const keys = ['sales-planning', 'sales-plans', 'analysis-board', 'shipment-claim-queue', 'shipment-board', 'shipment-board-drill',
  'customer-product-sales', 'customer-transaction-prices']
for (const key of [...keys, 'quotes']) client.setQueryData([key, '2026-12'], 0)
const observer = new QueryObserver(client, {
  queryKey: ['sales-planning', '2026-12'], staleTime: 15000, queryFn: async () => 123.45,
})
const stop = observer.subscribe(() => {})
refreshClaimViews(client)
for (const key of keys) assert.equal(client.getQueryState([key, '2026-12']).isInvalidated, true)
assert.equal(client.getQueryState(['quotes', '2026-12']).isInvalidated, false)
await new Promise(resolve => setImmediate(resolve))
assert.equal(observer.getCurrentResult().data, 123.45)
stop()
client.clear()
console.log('Claim feedback and monthly goal refresh passed')
