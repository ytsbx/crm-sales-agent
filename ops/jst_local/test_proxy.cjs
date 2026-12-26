'use strict'
const {test} = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const {Readable,Duplex} = require('node:stream')
const {serve} = require('./proxy.cjs')

const workbook = Buffer.from('PK\x03\x04test').toString('base64')
const ok = (request,out,props={}) => ({id:request.id,code:0,out,err:'',...props})
function tmp(t) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(),'crm-proxy-')))
  t.after(()=>fs.rmSync(dir,{recursive:true,force:true}))
  return dir
}
function job(script,args,input,respond,dir) {
  const sent=[]
  let out='',err='',connections=0
  const socket = new Duplex({
    read(){},
    write(data,_,done){
      const request=JSON.parse(data.toString())
      sent.push(request)
      const answer=respond(request,sent.length)
      if (Array.isArray(answer)) {
        for (const part of answer) this.push(part)
      } else this.push(JSON.stringify(answer)+'\n')
      done()
    }
  })
  socket.setTimeout=()=>{}
  const run = serve(script,args,Readable.from([Buffer.from(input)]),
    {write(s){out+=s}},{write(s){err+=s}},()=>{connections++;return socket},dir)
  return {sent,run,out:()=>out,err:()=>err,connections:()=>connections,socket}
}

test('invocation forwards only allowed names and input, framing survives arbitrary byte boundaries',async()=>{
  const run = job('jst_order_web_browser.cjs',[],'{"oid_list":["10"]}',request=>{
    const text=Buffer.from(JSON.stringify(ok(request,'{"ok":true,"items":[],"msg":"中文"}'))+'\n')
    return [text.subarray(0,-6),text.subarray(-6)]
  })
  assert.equal(await run.run,0)
  assert.equal(run.sent[0].input,'{"oid_list":["10"]}')
  assert.match(run.sent[0].id,/^[0-9a-f]{32}$/)
  assert.equal(run.sent[0].op,'run')
  assert.equal(JSON.parse(run.out()).msg,'中文')
  assert.equal(run.socket.destroyed,true)
  const invalid = job('other.cjs',[],'',()=>{})
  await assert.rejects(invalid.run,/PROTOCOL/)
  assert.equal(invalid.connections(),0)
})

test('two profit feeds share one ID and connection, followed by exactly one close',async()=>{
  const run=job('profit_fetch.cjs',[],'{"orders":[{"oid":"5"}]}\n{"orders":[{"oid":"6"}]}\n',req=>
    ok(req,req.op==='close'?'':JSON.stringify(JSON.parse(req.input).orders)+'\n'))
  assert.equal(await run.run,0)
  assert.deepEqual(run.sent.map(r=>r.op),['feed','feed','close'])
  assert.equal(new Set(run.sent.map(r=>r.id)).size,1)
  assert.equal(run.connections(),1)
  assert.equal(run.socket.destroyed,true)
  assert.equal(run.out(),'[{"oid":"5"}]\n[{"oid":"6"}]\n')
})

test('disconnect, incomplete line, multiple replies, wrong ID and stale profit data fail without replay',async()=>{
  for (const respond of [
    ()=>[null], req=>[JSON.stringify(ok(req,'[]')),null],
    req=>[(JSON.stringify(ok(req,'[]'))+'\n').repeat(2)],
    req=>ok(req,'[]',{id:'f'.repeat(32)}),
    req=>ok(req,'[{"oid":"8"}]'),req=>ok(req,'[{"oid":"7"},{"oid":"7"}]'),
    req=>ok(req,'not json'),req=>ok(req,'[]',{file:workbook})
  ]) {
    const run=job('profit_fetch.cjs',[],'{"orders":[{"oid":"7"}]}\n',respond)
    await assert.rejects(run.run)
    assert.equal(run.out(),'')
    assert.equal(run.sent.length,1)
    assert.equal(run.socket.destroyed,true)
  }
})

test('remote failures preserve exit status and only return allow-listed diagnostics', async()=>{
  for (const [code,err,expected] of [
    [42,'private information','CRM_LOCAL_FAILED'],
    [77,'聚胜算接口拒绝查询或限流，暂停本批','聚胜算接口拒绝查询或限流，暂停本批'],
    [21,'CRM_LOGIN_REQUIRED','CRM_LOGIN_REQUIRED\n登录已失效'],
    [20,'CRM_PROFILE_BUSY','CRM_PROFILE_BUSY'],
    [1,'CRM_ORDER_EVIDENCE_INCOMPLETE','CRM_ORDER_EVIDENCE_INCOMPLETE'],
    [1,'CRM_INTERVENTION','CRM_INTERVENTION'],
    [1,'CRM_SCOPE_PARTIAL:7','CRM_SCOPE_PARTIAL:7'],
    [1,'CRM_SCOPE_PARTIAL:91','CRM_LOCAL_FAILED'],
    [1,'CRM_PROFILE_BUSY\nsecret','CRM_LOCAL_FAILED']
  ]) {
    const run=job('export.cjs',['--pricing','7','8'],'',req=>ok(req,'do not leak',{code,err}))
    assert.equal(await run.run,code)
    assert.equal(run.out(),'')
    assert.equal(run.err(),expected+'\n')
  }
})

test('server assigns unique 0600 workbooks and rewrites only the export target',async t=>{
  const dir=tmp(t)
  for (const [flag,meta] of [
    [null,null],['--cost',null],['--pricing',{estimates:{'7':{formula:'a'}}}],
    ['--split-parents',{ids:['11']}]
  ]) {
    const args=flag?[flag,'7']:['7']
    const raw=meta?JSON.stringify({target:'@xlsx',...meta}):'@xlsx'
    const run=job('export.cjs',args,'',req=>ok(req,raw,{file:workbook}),dir)
    assert.equal(await run.run,0)
    const file=meta?JSON.parse(run.out()).target:run.out().trim()
    assert.equal(path.dirname(file),dir)
    assert.match(path.basename(file),/^订单_[0-9]+\.xlsx$/)
    assert.equal(fs.statSync(file).mode&0o777,0o600)
    assert.equal(fs.readFileSync(file).toString('base64'),workbook)
    if (meta) assert.deepEqual(JSON.parse(run.out()),{target:file,...meta})
  }
  assert.equal(fs.readdirSync(dir).length,4)
  const none=job('export.cjs',['--split-parents','7'],'',req=>ok(req,'{"ids":[]}'),dir)
  assert.equal(await none.run,0)
  assert.deepEqual(JSON.parse(none.out()),{ids:[]})
})

test('no arbitrary path, fake workbook, oversized or unsolicited attachment reaches disk',async t=>{
  const dir = tmp(t)
  for (const [args,out,file] of [
    [['7'],'/tmp/example.xlsx'],[['7'],'/tmp/example.xlsx',workbook],
    [['7'],'@xlsx'],[['7'],'@xlsx','AAABAA=='],[['7'],'@xlsx',workbook+'!!'],
    [['7'],'@xlsx','A'.repeat(16*1024*1024+4)],
    [['--pricing','7'],'{"target":"/outside.xlsx","estimates":{}}',workbook],
    [['--pricing','7'],'{"target":"@xlsx","estimates":{"9":{}}}',workbook],
    [['--split-parents','7'],'{"target":"@xlsx","ids":[]}',workbook],
    [['--split-parents','7'],'{"target":"/else","ids":[]}'],
    [['--special-labels','7'],'[]',workbook], [['--check-only','7'],'/tmp/test.xlsx']
  ]) {
    const run=job('export.cjs',args,'',req=>ok(req,out,{file}),dir)
    await assert.rejects(run.run)
    assert.equal(run.out(),'')
  }
  const alias=path.join(dir,'exports')
  fs.symlinkSync(dir,alias)
  const run=job('export.cjs',['7'],'',req=>ok(req,'@xlsx',{file:workbook}),alias)
  await assert.rejects(run.run)
  assert.deepEqual(fs.readdirSync(dir),['exports'])
})
test('freight nested NDJSON is forwarded without altering order or decimal text',async()=>{
  const out='{"rows":[{"运费":"0.0235"}]}\n{"total":1}\n'
  const run=job('report.cjs',['2026-10-01','2026-10-31','--estimates'],'["T1"]',req=>ok(req,out))
  assert.equal(await run.run,0)
  assert.equal(run.sent[0].input,'["T1"]')
  assert.equal(run.out(),out)
})
