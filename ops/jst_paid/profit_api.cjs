'use strict'
const {validate, matched, query, URL_LIST} = require('./supply_profit.cjs')

const columns = {
  oid:[903,'','内部单号'], ref:[902,'','线上单号'], type:[966,'','订单类型'],
  netSales:[99,'订单利润','销售金额(扣退)'], salesCost:[299,'订单利润','销售成本(扣退)'],
  gross:[301,'订单利润','毛利额'], adjustment:[19,'订单利润','其中:手动调整收入'],
  expenses:[499,'订单利润','订单费用'], operatingProfit:[501,'订单利润','经营利润'],
  freightIncome:[3,'订单数据','运费收入'], shippedCost:[950,'订单数据','实发成本'],
  shippedQty:[925,'订单数据','实发数量'], refund:[12,'退款合计','退款金额合计'],
  refundCost:[202,'退款合计','退款成本合计'], returnedQty:[927,'发货后退款','退回数量'],
  returnedCost:[932,'发货后退款','退回成本'], postRefund:[935,'发货后退款','退款金额'],
  preRefund:[930,'发货前退款','退款金额'], packaging:[409,'订单费用','包材费(自动匹配)'],
  estimatedFreight:[407,'订单费用','快递费(自动匹配)'], billExpense:[412,'订单费用','账单费用(自动匹配)'],
  manualCost:[210,'订单利润','其中:手动调整成本'],
  otherCost:[203,'订单利润','其中:其他调整成本'],
  goodsCost:[201,'订单数据','商品成本'],
  classifiedCost:[207,'订单销售数据(其中分类单)','分类单销售成本(扣退)'],
  manualExpense:[415,'订单费用','人工维护']
}

function reportRows(body, orders) {
  const {page, data} = body
  if (body.code !== 0 || page?.currentPage !== 1 || page.pages !== 1 ||
      !Array.isArray(data?.dataList) || page.count !== orders.length ||
      data.dataList.length !== page.count || !Array.isArray(data.fldHeads)) return null
  const rows = data.dataList.map(() => ({}))
  for (const [name,[id,group,title]] of Object.entries(columns)) {
    const fld = 'c_' + (900000 + id)
    const headers = data.fldHeads.filter(h => h.fld === fld)
    if (headers.length !== 1 || (headers[0].titleGroup ?? '') !== group || headers[0].title !== title)
      return null
    const identity = !group
    for (const [i,raw] of data.dataList.entries()) {
      const v = raw[fld]
      if (identity) {
        if (typeof v !== 'string' || !v.trim()) return null
        rows[i][name] = v.trim()
      } else {
        // 不自行舍入高精度源值。交给原网页核对展示口径。
        if (headers[0].pointLen !== 2 || !Number.isFinite(v) ||
            Math.abs(v) >= 1e13 || Number(v.toFixed(2)) !== v) return null
        rows[i][name] = v.toFixed(2)
      }
    }
  }
  // 同名字段按表头分组识别。缺少补贴证据时让网页复核。
  for (const [name, group, title] of [
    ['otherIncome','订单利润','其中:其他调整收入'],
    ['refundSubsidy','退款合计','其中:退平台补贴'],
    ['preRefundSubsidy','发货前退款','退平台补贴'],
    ['postRefundSubsidy','发货后退款','退平台补贴']
  ]) {
    const heads = data.fldHeads.filter(h => h.titleGroup === group &&
      String(h.title).replace(/\s/g,'').replace('：',':') === title)
    if (!heads.length) continue
    if (heads.length !== 1 || !/^c_\d+$/.test(heads[0].fld) ||
        data.fldHeads.filter(h=>h.fld===heads[0].fld).length !== 1) return null
    for (const [i,raw] of data.dataList.entries()) {
      const v = raw[heads[0].fld]
      if (!Number.isFinite(v) || (name !== 'otherIncome' && v < 0) || Math.abs(v) >= 1e13 || Number(v.toFixed(2)) !== v) return null
      rows[i][name] = v.toFixed(2)
    }
  }
  const cents = s => BigInt(s.replace('.', ''))
  if (rows.some(r => cents(r.refund) > cents(r.preRefund) + cents(r.postRefund) &&
      [r.refundSubsidy,r.preRefundSubsidy,r.postRefundSubsidy].some(v=>v == null))) return null
  return matched(orders, rows).length === orders.length ? rows : null
}

function filters({orders,start,end}) {
  return {beginDate:start, endDate:end, lIds:orders.map(o=>o.tracking).join(','),
    combineDate:[start,end].map(day=>new Date(day+'T00:00:00+08:00').toISOString())}
}

function matchesRequest(body, batch) {
  const c = body?.data?.condition
  if (body?.page?.currentPage !== 1 || body.page.pageSize !== 25 ||
      c?.type !== 'oid' || c.dateFld !== 'send_date' || c.isCrossBorder !== false ||
      !Object.entries(filters(batch)).every(([k,v])=>JSON.stringify(c[k]) === JSON.stringify(v))) return false
  return true
}

function calibrated(rows, webRows) {
  return rows.length === webRows.length && rows.every(row=>{
    const web = webRows.find(w=>w.oid===row.oid)
    return web && Object.keys(columns).every(k=>columns[k][1]
      ? typeof web[k] === 'string' && web[k].trim() !== '' && Number(web[k]) === Number(row[k])
      : web[k] === row[k])
  })
}

// 仅在同一个已登录浏览器会话内复用首批核实过的查询条件。禁止落盘或输出请求体。
function makeReader(web = query, log = () => {}) {
  let session
  return async (page,batch) => {
    validate(batch)
    const context = page.context()
    let splitSession
    if (session?.context === context) {
      const data = structuredClone(session.body)
      Object.assign(data.data.condition,filters(batch))
      let response
      try {
        response = await context.request.post(URL_LIST,{data,timeout:30000,maxRedirects:0})
        const status = response.status()
        if ([401,403,429].includes(status) || (status >= 300 && status < 400))
          throw Error('session paused')
        if (status === 200) {
          const body = await response.json()
          if (body?.code !== 0) throw Error('session paused')
          const rows = reportRows(body,batch.orders)
          if (!rows) {
            // 接口已明确返回目标的一部分，网页超时也应拆单重查，不能反复整批重试。
            const count = body.page?.count
            if (Number.isInteger(count) && count > 0 && count < batch.orders.length &&
                Array.isArray(body.data?.dataList) && body.data.dataList.length === count) {
              const ids = new Set(body.data.dataList.map(row => row.c_900903))
              const subset = batch.orders.filter(o => ids.has(o.oid))
              if (reportRows(body,subset)) splitSession = session
            }
            if (body.page?.pages > 1) log('聚胜算接口返回多页')
            else if (body.page?.count !== batch.orders.length) log('聚胜算接口单量与请求不符')
            else log('聚胜算接口列、精度或订单身份待核')
          }
          if (rows) {
            log('聚胜算订单利润接口命中')
            return rows
          }
        }
      } catch (error) {
        if (error.message === 'session paused') throw error
        if (error.name === 'TimeoutError' || /timeout/i.test(error.message)) log('聚胜算接口等待超时')
        else log('聚胜算接口传输或解析异常')
      } finally {
        await response?.dispose()
      }
      log('聚胜算接口未取得完整结果，转网页核实')
    }
    session = undefined
    const results = []
    const capture = r => {
      if (r.url() === URL_LIST && r.request().method() === 'POST') results.push(r)
    }
    page.on('response',capture)
    let webRows
    try {
      webRows = await web(page,batch)
    } catch (error) {
      if (results.some(r => [401,403,429].includes(r.status()))) throw Error('session paused')
      if (error.name === 'TimeoutError' && results.length === 1 && results[0].status() === 200 &&
          matchesRequest(results[0].request().postDataJSON(),batch)) {
        const body = await results[0].json()
        if (body?.code !== 0) throw Error('session paused')
        const list = body.data?.dataList
        if (Array.isArray(list) && list.length === body.page?.count && list.length < batch.orders.length &&
            batch.orders.length > 1) {
          log('聚胜算网页响应少单，整批拆查')
          return []
        }
      }
      if (splitSession && error.name === 'TimeoutError' && !results.length) {
        log('聚胜算已确认少单，网页超时，整批拆查')
        session = splitSession
        return []
      }
      throw error
    } finally {
      page.off('response',capture)
    }
    // 已识别的查询条件或金额有冲突时，不能仅禁止后续直查却仍归档本批网页。
    if (results.length > 1) {
      log('聚胜算查询响应不唯一，拆批核实')
      return []
    }
    if (results.length === 1) {
      const status = results[0].status()
      if ([401,403,429].includes(status) || (status >= 300 && status < 400))
        throw Error('session paused')
      if (status !== 200) throw Error('report unavailable')
      const body = results[0].request().postDataJSON()
      if (!matchesRequest(body,batch)) {
        log('聚胜算网页实际查询条件与目标不符')
        return []
      }
      const result = await results[0].json()
      if (result?.code !== 0) throw Error('session paused')
      if (!webRows.length) return []
      const list = result.data?.dataList
      if (result.page?.pages !== 1 || result.page.currentPage !== 1 ||
          result.page.count !== webRows.length || !Array.isArray(list) ||
          list.length !== webRows.length || webRows.some(w => list.filter(r=>r?.c_900903===w.oid).length !== 1)) {
        log('聚胜算接口与网页单号或分页不符，拆批核实')
        return []
      }

      try {
        // 单页少单也可核对查询模板。原批次仍原样交由 partition 整批拒收并拆查。
        const displayed = new Set(webRows.map(row => row.oid))
        const subset = batch.orders.filter(o => displayed.has(o.oid))
        const rows = reportRows(result,subset)
        if (rows && !calibrated(rows,webRows)) {
          log('聚胜算接口与网页内容冲突，拆批核实')
          return []
        }
        if (rows) {
          session = {context,body}
          log('聚胜算接口与网页核对一致')
        }
      } catch {
        // 网页已独立校验。结构异常时下批仍走网页。
      }
    }
    return webRows
  }
}

module.exports = {makeReader, columns, filters, reportRows, URL_LIST}
