'use strict'
const fs = require('node:fs/promises')
const path = require('node:path')
const { chromium } = require('/opt/crm-jst-browser-login/playwright')
const profile = '/var/lib/crm-jst-browser/profile'
const downloads = '/var/lib/crm-jst-browser/exports'
const checkOnly = process.argv.includes('--check-only')
const pricing = process.argv.includes('--pricing')
const costMode = process.argv.includes('--cost')
const labelMode = process.argv.includes('--special-labels')
const splitReferences = process.argv.includes('--split-references')
const parentMode = process.argv.includes('--split-parents')
const orders = process.argv.slice(2).filter(arg => !['--special-labels','--check-only','--cost','--pricing','--split-references','--split-parents'].includes(arg))
const validOrder = parentMode ? /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/ : /^\d{1,16}$/
if (!orders.length || orders.length > (parentMode ? 12 : 50) || new Set(orders).size !== orders.length ||
    orders.some(id => !validOrder.test(id)) || (parentMode && (splitReferences || labelMode || pricing || costMode))) {
  console.error('订单查询范围无效')
  process.exit(2)
}

async function firstVisible(page, get, timeout = 45000, last = false) {
  const deadline = Date.now() + timeout
  do {
    const frames = last ? [...page.frames()].reverse() : page.frames()
    for (const frame of frames) {
      try {
        const matches = await get(frame).all()
        if (last) matches.reverse()
        for (const match of matches) if (await match.isVisible()) return match
      } catch {}
    }
    if (Date.now() < deadline) await page.waitForTimeout(300)
  } while (Date.now() < deadline)
  return null
}
const text = (value, exact = true) => frame => frame.getByText(value, {exact})
const button = (name) => frame => frame.getByRole('button', {name,exact:true})
async function need(page, get, label, timeout, last) {
  const locator = await firstVisible(page, get, timeout, last)
  if (!locator) throw Error('未找到：'+label)
  return locator
}
async function orderFilter(page) {
  return await firstVisible(page,frame=>frame.getByRole('textbox',{name:'内部订单号',exact:true}),4500)
    ?? await need(page,frame=>frame.locator('input[placeholder*="批量搜索"]').first(),'内部订单号')
}
async function scope(page, values, timeout) {
  await need(page,text(new RegExp(`总共\\s*\\d+\\s*页\\s*${values.length}\\s*条记录`),false),'指定订单的结果数',timeout)
  const filter = await orderFilter(page)
  if ((await filter.inputValue()).trim() !== values.join(',')) throw Error('内部订单号筛选值不一致')
  await need(page,text(new RegExp(`^(?:${values.join('|')})$`)),'对应的可见内部订单号',5000)
  // The table virtualizes rows. The importer checks every order ID in the downloaded file.
}
async function parentQuery(page, references) {
  const label = await need(page, frame=>frame.locator('label[for="status_split"]:visible'), '被拆分', 6000)
  const frame = await (await label.elementHandle()).ownerFrame()
  const status = frame.locator('#status_split')
  const filter = frame.locator('#so_id:visible')
  const exact = frame.locator('#so_id_match_btn.on:visible')
  const search = frame.locator('.btn_search:visible').filter({hasText:/^组合查询$/})
  if (await filter.count() !== 1 || await exact.count() !== 1 || await search.count() !== 1)
    throw Error('原单号精确组合查询入口不明确')
  if (!await status.isChecked()) await label.click()
  await filter.fill(references.join(','))
  const read = async () => {
    if (!await status.isChecked() || await filter.inputValue() !== references.join(',') ||
        await exact.count() !== 1) throw Error('原单号或被拆分筛选条件发生变化')
    const grid = await need(page, f=>f.locator('#_jt_body:visible'), '订单结果', 6000)
    const owner = await (await grid.elementHandle()).ownerFrame()
    return owner.evaluate(() => {
      const pages = [...document.body.innerText.matchAll(/总共\s*1\s*页\s*(\d+)\s*条记录/g)]
      const rows = [...document.querySelectorAll('._jt_row ._jt_cell_o_id .o_id')]
        .filter(node=>node.getClientRects().length)
        .map(node=>[node.innerText.trim(), !!node.closest('._jt_row').querySelector('._jt_cell_o_id [title="拆分单"]')])
      return {count:pages.length===1 ? Number(pages[0][1]) : null, rows}
    })
  }
  await page.setViewportSize({width:1800,height:Math.min(4400,620+references.length*160)})
  await search.click()
  await page.waitForTimeout(4500)
  const first = await read()
  const ids = first.rows.map(([id])=>id)
  if (first.count !== ids.length || first.count > references.length || new Set(ids).size !== ids.length ||
      first.rows.some(([id,split])=>!/^\d{1,16}$/.test(id) || split))
    throw Error('网页未返回完整且独立的父单范围')
  const assertScope = async () => {
    if (JSON.stringify(await read()) !== JSON.stringify(first))
      throw Error('父单导出范围发生变化')
  }
  await assertScope()
  return {ids, assertScope}
}

async function hideIntro(page) {
  const intro = await firstVisible(page,text('说明'),1800)
  if (!intro) return
  const close = await firstVisible(page,frame => frame.getByRole('button',{name:/Close|关闭/}),1000,true)
  if (close) await close.click({timeout:2000}).catch(()=>{})
  else await page.mouse.click(1019,328)
}

async function splitOrderReferences(page, values) {
  await page.setViewportSize({width:1800,height:Math.min(4400, 620 + values.length*160)})
  const count = new RegExp(`总共\\s*1\\s*页\\s*${values.length}\\s*条记录`)
  const pager = await need(page,text(count,false),'拆单完整列表',8000)
  const frame = await (await pager.elementHandle()).ownerFrame()
  const grid = frame.locator('#_jt_body')
  const read = (field) => grid.evaluate((element, selector) => ({
    top: element.scrollTop,
    rows: Array.from(element.querySelectorAll('._jt_row'))
      .filter(row => row.getClientRects().length)
      .map(row => {
        const cell = row.querySelector(selector)
        const content = cell?.innerText.trim() || ''
        return [row.getAttribute('index'), content,
          !!row.querySelector('._jt_cell_o_id [title="拆分单"]')]
      }),
  }), field)
  const at = async (end) => {
    await grid.evaluate((el, right) => { el.scrollLeft = right ? el.scrollWidth : 0 }, end)
    // The site recycles cells on horizontal scroll and reflows the row heights.
    await page.waitForTimeout(550)
    const selector = end ? '._jt_cell_pre_so_id' : '._jt_cell_o_id .o_id'
    for (let n=0; n<20; n++) {
      const result = await read(selector)
      if (result.rows.length === values.length && result.rows.every(row=>/^\d+$/.test(row[0] || '') && (end || row[1]))
          && (!end || await grid.evaluate(el=>!!el.querySelector('._jt_row ._jt_cell_pre_so_id')))) return result
      await page.waitForTimeout(100)
    }
    throw Error('拆单网页未返回完整列')
  }
  const left = await at(false)
  const right = await at(true)
  const again = await at(false)
  if (left.top !== right.top || left.top !== again.top || JSON.stringify(left.rows) !== JSON.stringify(again.rows)
      || new Set(left.rows.map(row=>row[0])).size !== values.length
      || new Set(left.rows.map(row=>row[1])).size !== values.length
      || left.rows.some((row,i)=>!values.includes(row[1]) || row[0]!==right.rows[i][0])) {
    throw Error('拆单网页行位置不一致')
  }
  const hits = left.rows.flatMap((row,i) => row[2] && /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(right.rows[i][1])
    ? [{oid:row[1], original:right.rows[i][1]}] : [])
  return hits
}

;(async()=>{
  const context=await chromium.launchPersistentContext(profile,{
    executablePath:'/usr/bin/google-chrome',args:['--restore-last-session'],headless:true,chromiumSandbox:true,
    acceptDownloads:true, viewport:{width:1280,height:840},
  }).catch(error=>{
    // Only a failed launch is safe to retry. Never replay a submitted export.
    if (pricing && /ProcessSingleton|SingletonLock|user data directory is already in use/i.test(error.message))
      throw Error('CRM_PROFILE_BUSY')
    throw error
  })
  try{
    await fs.mkdir(downloads,{recursive:true,mode:0o700})
    const page=context.pages()[0] ?? await context.newPage()
    await page.goto('https://www.erp321.com/epaas',{waitUntil:'domcontentloaded',timeout:60000})
    if (await firstVisible(page,text('账号密码登录'),2800)) throw Error('聚水潭登录已失效，请人工登录')
    const reminder=await firstVisible(page,text(/订购到期或即将到期店铺\/异常提醒/,false),4500)
    if (reminder) await page.mouse.click(1172,162)
    if (await firstVisible(page,text('点击Logo图标，可快速搜索菜单！'),1000)) await page.mouse.click(347,36)
    await page.mouse.click(30,82)
    await need(page,text('订单操作'),'订单菜单')
    await page.mouse.click(121,67)
    await need(page,text('内部订单号'),'订单表')
    let parentScope
    if (parentMode) {
      parentScope = await parentQuery(page, orders)
      if (!parentScope.ids.length) {
        console.log(JSON.stringify({ids:[]}))
        return
      }
    } else {
      const filter=await orderFilter(page)
      await filter.fill(orders.join(','))
      await filter.press('Enter')
      try {
        await scope(page,orders,pricing ? 12000 : undefined)
      } catch (error) {
        // Only a scheduling hint. Never download a partial grid.
        if (!pricing || error.message !== '未找到：指定订单的结果数') throw error
        const current = await orderFilter(page)
        if ((await current.inputValue()).trim() !== orders.join(',')) throw error
        await page.setViewportSize({width:1700,height:4200})
        await page.waitForTimeout(900)
        const grids = await Promise.all(page.frames().map(frame => frame.evaluate(() => ({
          ids: Array.from(document.querySelectorAll('._jt_row ._jt_cell_o_id .o_id'))
            .filter(e=>e.getClientRects().length).map(e=>e.innerText.trim()),
          counts: Array.from(document.body.innerText.matchAll(/总共\s*1\s*页\s*(\d+)\s*条记录/g),m=>Number(m[1]))
        })).catch(()=>null)))
        const visible = grids.filter(g=>g && g.ids.length)
        if (visible.length !== 1) throw error
        const {ids,counts} = visible[0]
        if (counts.length === 1 && counts[0] === ids.length && ids.length && ids.length < orders.length &&
            new Set(ids).size === ids.length && ids.every(id=>orders.includes(id))) {
          throw Error('CRM_SCOPE_PARTIAL:'+ids.join(','))
        }
        throw error
      }
    }
    if (splitReferences) {
      console.log(JSON.stringify(await splitOrderReferences(page,orders)))
      return
    }
    if (labelMode) {
      await page.setViewportSize({width:2000,height:Math.min(4600,550+orders.length*160)})
      await page.waitForTimeout(900)
      await scope(page,orders)
      const hits = []
      for (const frame of page.frames()) {
        hits.push(...await frame.evaluate(() => {
          const rows = []
          for (const node of document.querySelectorAll('._jt_row ._jt_cell_o_id .o_id')) {
            if (!node.getClientRects().length) continue
            const row = node.closest('._jt_row')
            const labels = row.querySelector('._jt_cell_labels')
            const ref = row.querySelector('._jt_cell_so_id')
            if (!labels?.getClientRects().length || !ref?.getClientRects().length) continue
            const tags = labels.innerText.trim()
            rows.push({oid:node.innerText.trim(), ref:ref.innerText.trim(),
              marked:!tags || /^(?:-|—|加载中|\.\.\.)$/.test(tags) ? null
                : tags.split(/[,，、;；|\s]+/).includes('特殊单') ? true
                : tags.includes('特殊单') ? null : false})
          }
          return rows
        }))
      }
      if (hits.length !== orders.length || new Set(hits.map(r=>r.oid)).size !== orders.length ||
          hits.some(r=>!orders.includes(r.oid))) throw Error('订单标签范围不一致')
      console.log(JSON.stringify(hits))
      return
    }
    const estimates = {}
    if (pricing) {
      await page.setViewportSize({width:1800,height:Math.min(4600,550+orders.length*160)})
      await page.waitForTimeout(900)
      for (const f of page.frames()) {
        const rows = await f.evaluate(ids=>Array.from(document.querySelectorAll('._jt_row ._jt_cell_o_id .o_id'))
          .filter(x=>ids.includes(x.innerText.trim()) && x.getClientRects().length)
          .map(x=>[x.innerText.trim(),Array.from(x.closest('._jt_row').querySelectorAll('._jt_cell'))
            .filter(c=>c.getClientRects().length && /^-?[\d.]+\([\d.]+-[\d.]+-[\d.]+\)$/.test(c.innerText.trim()))
            .map(c=>[c.className,c.innerText.trim()])]),orders).catch(()=>[])
        for (const [id, matches] of rows) {
          if (matches.length!==1) continue
          const [field,formula]=matches[0]
          estimates[id]={field,formula}
        }
      }
      await page.setViewportSize({width:1280,height:840})
      await page.waitForTimeout(500)
    }
    if (parentScope) await parentScope.assertScope()
    await page.mouse.click(793,105)
    await hideIntro(page)
    if (parentScope) await parentScope.assertScope()
    else await scope(page,orders)
    const option=await need(page,text('导出所有符合条件的订单',false),'导出已筛订单')
    await option.click({timeout:8000})
    await need(page,text(/正在操作导出订单/,false),'导出确认说明')
    const template = pricing ? 'CRM分销核价' : costMode ? 'CRM成本核对' : 'CRM供销金额核对'
    const box = await need(page, f => f.locator('#template_dom:visible'), '导出模板', 5000)
    const frame = await (await box.elementHandle()).ownerFrame()
    const dialog = frame.locator('._dialog_toolbar:visible .tool_blue').filter({hasText:/^确定$/})
    if (await box.inputValue() !== template) {
      await box.click({timeout:3000})
      const choices = frame.locator('._cbb_item').filter({has:frame.locator('input[name="_cbb_template_dom"]')})
      const target = choices.filter({hasText:new RegExp('^' + template + '$')})
      await target.locator('label').waitFor({state:'visible',timeout:3000})
      if (!await target.locator('input').isChecked()) await target.locator('label').click({timeout:3000})
      for (const choice of await choices.all()) {
        const label = choice.locator('label')
        if ((await label.textContent()).trim() !== template && await choice.locator('input').isChecked())
          await label.click({timeout:3000})
      }
      await frame.getByText(/正在操作导出订单/).last().click({timeout:3000})
    }
    if (await box.inputValue() !== template || await dialog.count() !== 1)
      throw Error('导出模板或确认按钮不唯一')
    if (checkOnly) { console.log('EXACT_EXPORT_SCOPE_VERIFIED'); return }
    const pending=page.waitForEvent('download',{timeout:45000}).catch(()=>null)
    await dialog.click({timeout:5000})
    if (await firstVisible(page,text('授权验证'),2500)) throw Error('要求短信验证，暂停自动导出')
    if (await firstVisible(page,text(/相同的条件不要频繁导出/,false),400)) throw Error('同条件导出冷却中')
    const file=await pending
    if(!file) {
      if (await firstVisible(page,text('授权验证'),100)) throw Error('要求短信验证，暂停自动导出')
      if (await firstVisible(page,text(/相同的条件不要频繁导出/,false),100)) throw Error('同条件导出冷却中')
      if (await firstVisible(page,text(/正在操作导出订单/,false),100)) throw Error('导出确认仍未关闭')
      throw Error('服务器未按时收到文件')
    }
    const name=file.suggestedFilename()
    if (!/^订单_[\d_]+\.xlsx$/.test(name)) throw Error('导出文件名异常')
    const target=path.join(downloads,name)
    await file.saveAs(target)
    console.log(parentScope ? JSON.stringify({target,ids:parentScope.ids}) :
      pricing ? JSON.stringify({target,estimates}) : target)
  }finally{await context.close()}
})().catch(e=>{console.error(e.message.split('\n')[0]);process.exitCode=1})
