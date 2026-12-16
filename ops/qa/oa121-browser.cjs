// Run against a local Vite build. All origins and API responses are simulated.
const { chromium } = require('playwright-core')
const assert = require('node:assert/strict')
const path = require('node:path')
const dist = path.resolve(process.argv[2] || 'frontend/dist')
const origin = 'https://crm.invalid'
const task = '/tasks/7'
const user = {id: 8, username:'oa-test', name:'联调员工', roles:['sales'], permissions:['task:view'], data_scope:'self'}

async function run() {
  const browser = await chromium.launch({channel:'chrome', headless:true})
  try {
    for (const mode of ['none','valid','expired','reassigned','failed','disabled']) {
      const page = await browser.newPage({serviceWorkers:'block'})
      page.setDefaultTimeout(5500)
      let starts = 0, reads = 0
      const errors = []
      page.on('pageerror', e => errors.push(e.message))
      await page.route('**/*', async route => {
        const req = route.request()
        const url = new URL(req.url())
        if (url.origin !== origin) return route.abort()
        const p = url.pathname
        if (!p.startsWith('/api/')) {
          const file = path.join(dist, p.startsWith('/assets/') ? p : 'index.html')
          return route.fulfill({path:file})
        }
        const ok = data => route.fulfill({json:{code:0,data}})
        if (req.headers().authorization === 'Bearer expired')
          return route.fulfill({status:401,json:{code:40102,message:'expired'}})
        if (p.endsWith('/oidc/mode')) return ok({enabled:mode!=='disabled',required:false})
        if (p.endsWith('/oidc/start')) {
          if (++starts > 1 || url.searchParams.get('next') !== task) return route.abort()
          return route.fulfill({status:302,headers:{location:origin+'/sso/callback?code=test&state=demo'}})
        }
        if (p.endsWith('/oidc/exchange')) {
          if (mode==='failed') return route.fulfill({status:401,json:{code:40101}})
          return ok({next:task,access_token:'active'})
        }
        if (p.endsWith('/auth/me')) return ok(user)
        if (p.endsWith(task)) {
          if (url.searchParams.get('oa_entry') !== 'true') return route.abort()
          reads++
          if (mode==='reassigned') return route.fulfill({status:404,json:{code:40401}})
          return ok({id:7,title:'联调跟进任务',task_type:'followup',customer_id:9,owner_id:8,status:'pending'})
        }
        return ok({items:[],total:0})
      })
      if (['valid','expired','reassigned'].includes(mode)) {
        await page.addInitScript(({user,mode})=>{
          if (location.origin === 'https://crm.invalid' && !localStorage.getItem('crm-auth')) localStorage.setItem('crm-auth',JSON.stringify({
            state:{user,token:mode==='expired'?'expired':'active'},version:0}))
        },{user,mode})
      }
      try {
        await page.goto(origin+task)
        if (mode==='failed') await page.getByText(/OA 登录失败/).first().waitFor()
        else if (mode==='disabled') await page.getByText('进入工作台',{exact:true}).first().waitFor()
        else {
          await page.getByText(mode==='reassigned'?/任务不可用/:/联调跟进任务/).first().waitFor()
          assert.equal(page.url(),origin+task)
          assert.ok(reads)
        }
        assert.equal(starts,['none','expired','failed'].includes(mode)?1:0)
        assert.deepEqual(errors,[])
        console.log(mode,'PASS')
      } catch (e) {
        console.error(mode,page.url(),starts,reads,errors,(await page.locator('body').innerText()).slice(-180))
        throw e
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
run().catch(e=>{ console.error(e);process.exitCode=1 })
