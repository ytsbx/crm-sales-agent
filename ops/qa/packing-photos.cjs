// 使用本地构建和模拟接口，覆盖 SKU 快捷编辑、包装编辑和按次勾选确认。
const { chromium } = require('playwright-core')
const assert = require('node:assert/strict')
const path = require('node:path')
const dist = path.resolve(process.argv[2] || 'frontend/dist')
const origin = 'https://crm.invalid'
const product = {id: 7, name: '模拟浴桶', jst_style_image_url: origin+'/style.png', created_at: '2026-12-01T00:00:00Z'}
const sku = {id: 1, product_id: 7, name: '模拟浴桶【圆形方管支架一体T版】73号桶身黑色星空',
  code: 'TEST-BODY-01', sku_code: 'TEST-BODY-01', sku_type:'single', status:'active', warehouses:{},
  jst_remark:'第二批', product_sku_count:1, source_image_url: origin+'/black.png', bulk_length:710, bulk_width:105, bulk_height:720}
const candidates = [
  {id: 2, code:'TEST-BODY-02', name:'模拟浴桶【圆形方管支架一体T版】73号桶身嫩嫩粉', source_image_url:origin+'/pink.png'},
  {id: 3, code:'TEST-BODY-03', name:'模拟浴桶【圆形方管支架一体T版】73号桶身紫星空', display_photo_id: 17,real_photo_id: 21},
  {id: 4, code:'TEST-BODY-04', name:'模拟浴桶【圆形方管支架一体T版】73号桶身蓝粉渐变', source_image_url:origin+'/blue.png'},
]
const otherStyles = ['蓝色','粉色'].map((color,i)=>({
  id:9+i, code:'B-'+(i+1), style_code:'B', size_label:'93 × 54 × 54 cm',
  name:'模拟浴桶【椭圆】'+color+';93×54×54cm',
  source_image_url:origin+(i?'/pink.png':'/blue.png')
}))
const impact = [
  {id:5,code:'SET-A',name:'模拟浴桶套装',bundle:true,main_image_url:sku.source_image_url,main_image_code:sku.code},
  {id:6,code:'SET-B',name:'组合封面',bundle:true,has_crm_cover:true,real_photo_id:22},
  {id:7,code:'STYLE',name:'仅有款式图',bundle:false,source_image_url:origin+'/bad.png', product_image_url:product.jst_style_image_url},
  {id:8,code:'EMPTY',name:'暂无原图',bundle:false},
]
const image = color => ({contentType:'image/svg+xml', body:`<svg xmlns="http://www.w3.org/2000/svg" width="180" height="130">
  <path fill="${color}" d="M29 29H151L143 98Q90 129 37 98Z"/><ellipse cx="90" cy="29" rx="61" ry="17" fill="#f3f5fa" stroke="${color}" stroke-width="7"/>
  <path fill="none" stroke="white" stroke-width="4" d="M50 45L56 104M130 45L124 104"/></svg>`})

const inner = {bulk_length:710,bulk_width:105,bulk_height:720}
const outer = {carton_length:780,carton_width:700,carton_height:780}
const fields = [...Object.keys(inner),...Object.keys(outer),'carton_qty']
const blank = keys => Object.fromEntries(keys.map(k=>[k,null]))
const item = (row,current) => ({...row,current,version:'preview-'+row.id})
const target = ({id,version}) => ({id,version})

async function run() {
  const browser = await chromium.launch({channel:'chrome', headless:true})
  try {
    for (const mode of ['overview','detail','real-photo','no-file','mixed','copy','conflict',
      'clear','clear-detail','clear-qty','color','outer','qty','clear-outer','cancel','only','clear-only','alone','detail-multi',
      'plan','preview-failure','card-cancel']) {
      const cross = ['mixed','copy','conflict'].includes(mode)
      const reset = mode.startsWith('clear')
      const detail = mode.includes('detail')
      const card = mode==='card-cancel'
      const cancel = card || mode==='cancel'
      const photoChecks = ['overview','detail','real-photo','no-file'].includes(mode)
      const only = ['only','clear-only'].includes(mode)
      const qty = mode.endsWith('qty')
      const plan = mode==='plan'
      const carton = mode.endsWith('outer') || plan || card
      const fromPink = ['clear','outer','qty','cancel','only','clear-only'].includes(mode)
      const group = qty ? {carton_qty:4} : carton ? outer : inner
      const changes = reset ? blank(Object.keys(group)) : qty ? {carton_qty:5} :
        carton ? {...outer,carton_length:810} : {...inner,bulk_length:720}
      if (mode==='detail-multi') Object.assign(changes,blank(Object.keys(outer)),{carton_qty:6})
      if (plan) changes.carton_qty = 5
      let filteredOut = false
      let source = {...sku,...outer,carton_qty:4}
      if (plan) source = {...source,...blank(Object.keys(changes)),packing_choices:[[810,700,780,5]]}
      if (cross) source = {...source,style_code:'A',name:'模拟浴桶【椭圆】黑色93*54*54',size_label:'93 × 54 × 54'}
      if (detail || mode==='real-photo') source = {...source,source_image_url:null,real_photo_id:18}
      if (fromPink) source = {...source,...candidates[0],sku_code:candidates[0].code}
      if (mode==='color') source = {...source,code:'TEST-OVAL-01',sku_code:'TEST-OVAL-01',name:'模拟浴桶【椭圆】黄色巴鲁狮93*54*54'}
      const before = Object.fromEntries(fields.map(key=>[key,source[key]]))
      const previous = {...inner,bulk_length:730,...outer,carton_length:800,carton_qty:3}
      const peers = [sku,...candidates].filter(row=>row.id!==source.id)
      const items = cross ? (mode==='mixed'?[item({...candidates[0],name:'模拟浴桶【椭圆】粉色93*54*54'},blank(fields))]:[])
        : mode==='color' ? [item({...candidates[0],code:'TEST-OVAL-02',name:'模拟浴桶【椭圆】摩羯绿;93*54*54'},blank(fields))]
        : mode==='alone' ? [] : peers.map((row,i)=>item(row, !reset && i===2 ? blank(fields) : previous))
      const copies = cross ? otherStyles.map(row=>item(row,blank(fields))) : []
      const preview = {source:item(source,before),items,copy_items:copies,changes}
      const previews = [], commits = []
      const user = {id: 8, username:'qa',name:'测试',roles:['sales'],data_scope:'self',permissions:['product:view','product:manage']}
      if (mode !== 'no-file') user.permissions.push('file:view','file:manage')
      const page = await browser.newPage({serviceWorkers:'block',viewport:mode==='no-file'?{width:1280,height:720}:{width:1520,height:870}})
      page.setDefaultTimeout(5000)
      const errors = [], privateReads = []
      page.on('pageerror', e => errors.push(e.message))
      await page.addInitScript(user => localStorage.setItem('crm-auth',JSON.stringify({state:{user,token:'test'},version:0})),user)
      await page.route('**/*',async route => {
        const req = route.request()
        const url = new URL(req.url()), p = url.pathname
        if (url.origin !== origin) return route.abort()
        if (p.endsWith('/bad.png')) return route.fulfill({status:404})
        if (p.endsWith('.png')) return route.fulfill(image(({'/black.png':'#384861','/pink.png':'#e598b3','/blue.png':'#8abeee'})[p]||'#5f8e79'))
        if (!p.startsWith('/api/')) return route.fulfill({path:path.join(dist,p.startsWith('/assets/') ? p : 'index.html')})
        const ok = data => route.fulfill({json:{code:0,data}})
        if (req.method()==='PATCH' || p.endsWith('/packing-links') || p.endsWith('/packing-mode')) {
          errors.push('绕过确认直接写入 '+p)
          return route.fulfill({status:400})
        }
        if (p.endsWith('/auth/me')) return ok(user)
        if (p.endsWith('/oidc/mode')) return ok({enabled:false,required:false})
        if (['/dictionaries','/files','/departments'].some(s=>p.endsWith(s))) return ok([])
        if (p.endsWith('/business-prices')) return ok(null)
        if (p.endsWith('/products/7')) return ok(product)
        if (p.endsWith('/products/7/skus')) return ok([{...source,source_image_url:null}])
        if (p.endsWith('/business/sku/files/batch')) return ok({1:[{id:18,category:'real_photo',mime_type:'image/png'}]})
        if (p.endsWith('/skus/overview')) return ok({items:filteredOut?[]:[source],total:filteredOut?0:1,page:1,page_size:30})
        if (p.endsWith('/packing-impact')) return ok(impact)
        if (p.includes('/crm-covers/') || p.endsWith('/preview')) {
          privateReads.push(p)
          return route.fulfill(image('#9363a6'))
        }
        if (p.endsWith('/packing-batch')) {
          if (!p.endsWith('/skus/'+source.id+'/packing-batch') || req.method()!=='POST') errors.push('错误的操作入口 '+p)
          const payload = req.postDataJSON()
          if (!('targets' in payload)) {
            previews.push(payload)
            if (mode==='preview-failure') return route.fulfill({status:422,json:{code:42201,message:'暂时无法读取同款商品'}})
            return ok(preview)
          }
          commits.push(payload)
          if (mode==='conflict') return route.fulfill({status:409,json:{code:40901,message:'箱规或商品资料已变化，请刷新后重新选择'}})
          filteredOut = mode==='mixed'
          source = {...source,...changes}
          return ok({count:payload.targets.length+1})
        }
        return ok({items:[],total:0})
      })
      try {
        await page.goto(origin+(card?'/products/7?tab=card':detail?'/products/7?tab=skus':'/products'))
        const checks = detail ? ['查看商品 '+sku.code+' 的完整聚水潭备注'] : mode==='overview'
          ? ['查看 '+sku.code+' 的库存详情','编辑 '+sku.code+' 分类','删除编码 '+sku.code] : []
        for (const name of checks) {
          await page.getByRole('button',{name,exact:true}).first().click()
          const modal = page.locator('.semi-modal:visible').first()
          await modal.locator('.sku-summary img').waitFor()
          await modal.locator('.semi-modal-close').click()
          await modal.waitFor({state:'hidden'})
        }
        const editLabel = card ? '编辑资料' : detail ? '编辑' : (qty?'编辑装箱数 ':carton?'编辑外箱箱规 ':'编辑内箱箱规 ')+source.code
        const editButton = card
          ? page.locator('.product-sales-head-actions button').filter({hasText:editLabel})
          : page.getByRole('button',{name:editLabel,exact:true}).first()
        await editButton.click()
        const editor = page.locator(card?'.product-sales-edit-sheet':detail?'.semi-modal:visible':'.sku-edit-panel').first()
        const length = card ? editor.getByPlaceholder('长',{exact:true}) : editor.locator('input').first()
        const large = page.locator('.semi-modal:visible').last()
        if (plan) {
          assert.equal(await length.inputValue(),'')
          await editor.getByText('推荐装箱方案',{exact:true}).waitFor()
        } else if (reset) {
          await editor.getByRole('button',{name:detail?'清空内箱箱规（cm）':'清空',exact:true}).click()
          assert.equal(await length.inputValue(),'')
        } else {
          await length.fill(qty?'5':carton?'81':'72')
          if (card) {
            await editor.locator('label').filter({hasText:/^备注$/}).locator('input').fill('仅预览，不保存')
            await editor.locator('label').filter({hasText:/^审核人$/}).locator('input').fill('测试')
          }
          if (mode==='detail-multi') {
            await editor.getByRole('button',{name:'清空外箱箱规（cm）',exact:true}).click()
            await editor.locator('input').last().fill('6')
          }
        }
        if (photoChecks) {
          await editor.locator('.sku-summary img').first().waitFor()
          assert.equal(privateReads.some(p=>p.includes('/crm-covers/')),false)
          await editor.locator('summary').click()
          await editor.getByText('主品图',{exact:true}).waitFor()
          await editor.getByText('款式图',{exact:true}).waitFor()
          await editor.locator('.packing-dependents .sku-summary').last().getByText('暂无图片').waitFor()
          if (mode!=='no-file') await editor.locator('.packing-dependents .sku-summary').nth(1).locator('img').waitFor()
          await editor.locator('.sku-summary img').first().click()
          await large.locator('img[alt="'+sku.code+'"]').waitFor()
          await large.locator('.semi-modal-close').click()
          assert.equal(await length.inputValue(),'72')
        }
        assert.equal(commits.length,0)
        if (plan) await editor.locator('.packing-plan-options button').click()
        else await editor.locator('button').filter({hasText:/^保存$/}).click()
        const dialog = page.locator('.semi-modal').filter({hasText:/核对箱规变更|确认清空箱规/}).first()
        const selected = []
        if (mode==='preview-failure') {
          await page.getByText(/暂时无法读取同款商品/).first().waitFor()
          assert.equal(await dialog.count(),0)
        } else if (mode!=='alone') {
          await dialog.locator('.packing-source img').first().waitFor()
          assert.equal(previews.length,1)
          assert.equal(commits.length,0)
          assert.deepEqual(errors,[])
          assert.equal(await dialog.locator(':checked').count(),0)
          assert.ok(await dialog.getByRole('button',{name:reset?'确认清空':'确认修改',exact:true}).isDisabled())
          const rows = dialog.locator('.packing-candidate')
          assert.equal(await rows.count(),items.length+copies.length)
          assert.ok((await dialog.locator('.packing-source').innerText()).includes(source.code))
          const changedValues = dialog.locator('.packing-source .packing-comparison strong')
          if (reset) assert.deepEqual(await changedValues.allTextContents(),['清空'])
          if (plan) assert.deepEqual(await changedValues.allTextContents(),['81 × 70 × 78 cm','5 件/箱'])
          if (mode==='detail-multi') assert.deepEqual(await changedValues.allTextContents(),['72 × 10.5 × 72 cm','清空','6 件/箱'])
          if (mode==='color') await dialog.getByText(items[0].code, {exact:true}).first().waitFor()
          if (photoChecks) {
            await rows.nth(2).locator('img').waitFor()
            const currentImage = await dialog.locator('.packing-source img').first().getAttribute('src')
            if (source.source_image_url) assert.equal(currentImage,source.source_image_url)
            else assert.match(currentImage,/^blob:/)
            assert.equal(await rows.first().locator('img').getAttribute('src'),candidates[0].source_image_url)
            assert.equal(await rows.last().locator('img').getAttribute('src'),candidates[2].source_image_url)
            if (mode==='no-file') {
              await rows.nth(1).getByText('暂无图片').waitFor()
              assert.deepEqual(privateReads,[])
            } else {
              await rows.nth(1).locator('img').waitFor()
              assert.equal(await rows.locator('img').count(),3)
              assert.match(await rows.nth(1).locator('img').getAttribute('src'),/^blob:/)
              assert.ok(privateReads.some(p=>p.endsWith('/files/17/preview')))
              assert.ok(!privateReads.some(p=>p.match(/files\/(21|22)\//)))
            }
          }
          if (photoChecks || cross) {
            const row = rows.filter({hasText:cross?'B-1':candidates[0].code})
            const img = page.locator('img[alt="'+(cross?'B-1':candidates[0].code)+'"]')
            await row.locator('img').click()
            await img.waitFor()
            await page.keyboard.press('Escape')
            await img.waitFor({state:'detached'})
            assert.equal(await dialog.locator(':checked').count(),0)
          }
          if (cross) {
            const group = dialog.getByRole('region',{name:'跨款复制'})
            assert.equal(await group.getByRole('checkbox').count(),2)
            assert.equal(await group.getByRole('button',{name:/全选/}).count(),0)
            assert.match(await group.innerText(),/款号 B/)
          }
          if (items.length && !only) {
            const first = rows.filter({hasText:items[0].code})
            // 有原值的同款也可主动勾选。嫩嫩粉作起点时，第一个候选为黑色星空。
            if (fromPink) {
              assert.deepEqual(await first.locator('.packing-before').allTextContents(),[qty?'3 件/箱':carton?'80 × 70 × 78 cm':'73 × 10.5 × 72 cm'])
              assert.ok((await first.innerText()).includes(sku.code))
            }
            await first.getByRole('checkbox').check()
            selected.push(target(items[0]))
            if (photoChecks) {
              await rows.last().locator('label').first().click()
              selected.push(target(items[2]))
            }
          }
          if (cross) {
            const group = dialog.getByRole('region',{name:'跨款复制'})
            assert.equal(await group.locator(':checked').count(),0)
            await group.getByRole('checkbox').last().check()
            selected.push(target(copies[1]))
          }
          assert.equal(await dialog.locator(':checked').count(),selected.length)
          const unchanged = dialog.locator('.packing-candidate[data-selected="false"]')
          assert.equal(await unchanged.locator('.packing-comparison strong').count(),0)
          assert.equal(await unchanged.filter({hasNotText:'不变'}).count(),0)
          if (mode === 'clear') {
            assert.equal(await dialog.locator('.packing-candidate[data-selected="true"] .packing-clear').count(),1)
            assert.equal(await unchanged.count(),2)
          }
          if (mode==='only') {
            await rows.first().getByRole('checkbox').check()
            assert.equal(await dialog.locator(':checked').count(),1)
          }
          if (process.env.PACKING_QA_DIR && ['mixed','copy','conflict','clear','outer','detail-multi'].includes(mode))
            await dialog.screenshot({path:path.join(process.env.PACKING_QA_DIR,mode+'.png'),animations:'disabled'})
          assert.equal(commits.length,0)
          const action = cancel ? '取消' : only ? (reset?'仅清空当前商品':'仅保存当前商品')
            : new RegExp((reset?'确认清空':'确认修改')+'.*'+(selected.length+1)+' *个')
          await dialog.getByRole('button',{name:action,exact:true}).click()
          if (mode==='conflict') await page.getByText(/箱规或商品资料已变化/).first().waitFor()
          else await dialog.waitFor({state:'hidden'})
        } else {
          await editor.waitFor({state:'hidden'})
          assert.equal(await dialog.count(),0)
        }
        assert.equal(previews.length,1)
        const payload = previews[0]
        assert.deepEqual(Object.keys(payload).sort(),['changes','expected_fields'])
        const keys = Object.keys(payload.changes)
        assert.ok(keys.every(k=>k in changes))
        assert.deepEqual({...before,...payload.changes},{...before,...changes})
        assert.deepEqual(payload.expected_fields,Object.fromEntries(keys.map(k=>[k,before[k]==null?null:String(before[k])])))
        if (cancel || mode==='preview-failure') {
          assert.deepEqual(commits,[])
          assert.equal(source.bulk_length,710)
          if (card) {
            await editor.waitFor()
            assert.equal(Number(await length.inputValue()),81)
          }
        } else {
          assert.deepEqual(commits,[{...payload,baseline:preview.source.version,targets:selected}])
          if (mode==='conflict') assert.equal(source.bulk_length,710)
          else if (mode==='mixed') await editButton.waitFor({state:'detached'})
          else if (reset || carton || qty) {
            await editor.waitFor({state:'hidden'})
            await editButton.click()
            await length.waitFor()
            assert.equal(await length.inputValue(),reset?'':qty?'5':'81')
          }
        }
        assert.deepEqual(errors,[])
        console.log(mode,'PASS')
      } catch(e) {
        console.log(mode,errors,(await page.locator('body').innerText()).slice(-450))
        throw e
      } finally { await page.close() }
    }
  } finally { await browser.close() }
}
run().catch(error => {console.error(error); process.exitCode=1})
