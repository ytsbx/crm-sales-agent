#!/bin/bash
# Run locally on a Mac during collection hours. No live account or network required.
set -eu
cd "$(dirname "$0")/../.."
umask 077
export NODE_PATH="$HOME/Library/Application Support/CRM-JST-Local/node_modules"
root=$(mktemp -d /private/tmp/crm-quiet-XXXXXXXX)
trap 'node -e "require(\"fs\").rmSync(process.argv[1],{recursive:true,force:true})" "$root"' EXIT
cp ops/jst_local/{browser,quiet,edge_order}.cjs "$root/"
cd "$root"
mkdir -m700 exports quiet-profile
node <<'JS'
const {Quiet,PROFILE,HOME}=require('./quiet.cjs')
const {visiblePartners}=require('./edge_order.cjs')
const assert=require('node:assert/strict')
const q=new Quiet({company:'示例公司'})
;(async()=>{
try{
 await q.start()
 const page=q.page
 await q.context.route('**/*',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'<body>示例公司 订单 数据 <a>订单</a><div class="title___mock">订单</div><div class="tab___mock">订单</div><input placeholder="订单号"><div class="_dialog_toolbar"><button class="tool_blue">确定</button></div><script>document.querySelector("button").onclick=()=>{const a=document.createElement("a");a.href="data:text/plain,OK";a.download="test.xlsx";a.click()}</script></body>'}))
 await q.goto(HOME)
 await page.evaluate(()=>{
   const group=document.createElement('div')
   group.className='group___mock'
   group.innerHTML='订单操作<div class="title___real">订单</div>订单设置'
   document.body.prepend(group)
 })
 await q.click(await q.ref(/link "订单"/))
 const order=await q.ref(/button "订单" \[ctx: 订单设置\]/,'last')
 assert.equal(await order.getAttribute('class'),'title___real')
 await q.fill(await q.ref(/textbox "订单号"/),'1230001')
 const target=await q.download(await q.ref(/button "确定"/))
 assert.equal(require('fs').readFileSync(target,'utf8'),'OK')
 await page.setContent('<input placeholder="订单号" value="1230001"><div class="ant-select"><input id="supplierManageQuery_channelCoIds"><div class="ant-select-selection-item">示例</div></div><li>共1条</li><table><tr><td>1230001 供销+</td><td>30.24 (含运费0.00) 查看资金记录</td><td>示例 业务员：甲</td><td>2055001</td></tr></table>')
 const args={partner:'123',name:'示例',ids:['1230001']}
 assert.deepEqual(await q.act(visiblePartners,args),[['1230001','123','示例','30.24',['2055001']]])
 await page.locator('td').first().evaluate(e=>e.textContent='1230001 合 供销+')
 assert.equal(await q.act(visiblePartners,args),null)
 await page.route('**/*',r=>r.fulfill({contentType:'text/html; charset=utf-8',body:'<body>账号密码登录</body>'}))
 await assert.rejects(q.goto(HOME),/CRM_LOGIN_REQUIRED/)
 console.log('HEADLESS_OK: scope, download, merge exclusion, login expired')
}finally{await q.stop()}
})().catch(e=>{console.error(e.stack.slice(0,450));process.exitCode=1})
JS
