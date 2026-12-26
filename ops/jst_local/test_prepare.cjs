'use strict'
const assert=require('node:assert/strict')
const test=require('node:test')
const fs=require('node:fs')
const os=require('node:os')
const path=require('node:path')
const {install}=require('./prepare.cjs')
const {tenant,inWindow}=require('./browser.cjs')
const company='示例（甲）公司'
test('Beijing work hours and holidays',()=>{
  const open = s => inWindow(new Date(s+'+08:00'))
  assert.equal(open('2026-12-26T08:59'),false)
  assert.equal(open('2026-12-26T09:00'),true)
  assert.equal(open('2026-12-26T18:29'),true)
  assert.equal(open('2026-12-26T18:30'),false)
  assert.equal(open('2026-12-27T10:00'),false)
  assert.equal(open('2026-12-28T10:00'),true)
})
test('same company required and a login prompt takes precedence',()=>{
  assert.equal(tenant('示例(甲)公司 订单 数据',company),true)
  assert.throws(()=>tenant('示例(甲)公司 订单 数据 账号密码登录',company),/LOGIN_REQUIRED/)
  assert.throws(()=>tenant('另一公司 订单 数据',company),/COMPANY_MISMATCH/)
  assert.equal(tenant('加载中',company),false)
})
test('no external navigation, no unowned window',async()=>{
  const e=new (require('./quiet.cjs').Quiet)({})
  await assert.rejects(e.goto('https://unrelated.invalid/'),/INVALID_REQUEST/)
  assert.equal(e.context,undefined)
})
test('install contains parsers and no browser credentials, login or profile copying',t=>{
  const root=fs.mkdtempSync(path.join(os.tmpdir(),'edge-work-'))
  t.after(()=>fs.rmSync(root,{recursive:true,force:true}))
  assert.throws(()=>install(root,'../other',company))
  install(root,'testabcd',company)
  for (const name of ['supply_profit.cjs','sales_report.cjs']) {
    assert.doesNotMatch(fs.readFileSync(path.join(root,name),'utf8'),/launchPersistentContext|cookies\(|playwright|chromium/)
  }
  for(const file of ['edge_profit','edge_fallback','edge_reports','edge_order']) {
    assert.equal(typeof require(path.join(root,file+'.cjs')).collect,'function')
  }
  assert.equal(fs.readFileSync(path.join(root,'split_sheet.py'),'utf8'),
               fs.readFileSync(path.join(__dirname,'split_sheet.py'),'utf8'))
  assert.equal(fs.existsSync(path.join(root,'profile')),false)
})
