'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const {Readable, PassThrough} = require('node:stream')
const {spawnSync} = require('node:child_process')
const {run} = require('./profit_fetch.cjs')

function batch(oid) {
  return JSON.stringify({start:'2026-12-01', end:'2026-12-02',
    orders:[{oid, tracking:'YT' + oid, offline:false}]}) + '\n'
}

function fixture() {
  const events = []
  const output = new PassThrough()
  let count = 0
  async function open() {
    events.push('open')
    return {
      async newPage() {
        const id = ++count
        events.push('page' + id)
        return {id, setDefaultTimeout:ms => assert.equal(ms, 11000),
                close:async () => events.push('close' + id)}
      },
      close:async () => events.push('end')
    }
  }
  return {events, output, open}
}

test('one browser, one fresh page and one output line per batch before EOF', async () => {
  const {events, output, open} = fixture()
  const input = new PassThrough()
  const result = run(input, output, open, async (page, data) =>
    page.id === 1 ? [{oid:data.orders[0].oid}] : [])
  const first = new Promise(resolve => output.once('data', resolve))
  input.write(batch('1'))
  assert.equal(String(await first), '[{"oid":"1"}]\n')
  const second = new Promise(resolve => output.once('data', resolve))
  input.end(batch('2'))
  assert.equal(String(await second), '[]\n')
  await result
  assert.deepEqual(events, ['open','page1','close1','page2','close2','end'])
})

test('query failure closes the page and browser and skips remaining work', async () => {
  const {events, output, open} = fixture()
  await assert.rejects(run(Readable.from([batch('1'), batch('2'), batch('3')]),
    output, open, async page => {
      if (page.id === 2) throw Error('private')
      return []
    }))
  assert.equal(String(output.read()), '[]\n')
  assert.deepEqual(events, ['open','page1','close1','page2','close2','end'])
})

test('reject invalid input before launch without echoing identifiers', () => {
  for (const input of ['private\n',batch('private')]) {
    const child = spawnSync(process.execPath, [require.resolve('./profit_fetch.cjs')],
      {input, encoding:'utf8', timeout:3000})
    assert.equal(child.status, 1)
    assert.equal(child.stdout, '')
    assert.match(child.stderr, /^聚胜算(批次查询失败|筛选条件未通过核验)\n$/)
  }
})

test('diagnostics expose the failure category without query content', () => {
  const {failureLabel} = require('./profit_fetch.cjs')
  assert.equal(failureLabel({name:'TimeoutError', message:'private'}), '聚胜算页面等待超时')
  assert.equal(failureLabel(new Error('report identity')), '聚胜算报表结构未通过核验')
  assert.equal(failureLabel(new Error('private')), '聚胜算批次查询失败')
})
