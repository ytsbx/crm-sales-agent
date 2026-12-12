import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const source = readFileSync(process.env.CREATE_RETRY_SOURCE || new URL('../frontend/src/shared/api/create-with-retry.ts', import.meta.url), 'utf8')
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText

function setup({ pending = true, confirm = true, respond } = {}) {
  const storage = new Map()
  const key = 'crm-create-attempt:7:/customers'
  const original = { name: '原客户' }
  if (pending) storage.set(key, JSON.stringify({ requestKey: 'original-key', body: JSON.stringify(original) }))
  const calls = []
  let confirmations = 0
  let sequence = 0
  class ApiError extends Error {
    constructor(code, status) { super('接口拒绝'); this.code = code; this.status = status }
  }
  const exports = {}
  runInNewContext(compiled, {
    exports,
    require: (name) => {
      if (name === '@douyinfe/semi-ui') return { Modal: { confirm: (options) => {
        confirmations += 1
        if (confirm) options.onOk(); else options.onCancel()
      } } }
      if (name === './client') return { ApiError, api: { post: async (url, body) => {
        calls.push({ url, body })
        return respond ? respond({ url, body, ApiError, count: calls.length }) : { id: 12 }
      } } }
      if (name === './requestKey') return { newRequestKey: () => `new-key-${++sequence}` }
      if (name === '../store/auth') return { currentAuthEpoch: () => 1, useAuthStore: { getState: () => ({ user: { id: 7 } }) } }
      throw new Error(`Unexpected import: ${name}`)
    },
    sessionStorage: { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: (k) => storage.delete(k) },
  })
  return { ...exports, storage, key, original, calls, confirmations: () => confirmations }
}

test('已失效的旧编号核对后退出循环，保留结果未知提示，再次提交使用新编号', async () => {
  const h = setup({ respond: ({ ApiError, count }) => {
    if (count === 1) throw new ApiError(40902, 409)
    return { id: 12 }
  } })
  let message
  await assert.rejects(h.createWithRetry('/customers', { name: '新客户' }), (error) => {
    message = error.message
    return true
  })
  assert.equal(h.hasPendingCreate('/customers'), false)
  assert.match(message, /结果.*未知/)
  assert.equal(h.calls[0].body.request_key, 'original-key')
  assert.equal(h.calls[0].body.name, '原客户')
  assert.equal((await h.createWithRetry('/customers', { name: '新客户' })).id, 12)
  assert.equal(h.calls[1].body.request_key, 'new-key-1')
  assert.equal(h.calls[1].body.name, '新客户')
  assert.equal(h.confirmations(), 1)
})

test('仍在处理的旧编号保留，不能改用新编号重复创建', async () => {
  const h = setup({ respond: ({ ApiError }) => { throw new ApiError(40901, 409) } })
  await assert.rejects(h.createWithRetry('/customers', h.original), /处理中/)
  assert.equal(h.hasPendingCreate('/customers'), true)
  await assert.rejects(h.createWithRetry('/customers', h.original))
  assert.equal(h.calls[1].body.request_key, 'original-key')
})

test('网络失败和服务异常保留编号供重试', async () => {
  for (const status of [undefined, 500]) {
    const h = setup({ respond: ({ ApiError }) => { throw status ? new ApiError(50001, status) : new Error('timeout') } })
    await assert.rejects(h.createWithRetry('/customers', h.original), /暂未确认/)
    assert.equal(h.hasPendingCreate('/customers'), true)
  }
})

test('取消核对不发请求，不丢弃旧编号', async () => {
  const h = setup({ confirm: false })
  await assert.rejects(h.createWithRetry('/customers', { name: '新客户' }), /返回编辑/)
  assert.equal(h.calls.length, 0)
  assert.equal(h.hasPendingCreate('/customers'), true)
})

test('旧提交成功时只回放原内容，不顺带创建改过的客户', async () => {
  const h = setup()
  await assert.rejects(h.createWithRetry('/customers', { name: '新客户' }), /上一次保存已确认/)
  assert.equal(h.calls.length, 1)
  assert.equal(h.calls[0].body.name, '原客户')
  assert.equal(h.hasPendingCreate('/customers'), false)
})

test('明确参数错误释放编号；正常首次创建成功后清除编号', async () => {
  const h = setup({ pending: false, respond: ({ ApiError, count }) => {
    if (count === 1) throw new ApiError(40001, 422)
    return { id: 12 }
  } })
  await assert.rejects(h.createWithRetry('/customers', { name: '新客户' }))
  assert.equal(h.hasPendingCreate('/customers'), false)
  assert.equal((await h.createWithRetry('/customers', { name: '修正客户' })).id, 12)
  assert.equal(h.hasPendingCreate('/customers'), false)
  assert.notEqual(h.calls[0].body.request_key, h.calls[1].body.request_key)
})
