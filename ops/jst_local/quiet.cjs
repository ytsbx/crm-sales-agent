'use strict'
const fs=require('node:fs')
const path=require('node:path')
const {setTimeout:wait}=require('node:timers/promises')
const HOME='https://www.erp321.com/epaas'
const REPORT='https://ss.erp321.com/profit-report/order-profit'
const FREIGHT='https://src.erp321.com/erp-data/freightStatistics/home'
const SUPPLY='https://innerorder.scm121.com/distribute'
const CHROME='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
const PROFILE=path.join(__dirname,'quiet-profile')
const {tenant,privateDir,inWindow}=require('./browser.cjs')
const allowed=new Set([HOME,REPORT,FREIGHT,SUPPLY])
function originPath(url){const u=new URL(url);return u.origin+u.pathname}
function settings(){
  return {executablePath:CHROME,headless:true,chromiumSandbox:true,acceptDownloads:true,
    viewport:{width:1800,height:2400},locale:'zh-CN',timezoneId:'Asia/Shanghai'}
}
// flock belongs to the open file description shared by the helper and Node.
// Hold the descriptor until Chrome has closed. A process exit releases it too.
async function reserve(dir){
  privateDir(dir)
  const fd=fs.openSync(path.join(dir,'collection.lock'),fs.constants.O_RDWR|fs.constants.O_CREAT|fs.constants.O_NOFOLLOW,0o600)
  try{
    const child=require('node:child_process').spawn('/usr/bin/python3',
      ['-I','-B','-c','import fcntl; fcntl.flock(3,fcntl.LOCK_EX)'],
      {stdio:['ignore','ignore','ignore',fd]})
    const [code]=await require('node:events').once(child,'close')
    if(code!==0)throw Error('CRM_PROFILE_BUSY')
    return ()=>fs.closeSync(fd)
  }catch(e){fs.closeSync(fd);throw e}
}
class Quiet {
  constructor(config){this.company=config.company}
  async start(){
    if (!inWindow()) throw Error('CRM_OFF_HOURS')
    if (!fs.existsSync(PROFILE)) throw Error('CRM_LOGIN_REQUIRED')
    privateDir(PROFILE)
    this.release=await reserve(__dirname)
    try{
      if(!inWindow()) throw Error('CRM_OFF_HOURS')
      this.context=await require('playwright-core').chromium.launchPersistentContext(PROFILE,settings())
    }catch(e){await this.stop();throw e}
    this.page=this.context.pages()[0]||await this.context.newPage()
    this.context.setDefaultTimeout(10000)
  }
  async stop(){
    try{await this.context?.close()}
    finally{this.release?.();this.release=null;this.context=null}
  }
  async goto(url){
    if(!allowed.has(url)) throw Error('CRM_INVALID_REQUEST')
    await this.page.goto(url,{waitUntil:'domcontentloaded',timeout:30000})
    if(url===REPORT) await this.page.locator('#dateFld').waitFor({state:'attached',timeout:15000})
    if(url===HOME){
      for(let i=0;i<25;i++){
        const body=await this.page.locator('body').innerText()
        if(tenant(body,this.company)&&originPath(this.page.url())===HOME) return
        await wait(500)
      }
      throw Error('CRM_LOGIN_REQUIRED')
    }
    if(originPath(this.page.url())!==url) throw Error('CRM_LOGIN_REQUIRED')
  }
  async act(fn,arg){
    if(!inWindow()) throw Error('CRM_OFF_HOURS')
    if(!allowed.has(originPath(this.page.url()))) throw Error('CRM_LOGIN_REQUIRED')
    return this.page.evaluate(fn,arg)
  }
  element(target){return typeof target==='string'?this.page.locator(target):target}
  async click(t){
    const el=this.element(t)
    // Hovering between ERP navigation groups can replace the open submenu.
    if(typeof t!=='string' && await el.evaluate(e=>{
      if(e.matches('span.ding_db_txt') && e.getClientRects().length &&
        /^导出所有符合条件的订单(?:[（(]\d+条[)）])?$/.test(e.innerText.trim())){
        e.click()
        return true
      }
      if(!e.matches('div[class^="title___"]') || !e.getClientRects().length ||
        !['售后(退货退款)','供销订单','订单','订单操作日志','订单运费查询','分销价格及规则设置'].includes(e.innerText.trim())) return false
      e.click()
      return true
    })) {
      await this.page.mouse.move(1400,20)
      return
    }
    return el.click()
  }
  press(t,key){return this.element(t).press(key)}
  fill(t,value){return this.element(t).fill(value)}
  async ref(pattern,which){
    const src=pattern.source
    if(src.includes('订单设置')){
      // The dashboard also contains a shortcut with the same name, in another frame.
      const group=this.page.locator('div[class^="group___"]').filter({hasText:'订单操作'}).filter({hasText:'订单设置'})
      const item=group.locator('div[class^="title___"]').and(this.page.getByText('订单',{exact:true}))
      await item.waitFor({state:'visible'})
      return item
    }
    const label=src.split('"')[1]?.replaceAll('\\','').replace('[^','')
    const special=src.includes('导出所有符合')?/^导出所有符合条件的订单(?:[（(]\d+条[)）])?$/:
      src.includes('订单运费查询')?/^订单运费查询/:src.includes('搜 索')?/^搜\s*索$/:null
    const menu=['数据','分销','报表'].find(s=>src.includes(s+'"')&&src.startsWith('link'))
    for(let n=0;n<22;n++){
      const found=[]
      for(const frame of this.page.frames()){
        if(frame!==this.page.mainFrame() && !(await frame.frameElement().then(e=>e.isVisible()).catch(()=>false))) continue
        const q=src.includes('channel co ids')?frame.locator('#supplierManageQuery_channelCoIds'):
          src.includes('内部单号')&&!src.includes('内部订单号')?frame.getByRole('textbox',{name:'内部单号',exact:true}).or(frame.getByPlaceholder('内部单号',{exact:true})):
          src.startsWith('textbox')?frame.getByPlaceholder(label,{exact:true}).or(frame.getByRole('textbox',{name:label,exact:true})):
          src.startsWith('link')?frame.locator('a').filter({hasText:menu||label}):
          frame.getByText(special||label,{exact:true})
        for(const el of await q.all()) if(await el.isVisible() &&
          (!src.startsWith('link') || (await el.innerText()).trim()===(menu||label))) found.push(el)
      }
      if(found.length===1||found.length&&which==='last')return found.at(-1)
      if(found.length>1)throw Error('CRM_AMBIGUOUS_TARGET')
      await wait(250)
    }
    throw Error('CRM_TARGET_NOT_FOUND')
  }
  async download(ref){
    const dir=path.join(__dirname,'exports')
    privateDir(dir)
    const [download]=await Promise.all([this.page.waitForEvent('download',{timeout:50000}),
      ref.evaluate(e=>{
        if(!e.matches('._dialog_toolbar .tool_blue')||e.innerText.trim()!=='确定'||
          !e.getClientRects().length||e.closest('._dialog_toolbar').querySelectorAll('.tool_blue').length!==1)
          throw Error('CRM_EXPORT_FAILED')
        e.click()
      })])
    const file=path.join(dir,'订单_'+Date.now()+'.xlsx')
    await download.saveAs(file)
    return file
  }
  async freight(){
    const f=this.page.locator('#iframe-DinDanYunFeiChaXun')
    await f.waitFor({state:'visible'})
    const url=new URL(await f.getAttribute('src'),HOME)
    if(originPath(url)!==FREIGHT) throw Error('CRM_EDGE_PAGE_FAILED')
    await this.goto(FREIGHT)
    await this.page.locator('input[placeholder="开始日期"]').waitFor({state:'visible'})
    const guide=this.page.locator('.reactour__popover').getByText(/^(跳过引导|跳过|我知道了|知道了|关闭引导|结束引导)$/)
    if(await guide.isVisible()) await guide.click()
    return true
  }
  async useSupplyTab(){
    const tabs=this.context.pages().filter(p=>p!==this.page&&originPath(p.url())==='https://sc.scm121.com/tradeManage/tower/distribute')
    if(tabs.length!==1)throw Error('CRM_INTERVENTION')
    const f=tabs[0].locator('#tradeManage1')
    await f.waitFor({state:'visible'})
    if(originPath(await f.evaluate(el=>el.src))!==SUPPLY)throw Error('CRM_INTERVENTION')
    this.page=tabs[0]
    await this.goto(SUPPLY)
  }
}
module.exports={Quiet,CHROME,PROFILE,HOME,settings,reserve}
