import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { runInNewContext } from 'node:vm'
import test from 'node:test'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const ts = require('typescript')
const React = require('react')
const { renderToStaticMarkup } = require('react-dom/server')

function load(file, dependencies = {}) {
  const source = readFileSync(new URL(`../frontend/src/shared/components/${file}`, import.meta.url), 'utf8')
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText
  const module = { exports: {} }
  runInNewContext(compiled, {
    exports: module.exports,
    module,
    require: (id) => dependencies[id] ?? require(id),
  })
  return module.exports
}

const { default: GuardedButton } = load('GuardedButton.tsx', {
  './blocked-hint-reasons': load('blocked-hint-reasons.ts'),
  '@douyinfe/semi-ui': {
    Button: ({ children, ...props }) => React.createElement('button', props, children),
    Tooltip: ({ children, content, visible }) => visible ? React.createElement(React.Fragment, null, children, content) : children,
  },
})

function render(props) {
  return renderToStaticMarkup(React.createElement(GuardedButton, props, '保存'))
}

test('禁用按钮的原因可被键盘用户读取，且没有常驻灰字或句号', () => {
  const html = render({ disabled: true, blockedReasons: ['先选客户。', '先选客户.'], action: '保存' })
  assert.match(html, /tabindex="0"/)
  assert.match(html, /aria-describedby=/)
  assert.match(html, /<button[^>]+disabled/)
  assert.match(html, /pointer-events:\s*none/)
  assert.match(html, /<span hidden="" id="[^"]+">还不能保存：先选客户<\/span>/)
  assert.doesNotMatch(html, /blocked-hint-compact|role="tooltip"|先选客户[。.]|先选客户；先选客户/)
})

test('可用按钮继续接收原有属性，禁用但没有原因时无需额外焦点', () => {
  const available = render({ blockedReasons: ['先选客户。'], className: 'my-cta', 'data-testid': 'cta' })
  assert.match(available, /class="my-cta"/)
  assert.match(available, /data-testid="cta"/)
  assert.doesNotMatch(available, /tabindex|pointer-events|先选客户/)
  const loading = render({ disabled: true })
  assert.match(loading, /<button[^>]+disabled/)
  assert.doesNotMatch(loading, /tabindex|aria-describedby/)
})
