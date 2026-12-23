import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import ts from 'typescript'
import { create } from 'zustand'

const require = createRequire(import.meta.url)
let epoch = 1
const auth = create(() => ({ token: 'test' }))
const requests = [], invalidated = []
class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status }
}
globalThis.window = new EventTarget()
const mocks = {
  '../../shared/api/client': { ApiError, api: { post: (url, data) => new Promise((resolve, reject) => requests.push({ url, data, resolve, reject })) } },
  '../../shared/store/auth': { currentAuthEpoch: () => epoch, useAuthStore: auth },
  '../../shared/query-client': { queryClient: { invalidateQueries: ({queryKey}) => invalidated.push(queryKey) } },
}
function load(file) {
  const source = readFileSync(new URL('../src/modules/quote/' + file + '.ts', import.meta.url), 'utf8')
  const js = ts.transpileModule(source, {compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}}).outputText
  const exports = {}
  new Function('exports', 'require', js)(exports, key => mocks[key] ?? require(key))
  return exports
}
mocks['./orderValidation'] = load('orderValidation')
const {startOrder, dismissOrder, useOrderTasks} = load('orderTasks')
const tasks = () => useOrderTasks.getState().tasks
const ref = quoteId => ({quoteId, versionId:quoteId+10, quoteNo:'Q'+quoteId, path:'/quotes/'+quoteId})
const tick = () => new Promise(resolve => setImmediate(resolve))
const canLeave = () => window.dispatchEvent(new Event('beforeunload', {cancelable:true}))
assert.equal(startOrder(ref(1), {receiver_phone:'private'}),true)
assert.equal(startOrder(ref(1), {}),false)
assert.equal(startOrder(ref(2), {}),true)
assert.equal(requests.length,2)
assert(!JSON.stringify(tasks()).includes('private'))
assert(!canLeave())
dismissOrder(tasks()[0])
assert.equal(tasks().length,2)
requests[1].resolve({order_id:'200', so_id:'CRM-72836195', wms_co_id:'3', warehouse_status:'mismatch',carrier_mismatch:true})
await tick()
assert.equal(tasks()[0].stage,'review')
assert.equal(tasks()[0].onlineNo,'CRM-72836195')
assert.equal(tasks()[0].orderId,'200')
assert.match(tasks()[0].message,/仓库.*快递/)
assert(!canLeave())
requests[0].reject(new Error('timeout'))
await tick()
assert(canLeave())
assert.equal(tasks()[1].stage,'unknown')
assert.equal(startOrder(ref(1), {}),false)
assert.equal(requests.length,2)
startOrder(tasks()[1])
assert.equal(requests[2].url,'/quotes/1/recheck')
assert.deepEqual(requests[2].data,{})
requests[2].resolve({observed_order_id:'100',review_status:'待核实'})
await tick()
assert.equal(tasks()[0].stage,'unknown')
startOrder(tasks()[0])
requests[3].resolve({order_id:'100',monthly:true,warehouse_status:'matched'})
await tick()
assert.equal(tasks()[0].stage,'confirmed')
assert.equal(tasks()[0].orderId,'100')
assert.match(tasks()[0].message,/月结.*仓库/)
assert(invalidated.some(([key,id])=>key==='quote-version' && id===11))
dismissOrder(tasks()[0])
startOrder(ref(3), {})
requests[4].reject(new ApiError('参数校验失败：receiver_zip',400))
await tick()
assert.equal(tasks()[0].stage,'rejected')
assert.match(tasks()[0].message,/邮编/)
startOrder(ref(4), {})
epoch++
auth.setState({token:'new'})
requests[5].resolve({order_id:'old'})
await tick()
assert.deepEqual(tasks(),[])
assert(canLeave())
console.log('order task checks passed')
