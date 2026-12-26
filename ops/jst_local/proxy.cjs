'use strict'
// One service invocation, one local-only socket. The host never starts a browser.
const net = require('node:net')
const path = require('node:path')
const fs = require('node:fs')
const {randomBytes} = require('node:crypto')
const {TextDecoder} = require('node:util')
const SOCKET = '/run/crm-jst-local.sock'
const EXPORTS = '/var/lib/crm-jst-browser/exports'
const MIB = 1024 * 1024
const MAX_FILE = 12 * MIB
const SCRIPTS = new Set([
  'export.cjs','pending_scope.cjs','refund_scope.cjs','split_logs.cjs',
  'outbound_cost.cjs','sales_report.cjs','supply_prices.cjs','supply_profit.cjs',
  'profit_fetch.cjs','report.cjs','jst_order_web_browser.cjs','jst_supply_browser.cjs'
])
const STDIN = new Set(['supply_prices.cjs','supply_profit.cjs','jst_order_web_browser.cjs','jst_supply_browser.cjs'])
const SAFE = new Set([
  'CRM_PROFILE_BUSY','CRM_LOGIN_REQUIRED','CRM_COMPANY_MISMATCH','CRM_INVALID_REQUEST',
  'CRM_LOCAL_TIMEOUT','CRM_LOCAL_FAILED','CRM_LOCAL_OFFLINE','CRM_LOCAL_PAUSED',
  'CRM_INTERVENTION','CRM_DOCUMENT_CHANGED','CRM_OFF_HOURS','CRM_EDGE_OFFLINE',
  'CRM_EDGE_ACTION_FAILED','CRM_EDGE_PAGE_FAILED','CRM_TARGET_NOT_FOUND',
  'CRM_AMBIGUOUS_TARGET','CRM_EXPORT_FAILED','CRM_ORDER_DOM_FAILED','CRM_ORDER_EVIDENCE_INCOMPLETE',
  '登录已失效','聚水潭登录已失效，请人工登录','要求短信验证，暂停自动导出',
  '同条件导出冷却中','内部订单号筛选值不一致','未找到：指定订单的结果数',
  '未找到：对应的可见内部订单号','未找到：订单菜单','未找到：订单表',
  '未找到：导出已筛订单','未找到：导出确认说明','服务器未按时收到文件',
  '导出文件名异常','聚胜算接口拒绝查询或限流，暂停本批','聚胜算页面等待超时',
  '聚胜算筛选条件未通过核验','聚胜算报表结构未通过核验','聚胜算批次查询失败'
])
function check(ok) {
  if (!ok) throw Error('CRM_LOCAL_PROTOCOL')
}

function diagnostic(err, args) {
  if (err==='CRM_LOGIN_REQUIRED') return 'CRM_LOGIN_REQUIRED\n登录已失效'
  if (SAFE.has(err)) return err
  if (args[0]==='--pricing' && /^CRM_SCOPE_PARTIAL:[0-9]{1,16}(?:,[0-9]{1,16}){0,49}$/.test(err)) {
    const ids = err.split(':')[1].split(',')
    if (ids.length<args.length-1 && new Set(ids).size===ids.length && ids.every(id=>args.includes(id))) return err
  }
  return 'CRM_LOCAL_FAILED'
}

function saveWorkbook(dir, encoded) {
  check(typeof encoded==='string' && encoded.length<=4*MAX_FILE/3 && encoded.length%4===0)
  const data = Buffer.from(encoded,'base64')
  check(data.length<=MAX_FILE && data.readUInt32BE(0)===0x504b0304 && data.toString('base64')===encoded)
  const info = fs.lstatSync(dir)
  check(info.isDirectory() && info.uid===process.getuid() && !(info.mode & 0o022) && fs.realpathSync(dir)===dir)
  const name = '订单_'+BigInt('0x'+randomBytes(16).toString('hex'))+'.xlsx'
  const target = path.join(dir,name)
  const fd = fs.openSync(target, 'wx', 0o600)
  try {
    try { fs.writeFileSync(fd,data) } finally { fs.closeSync(fd) }
  } catch (err) {
    fs.unlinkSync(target)
    throw err
  }
  return target
}

// Never use a remote filename. Only these export modes can produce a path.
function exportResult({out,file},args,dir) {
  const flag = args[0]
  if (flag==='--split-parents' || flag==='--pricing') {
    const meta = JSON.parse(out)
    if (flag==='--split-parents') {
      const {ids} = meta
      check(Array.isArray(ids) && ids.length<args.length && new Set(ids).size===ids.length &&
        ids.every(id=>typeof id==='string' && /^[1-9]\d{0,15}$/.test(id)))
      if (!ids.length) {
        check(Object.keys(meta).length===1 && file===undefined)
        return '{"ids":[]}'
      }
    } else {
      check(meta.estimates && typeof meta.estimates==='object' && !Array.isArray(meta.estimates) &&
        Object.keys(meta.estimates).every(id=>args.slice(1).includes(id)))
    }
    check(meta.target==='@xlsx' && Object.keys(meta).length===2)
    meta.target = saveWorkbook(dir,file)
    return JSON.stringify(meta)
  }
  if (flag==='--check-only') {
    check(file===undefined && out.trim()==='EXACT_EXPORT_SCOPE_VERIFIED')
    return out.trim()
  }
  if (flag==='--special-labels' || flag==='--split-references') {
    const rows = JSON.parse(out)
    check(file===undefined && Array.isArray(rows) && rows.every(row=>args.slice(1).includes(row.oid)))
    return out
  }
  check((flag==='--cost' || /^[1-9]\d{0,15}$/.test(flag)) && out==='@xlsx')
  return saveWorkbook(dir,file)
}

function success(request, reply, dir) {
  const {op,script,args,input} = request
  const {out,file} = reply
  check(reply.err==='')
  if (script==='export.cjs') return exportResult(reply,args,dir)
  check(file===undefined)
  if (op==='close') {
    check(!out)
    return ''
  }
  if (script==='report.cjs') {
    // Freight is itself NDJSON. The importer checks the terminal total and each row.
    check(out.startsWith('{') && Buffer.byteLength(out)<=64*MIB)
    return out
  }
  const data = JSON.parse(out)
  if (script==='jst_order_web_browser.cjs' || script==='jst_supply_browser.cjs')
    check(data?.ok===true && Array.isArray(data.items))
  else check(Array.isArray(data))
  if (op==='feed' || script==='supply_profit.cjs') {
    const ids = new Set(JSON.parse(input).orders.map(o=>o.oid))
    check(data.every(row=>ids.delete(row.oid)))
    const text = JSON.stringify(data)
    check(Buffer.byteLength(text)<262144)
    return text
  }
  return out
}

const utf8 = new TextDecoder('utf-8',{fatal:true})

// One bounded answer per request. Reject extra lines instead of queuing a stale
// response for the next profit batch on the same connection.
async function answer(reader, socket) {
  const parts = []
  let length = 0
  for (;;) {
    const {done,value} = await reader.next()
    check(!done)
    length+=value.length
    check(length<=100*MIB)
    parts.push(value)
    const lf = value.indexOf(10)
    if (lf<0) continue
    check(lf===value.length-1 && !socket.readableLength)
    return JSON.parse(utf8.decode(Buffer.concat(parts,length)))
  }
}

async function* requests(script,args,stdin) {
  if (script==='profit_fetch.cjs') {
    check(!args.length)
    let pending = Buffer.alloc(0)
    for await (const chunk of stdin) {
      pending = Buffer.concat([pending,chunk])
      let split
      while ((split=pending.indexOf(10))>=0) {
        check(split>0 && split<=65536)
        yield {op:'feed',input:utf8.decode(pending.subarray(0,split))}
        pending=pending.subarray(split+1)
      }
      check(pending.length<=65536)
    }
    if (pending.length) yield {op:'feed',input:utf8.decode(pending)}
    yield {op:'close',input:''}
    return
  }
  let data = Buffer.alloc(0)
  if (STDIN.has(script) || (script==='report.cjs' && args[2]==='--estimates')) {
    for await (const chunk of stdin) {
      check(data.length+chunk.length<=65536)
      data = Buffer.concat([data,chunk])
    }
  }
  yield {op:'run',input:utf8.decode(data)}
}

async function serve(script,args,stdin,stdout,stderr,connect=()=>net.createConnection(SOCKET),dir=EXPORTS) {
  check(SCRIPTS.has(script) && args.length<=51 && args.every(a=>typeof a==='string' && a.length<=100))
  const id = randomBytes(16).toString('hex')
  let socket, reader
  try {
    for await (const part of requests(script,args,stdin)) {
      const request = {id,script,args,...part}
      if (!socket) {
        socket = connect()
        reader = socket[Symbol.asyncIterator]()
        socket.on('timeout',()=>socket.destroy())
      }
      check(!socket.destroyed && !socket.readableLength)
      socket.setTimeout((part.op==='close'?10:part.op==='feed'?123:script==='report.cjs'?2390:299)*1000)
      socket.write(JSON.stringify(request)+'\n')
      const reply = await answer(reader,socket)
      socket.setTimeout(0)
      check(reply?.id===id && Number.isInteger(reply.code) && reply.code>=0 && reply.code<=255 &&
        typeof reply.out==='string' && typeof reply.err==='string')
      if (reply.code) {
        stderr.write(diagnostic(reply.err,args)+'\n')
        return reply.code
      }
      const text = success(request,reply,dir)
      if (text) stdout.write(text.endsWith('\n') ? text : text+'\n')
    }
    return 0
  } finally {
    socket?.destroy()
  }
}

module.exports = {serve}
if (require.main===module) {
  process.umask(0o077)
  process.stdout.on('error',()=>process.exit(1))
  serve(path.basename(process.argv[1]),process.argv.slice(2),process.stdin,process.stdout,process.stderr)
    .then(code=>{process.exitCode=code})
    .catch(error=>{
      const offline = ['ECONNREFUSED','ENOENT','ECONNRESET','EPIPE'].includes(error.code)
      console.error(offline ? scriptIsFallback(process.argv[1]) ? 'CRM_PROFILE_BUSY' : 'CRM_LOCAL_OFFLINE' : 'CRM_LOCAL_FAILED')
      process.exitCode = 1
    })
}
function scriptIsFallback(filename) { return path.basename(filename).startsWith('jst_') }
