// Simulate the workbench immediately after SSO exchange, before /me returns.
const { chromium } = require('playwright-core')
const assert = require('node:assert/strict')
const path = require('node:path')
const dist = path.resolve(process.argv[2] || 'frontend/dist')
const channel = process.argv[3] || 'msedge'
async function test() {
  const browser = await chromium.launch({ channel, headless: true })
  try {
    for (const dismissed of [true, false]) {
      const page = await browser.newPage({ serviceWorkers: 'block' })
      const errors = []
      page.on('pageerror', e => errors.push(e.message))
      page.setDefaultTimeout(6000)
      await page.addInitScript(dismissed => {
        localStorage.setItem('crm-auth', JSON.stringify({state:{token:'demo',user:null},version:0}))
        localStorage.setItem('initial-password-dismissed:8','1')
        if (dismissed) localStorage.setItem('initial-password-dismissed:oa:8','1')
        window.seen = false
        new MutationObserver(records => {
          for (const r of records) for (const n of r.addedNodes) {
            if (n.textContent?.includes('你的登录账号已生成')) window.seen = true
          }
        }).observe(document,{subtree:true,childList:true})
      }, dismissed)
      await page.route('**/*', async route => {
        const url = new URL(route.request().url()), p = url.pathname
        if (url.origin !== 'https://crm.invalid') return route.abort()
        if (!p.startsWith('/api/')) return route.fulfill({path:path.join(dist,p.startsWith('/assets/') ? p : 'index.html')})
        const ok = data => route.fulfill({json:{code:0,data}})
        if (p.endsWith('/auth/me')) {
          await new Promise(resolve => setTimeout(resolve,150))
          return ok({id:8,username:'example',name:'模拟员工',roles:['salesperson'],permissions:[],data_scope:'self',initial_password_pending:true,can_view_initial_password:true})
        }
        if (p.endsWith('/auth/initial-password')) return ok({user_id:8,initial_password:'demo-only'})
        if (p.endsWith('/oidc/mode')) return ok({enabled:true,required:false})
        return ok({items:[],total:0})
      })
      await page.goto('https://crm.invalid/workbench')
      await page.getByText('模拟员工',{exact:true}).first().waitFor()
      await page.waitForTimeout(600)
      const seen = await page.evaluate(() => window.seen)
      console.log(channel,{dismissed,seen,errors})
      assert.equal(seen,!dismissed)
      assert.deepEqual(errors,[])
      if (!dismissed) {
        await page.getByText('查看初始密码',{exact:true}).click()
        await page.getByText('demo-only',{exact:true}).waitFor()
        assert.equal(await page.evaluate(() => JSON.stringify([localStorage,sessionStorage]).includes('demo-only')),false)
        await page.getByText('我知道了',{exact:true}).click()
        await page.getByText('demo-only',{exact:true}).waitFor({state:'detached'})
        assert.equal(await page.evaluate(() => localStorage.getItem('initial-password-dismissed:oa:8')),'1')
      }
      await page.close()
    }
  } finally { await browser.close() }
}
test().catch(e => { console.error(e); process.exitCode = 1 })
