// 隔离验证全局加载线的状态和订阅成本。传入构建目录时同时检查首屏依赖。
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { Script } from 'node:vm'
import { gzipSync } from 'node:zlib'
import { QueryClient } from '@tanstack/react-query'
import ts from 'typescript'

// 执行真实入口，手动控制样式加载、React 提交、动画帧和定时器的先后顺序。
function compile(fileName) {
  return new Script(ts.transpileModule(readFileSync(new URL('../src/' + fileName, import.meta.url), 'utf8'), {
    fileName,
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022 },
  }).outputText)
}
const entry = compile('main.tsx')
const ready = compile('app/BootReady.tsx')
async function checkBoot(mode) {
  const frames = new Map()
  const timers = new Map()
  let id = 0
  let removed = 0
  const boot = { style: {}, classList: { add() {} }, remove() { removed++ } }
  const text = {}
  const style = new EventTarget()
  style.dataset = {}
  const document = {
    querySelector: () => null,
    querySelectorAll: () => [style],
    getElementById: key => key === 'crm-boot' ? boot : text,
  }
  const window = {
    location: { pathname: '/', search: '', hash: '' },
    requestAnimationFrame(fn) { frames.set(++id, fn); return id },
    cancelAnimationFrame: key => frames.delete(key),
    setTimeout(fn, ms) { timers.set(++id, { fn, ms }); return id },
    clearTimeout: key => timers.delete(key),
  }
  function paint() {
    for (const [key, fn] of [...frames]) {
      frames.delete(key)
      fn()
    }
  }
  function tick() {
    for (const [key, { fn, ms }] of [...timers]) {
      if (ms <= 500 && timers.delete(key)) fn()
    }
  }
  let rendered = false
  let commit
  let effect
  // 外部组件均为空壳，仅在模拟提交时调用入口自身的组件。
  function jsx(type, props) {
    if (type === modules['./app/BootReady'].BootReady) commit = () => type(props)
  }
  const modules = {
    react: { useLayoutEffect(fn) { effect = fn } },
    'react/jsx-runtime': { jsx, jsxs: jsx },
    'react-dom/client': { createRoot: () => ({ render() { rendered = true } }) },
    './app/BootReady': {},
    './shared/toast-guard': { installToastGuard() {} },
  }
  const context = {
    document, window, URLSearchParams, sessionStorage: { getItem: () => null },
    exports: {}, require: key => modules[key] ?? {},
  }
  ready.runInNewContext({ ...context, exports: modules['./app/BootReady'] })
  entry.runInNewContext(context)
  const flush = () => new Promise(resolve => setImmediate(resolve))
  await flush()
  assert.equal(rendered, false)
  style.dispatchEvent(new Event(mode === 'failed' ? 'error' : 'load'))
  await flush()
  assert.equal(rendered, mode !== 'failed')
  tick()
  assert.equal(frames.size, 0, 'React 尚未提交，不能开始淡出')
  assert.equal(boot.style.opacity, undefined)
  if (mode === 'failed') {
    assert.match(text.textContent, /加载失败/)
    assert.equal(timers.size, 0)
    return
  }
  commit()
  const unmount = effect()
  unmount() // StrictMode 首次挂载的清理
  assert.equal(frames.size + timers.size, 0)
  const cleanup = effect()
  if (mode === 'visible') {
    paint()
    assert.equal(boot.style.opacity, undefined)
    paint()
  } else {
    tick() // 后台窗口完全没有动画帧
  }
  assert.equal(boot.style.opacity, '0')
  assert.equal(boot.style.pointerEvents, 'none')
  assert.equal(frames.size, 0)
  assert.equal(timers.size, 1, '仅保留一次淡出后的移除计时器')
  tick()
  cleanup()
  assert.equal(removed, 1)
  assert.equal(frames.size + timers.size, 0)
}
for (const mode of ['background', 'visible', 'failed']) await checkBoot(mode)
console.log('PASS: boot screen waits for styles and React commit, exits with or without frames, survives CSS failure.')

const source = readFileSync(new URL('../src/app/layout/pending-queries.ts', import.meta.url), 'utf8')
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText
const { watchPendingQueries } = await import('data:text/javascript,' + encodeURIComponent(js))
const client = new QueryClient()
const cache = client.getQueryCache()
for (let i = 0; i < 500; i++) client.setQueryData(['page', i], i)
let scans = 0
const all = cache.getAll.bind(cache)
cache.getAll = () => { scans++; return all() }
const counts = []
const first = Promise.withResolvers()
const initial = client.fetchQuery({ queryKey: ['first'], queryFn: () => first.promise })
const stop = watchPendingQueries(cache, n => counts.push(n))
assert.deepEqual(counts, [1])
for (let i = 0; i < 250; i++) {
  // 有可见数据的刷新不增加进度线计数。
  await client.fetchQuery({ queryKey: ['page', i], queryFn: async () => i + 1 })
}
assert.equal(scans, 1, '订阅后的缓存变化不能触发额外全量扫描')
const second = Promise.withResolvers()
const other = client.fetchQuery({ queryKey: ['second'], queryFn: () => second.promise }).catch(() => {})
first.resolve('done')
await initial
await client.cancelQueries({ queryKey: ['second'] })
await other
assert.deepEqual(counts, [1, 2, 1, 0])
await assert.rejects(client.fetchQuery({ queryKey: ['failed'], queryFn: async () => { throw Error() } }))
const slow = Promise.withResolvers()
const pending = client.fetchQuery({ queryKey: ['slow'], queryFn: () => slow.promise }).catch(() => {})
client.clear()
slow.resolve('late')
await pending
assert.deepEqual(counts, [1, 2, 1, 0, 1, 0, 1, 0])
stop()
await client.fetchQuery({ queryKey: ['unmounted'], queryFn: async () => 1 })
assert.equal(counts.length, 8)
client.clear()
console.log('PASS: 500 cached pages, 250 refreshes, one initial scan. Cancel, failure and logout clear pending counts.')

const dir = process.argv[2]
if (dir) {
  const html = readFileSync(join(dir, 'index.html'), 'utf8')
  const scripts = [...html.matchAll(/<script\b[^>]*src="\/assets\/([^"]+\.js)"/g)].map(m => m[1])
  const files = readdirSync(join(dir, 'assets'))
  assert.ok(scripts.length)
  const workbench = files.find(f => f.startsWith('WorkbenchPage-') && f.endsWith('.js'))
  assert.ok(workbench)
  // 检查工作台的静态依赖链，避免认领弹窗再把日历和表格带回首屏。
  const startup = new Set([...scripts, workbench])
  for (const file of startup) {
    const source = readFileSync(join(dir, 'assets', file), 'utf8')
    const parsed = ts.createSourceFile(file, source, ts.ScriptTarget.Latest)
    for (const statement of parsed.statements) {
      if (!ts.isImportDeclaration(statement) && !ts.isExportDeclaration(statement)) continue
      const path = statement.moduleSpecifier?.text
      if (path?.startsWith('./') && path.endsWith('.js')) startup.add(path.slice(2))
    }
  }
  for (const prefix of ['datePicker-', 'MarkdownMessage-', 'ShipmentClaimQueue-']) {
    const chunk = files.find(f => f.startsWith(prefix) && f.endsWith('.js'))
    assert.ok(chunk, 'missing lazy chunk ' + prefix)
    assert.ok(!startup.has(chunk), chunk + ' was loaded on startup')
  }
  const buffers = scripts.map(f => readFileSync(join(dir, 'assets', f)))
  const bytes = buffers.reduce((n, b) => n + b.length, 0)
  const zipped = buffers.reduce((n, b) => n + gzipSync(b).length, 0)
  console.log('PASS: calendar, AI parser and shipment details are lazy. Initial JS bytes', bytes, 'gzip', zipped)
}
