'use strict'
// The scheduled entry point only runs the dedicated headless reader.
const fs = require('node:fs')
const path = require('node:path')
const HOME = 'https://www.erp321.com/epaas'
const REPORT = 'https://ss.erp321.com/profit-report/order-profit'
const SETTINGS = path.join(__dirname,'edge.json')

function inWindow(now = new Date()) {
  const d = new Date(+now + 8*3600000)
  const minutes = d.getUTCHours()*60 + d.getUTCMinutes()
  return d.getUTCDay() !== 0 && minutes >= 540 && minutes < 1110
}
function privateDir(dir) {
  const stat = fs.lstatSync(dir)
  if (!stat.isDirectory() || stat.uid !== process.getuid() || (stat.mode & 0o077))
    throw Error('CRM_PRIVATE_DIRECTORY_REQUIRED')
}
function clean(s) { return s.normalize('NFKC').replace(/\s/g,'') }
function note(...parts) {
  if (!fs.existsSync(SETTINGS)) return
  const labels=parts.map(x=>String(x)).filter(x=>/^[a-zA-Z_.-]{1,48}$/.test(x))
  fs.appendFileSync(path.join(__dirname,'reader.log'),new Date().toISOString()+' '+labels.join(' ')+'\n',{mode:0o600})
}
function tenant(text,company) {
  if (/账号密码登录|扫码登录|短信登录/.test(text)) throw Error('CRM_LOGIN_REQUIRED')
  if (!text.includes('订单') || !text.includes('数据')) return false
  if (!clean(text).includes(clean(company))) throw Error('CRM_COMPANY_MISMATCH')
  return true
}
const PROFIT = ['supply_profit.cjs','sales_report.cjs','profit_fetch.cjs']
const REPORTS = ['report.cjs','supply_prices.cjs','split_logs.cjs']
async function main(script, args) {
  process.umask(0o077)
  privateDir(__dirname)
  const {Quiet}=require('./quiet.cjs')
  const edge=new Quiet(JSON.parse(fs.readFileSync(SETTINGS,'utf8')))
  let step='connect'
  try {
    await edge.start()
    step='company'
    await edge.goto(HOME)
    if (script === 'probe') return console.log('EDGE_COMPANY_READY')
    step='report'
    if (script === 'probe-profit') {
      await edge.goto(REPORT)
      const fields=await edge.act(()=>['#idType','#dateFld','input[placeholder="开始日期"]'].map(k=>document.querySelectorAll(k).length))
      if (!fields.every(n=>n===1)) throw Error('CRM_PROFIT_FIELDS')
      return console.log('EDGE_REPORT_READY')
    }
    const reader = require(PROFIT.includes(script)?'./edge_profit.cjs':
      REPORTS.includes(script)?'./edge_reports.cjs':
      script.startsWith('jst_')?'./edge_fallback.cjs':'./edge_order.cjs')
    step='query'
    const execute = async input => {
      const value = await reader.collect(edge, script, args, input)
      const data = typeof value==='string'?value:JSON.stringify(value)
      if (typeof data!=='string') throw Error('CRM_LOCAL_FAILED')
      process.stdout.write(data.endsWith('\n')?data:data+'\n')
    }
    if (script==='profit_fetch.cjs') {
      const lines = require('node:readline').createInterface({input:process.stdin,terminal:false})
      try { for await (const line of lines) await execute(line) }
      finally { lines.close() }
    } else {
      const stdin = script.startsWith('jst_') || ['supply_profit.cjs','supply_prices.cjs'].includes(script)
        || args.includes('--estimates')
      await execute(stdin?fs.readFileSync(0,'utf8'):'')
    }
  } catch(error) {
    const m = error.message
    const category={'订单范围未核实':'scope','内部订单号筛选值不一致':'input','未找到：指定订单的结果数':'missing',
      '筛选条件无效':'filter','导出模板或确认按钮不唯一':'template'}
    note(script,args[0]?.startsWith('--')?args[0]:'default',edge.step||step,
        category[m] || (/^[A-Z_]+$/.test(m)?m:'error'))
    const msg = /^[A-Z_]+$|^CRM_SCOPE_PARTIAL:[0-9,]+$|^[\u4e00-\u9fff：，]{2,35}$/.test(m) ? m : 'CRM_LOCAL_FAILED'
    console.error(msg)
    process.exitCode = error.code===42 ? 42 : msg==='CRM_LOGIN_REQUIRED'?21:1
    if (process.env.CRM_TRACE==='1') console.error('stage',step)
  } finally {
    await edge.stop()

  }
}
module.exports={main,privateDir,tenant,inWindow}
if(require.main===module) main(...[process.argv[2],process.argv.slice(3)]).catch(()=>{
  console.error('CRM_LOCAL_FAILED');process.exitCode=1
})
