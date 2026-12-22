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

test('query waits for the requested report before accepting an empty table', async () => {
  const {query,URL_LIST} = require('./supply_profit.cjs')
  const data = JSON.parse(batch('1'))
  const field = value => ({
    click:async()=>{}, fill:async v=>{value=v}, press:async()=>{},
    inputValue:async()=>value, isVisible:async()=>false
  })
  const tracks = field('')
  let responded = false
  let submit
  const page = {
    goto:async()=>{}, waitForTimeout:async()=>{}, keyboard:{press:async()=>{}},
    getByPlaceholder:ph=>({first:()=>field(ph==='开始日期' ? data.start : data.end)}),
    getByText:()=>({first:()=>field('')}),
    locator:id=>id==='#lIds'?tracks:{...field(''),id,filter:({has})=>({first:()=>({locator:()=>({innerText:async()=>has.id==='#dateFld'?'发货时间':'内部单号'})})})},
    waitForResponse:match=>new Promise(resolve=>{
      submit = status=>{
        const response = {url:()=>URL_LIST,request:()=>({method:()=>'POST',postDataJSON:()=>({data:{condition:{dateFld:page.mode||'send_date'}}})}),
          status:()=>status,json:async()=>({code:0,page:{count:0},data:{dataList:[]}})}
        assert.ok(match(response))
        responded=true
        resolve(response)
      }
    }),
    getByRole:()=>({first:()=>({click:async()=>{submit(page.status)}})}),
    waitForFunction:async()=>{throw Error('initial DOM was read')}
  }
  page.status=200
  assert.deepEqual(await query(page,data),[])
  assert.ok(responded)
  page.mode='pay_date'
  await assert.rejects(query(page,data),/filter/)
  page.mode='send_date'
  page.status=429
  await assert.rejects(query(page,data),/session paused/)
})

test('内部单号只接受单日单笔，不能混查运单', () => {
  const {validate} = require('./supply_profit.cjs')
  const order = {oid:'7107233', offline:true}
  const b = {byOid:true,start:'2026-11-23',end:'2026-11-23',orders:[order]}
  validate(b)
  for (const patch of [{byOid:false},{end:'2026-11-24'},{orders:[order,order]},
    {orders:[{...order,tracking:'SF001'}]},{orders:[{...order,oid:'x'}]}])
    assert.throws(()=>validate({...b,...patch}))
})
