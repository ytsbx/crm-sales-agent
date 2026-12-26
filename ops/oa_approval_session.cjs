// Run against a local production build. All requests, including OA and its redirect, stay in this browser context.
const { chromium } = require('playwright-core')
const assert = require('node:assert/strict')
const root = process.argv[2] || 'frontend/dist'
const crm = 'https://crm.invalid'
const oa = 'https://oa.crm.invalid'
async function verify() {
  const browser = await chromium.launch({ channel: process.env.CHANNEL || 'msedge', headless: true })
  try {
    const context = await browser.newContext()
    const page = await context.newPage()
    page.setDefaultTimeout(8000)
    const user = { id: 5, username: 'tester', name: '测试员工', permissions: ['customer:view', 'quote:view', 'quote:manage', 'file:view', 'file:manage'], roles: ['salesperson'], data_scope: 'self' }
    await page.addInitScript(account => {
      localStorage.setItem('crm-auth', JSON.stringify({state: {user: account, token:'test'}, version:0}))
    }, user)
    let granted = false, signedIn = true, denied = false, attempts = 0, exchanges = 0, manual = 0, reads = 0
    const errors = []
    page.on('pageerror', e => errors.push(e.message))
    await context.route('**/*', route => {
      const request = route.request()
      const url = new URL(request.url())
      const path = url.pathname
      const ok = data => route.fulfill({json: {code:0, data}})
      const reject = (code, message) => route.fulfill({status:403, json:{code, message}})
      if (url.origin === oa) {
        const state = url.searchParams.get('state')
        const result = signedIn ? 'code=test' : 'error=login_required'
        // A real 302 bypasses Playwright's route on the next hop. Keep the return inside this fixture.
        const callback = crm+'/sso/callback?state='+state+'&'+result
        return route.fulfill({contentType:'text/html', body:'<script>location.replace('+JSON.stringify(callback)+')</script>'})
      }
      if (url.origin !== crm) return route.abort()
      if (!path.startsWith('/api/')) return route.fulfill({path:root+(path.startsWith('/assets/')?path:'/index.html')})
      if (path.endsWith('/oa-submission-options')) return ok({configured:true, enabled:true, quote_owners:[], fields:[],template_fields:[]})
      if (path.endsWith('/auth/me')) return ok(user)
      if (path.endsWith('/custom-inquiries')) return ok({items:[{
        id:1, customer_id:3, customer_name:'模拟客户', title:'演示商品', inquiry_no:'XQTEST', status:'developing',
        has_inquiry_approval:true, oa_review_status:'approved', oa_price_approved:true, quantity_exact:'1.000', quantity:1,
        description:'隔离验证', version:1, extra:{},
      }], total:1})
      if (path.endsWith('/oa-approvals')) return ok([{instance_id:'oa',id:6,submit_round:1,status_label:'已通过',oa_type:'inquiry',status:'approved',provider:'self_oa'}])
      if (path.endsWith('/approval-read/authorize')) {
        const silent = url.searchParams.get('silent') === 'true'
        if (silent) attempts++; else manual++
        return ok({authorization_url: oa+'/authorize?prompt='+(silent?'none':'consent')+'&state=ar_test'+(attempts+manual)})
      }
      if (path.endsWith('/approval-read/exchange')) {
        exchanges++
        if (request.postDataJSON().code !== 'test') return reject(40304,'需要本人确认')
        granted = true
        return ok({authorized: true})
      }
      if (path.includes('/approval-read/approvals/')) {
        reads++
        if (denied) return reject(40301,'没有审批读取权限')
        if (!granted) return reject(40304,'需要本人确认')
        if (path.endsWith('/comments')) return ok({results:[{id:'1',author_name:'报价员',text:'测试回复',created_at:'2026-12-24T12:00:00Z',is_selected_responder:null}]})
        return ok({status:'approved',approval_opinion:'测试意见',approval_decision:{actor_name:'模拟审批员',decided_at:'2026-12-24T13:00:00Z'}})
      }
      return ok(path.endsWith('/users')?{items:[],total:0}:[])
    })
    await page.goto(crm+'/inquiries')
    await page.getByTitle('更多操作').first().click()
    await page.getByText('审批记录',{exact:true}).first().click()
    const reply = page.getByText('测试回复',{exact:true})
    const retry = page.locator('.inq-discussion-header button')
    const confirm = page.getByText('去 OA 确认',{exact:true})
    await reply.waitFor()
    await page.getByText(/模拟审批员/).waitFor()
    assert.deepEqual([attempts,exchanges,manual,context.pages().length],[1,1,0,1])
    assert.equal(await confirm.count(),0)
    async function refresh() {
      const previous = reads
      await retry.click()
      for (let i=0; i<100 && reads===previous; i++) await new Promise(resolve=>setTimeout(resolve,20))
      assert.ok(reads>previous)
    }
    await refresh()
    await reply.waitFor()
    assert.equal(attempts,1)
    granted = false
    await refresh()
    await reply.waitFor()
    assert.equal(attempts,2)
    denied = true
    await refresh()
    await page.locator('.inq-discussion-error').waitFor()
    assert.equal(await reply.count(),0)
    assert.equal(await confirm.count(),0)
    assert.equal(attempts,2)
    denied = granted = signedIn = false
    await refresh()
    await confirm.waitFor()
    assert.deepEqual([attempts,exchanges,manual,context.pages().length],[3,3,0,1])
    assert.equal(await page.locator('iframe[title="核验 OA 登录状态"]').count(),0)
    signedIn = true
    await confirm.click()
    await reply.waitFor()
    assert.deepEqual([attempts,exchanges,manual],[3,4,1])
    assert.deepEqual(errors,[])
    console.log('PASS: existing OA login, reuse, expiry, denied, logged out, manual return')
  } finally {
    await browser.close()
  }
}
verify().catch(e=>{console.error(e);process.exitCode=1})
