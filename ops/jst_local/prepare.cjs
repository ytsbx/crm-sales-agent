'use strict'
const fs = require('node:fs')
const path = require('node:path')
const {privateDir} = require('./browser.cjs')
function install(dest, instance, company) {
  process.umask(0o077)
  privateDir(dest)
  if(!/^[a-zA-Z0-9-]{4,64}$/.test(instance) || !/^.{3,90}公司$/u.test(company)) throw Error('Edge 配置不完整')
  fs.mkdirSync(path.join(dest,'exports'),{recursive:true,mode:0o700})
  privateDir(path.join(dest,'exports'))
  const put = (name, text) => {
    const file = path.join(dest,name)
    const temp = file+'.new-'+process.pid
    fs.writeFileSync(temp,text,{flag:'wx',mode:0o600})
    fs.renameSync(temp,file)
  }
  for(const name of fs.readdirSync(__dirname)) {
    if (/^(edge_\w+\.cjs|browser\.cjs|quiet\.cjs|signin\.cjs|collect\.py|client\.py|split_sheet\.py)$/.test(name))
      put(name, fs.readFileSync(path.join(__dirname,name)))
  }
  // Same read-only supplier module, with the standalone browser launcher stripped.
  const supply=fs.readFileSync(path.join(__dirname,'../../backend/app/modules/order/jst_supply_browser.cjs'),'utf8')
    .split('if (require.main === module)')[0]
  if (!supply.includes('module.exports = {readSupply}') || supply.includes('launchPersistentContext')) throw Error('供销查询程序有变化')
  put('jst_supply_browser.cjs',supply)
  // Only import pure parsers. No private browser profile, launch code or login material.
  for(const [name, end, fns] of [
    ['sales_report','async function main()', 'readReport'],
    ['supply_profit','// 每批使用新页面', 'readEvidence,validate,matched']]) {
    const src=fs.readFileSync(path.join(__dirname,'../jst_paid',name+'.cjs'),'utf8')
    if (!src.includes(end)) throw Error('报表校验字段有变化')
    put(name+'.cjs',src.split(end)[0]+'\nmodule.exports={'+fns+'}\n')
  }
  put('edge.json',JSON.stringify({instance,company}))
}
module.exports={install}
if (require.main===module) install(...process.argv.slice(2))
