'use strict'
// Manual setup only. Neither the worker nor the remote request dispatcher calls this program.
const fs=require('node:fs')
const path=require('node:path')
const {CHROME,PROFILE,HOME,reserve}=require('./quiet.cjs')
const {privateDir,tenant}=require('./browser.cjs')
async function signin(){
  process.umask(0o077)
  privateDir(__dirname)
  if(!fs.existsSync(path.join(__dirname,'paused')) || process.argv[2]!=='--manual')
    throw Error('pause first')
  const config=JSON.parse(fs.readFileSync(path.join(__dirname,'edge.json'),'utf8'))
  fs.mkdirSync(PROFILE,{recursive:true,mode:0o700})
  privateDir(PROFILE)
  const release=await reserve(__dirname)
  try{
  if(!fs.existsSync(path.join(__dirname,'paused'))) throw Error('pause first')
  const ctx=await require('playwright-core').chromium.launchPersistentContext(PROFILE,{
    executablePath:CHROME,headless:false,chromiumSandbox:true,acceptDownloads:false,
    viewport:null,locale:'zh-CN',timezoneId:'Asia/Shanghai'})
  try{
    const page=ctx.pages()[0]||await ctx.newPage()
    await page.goto(HOME,{waitUntil:'domcontentloaded'})
    console.log('等待本人登录')
    for(let i=0;i<600;i++){
      for(const tab of ctx.pages()){
        const url=new URL(tab.url())
        if(url.origin+url.pathname!==HOME)continue
        const text=await tab.locator('body').innerText({timeout:2000}).catch(()=>'')
        try{
          if(tenant(text,config.company)){
            console.log('公司核对通过')
            return
          }
        }catch(e){if(e.message==='CRM_COMPANY_MISMATCH')throw e}
      }
      await new Promise(r=>setTimeout(r,1000))
    }
    throw Error('expired')
  }finally{await ctx.close()}
  }finally{release()}
}
signin().catch(()=>{console.error('登录未完成，保留暂停');process.exitCode=1})
