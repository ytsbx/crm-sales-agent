import { ProductChoice } from '../../shared/components/ProductChoice'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Modal, Radio, RadioGroup, Select, Table } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatMoney, formatUnitPrice } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import './customer-orders.css'

type Amount = string | null
type Figures = { product_gross: Amount; net_sales: Amount; gross: Amount }
type Product = { code: string; name: string; qty: Amount; price: Amount; quote: Amount; difference: Amount }
type PricePair = { extra?: Amount; order: string; number: string; actual: string; expected: string; delta: string }
type PriceCheck = {
  checked: number; mismatches: number; unavailable: number
  example: PricePair | null
  differences: PricePair[]
}
type Summary = Product & Figures & { price_check?: PriceCheck | null; source_image_url?: string | null; date: string; count: number }
type Channel = 'ordinary' | 'distribution'
type SaleItem = { code: string; name: string; qty: Amount; price: Amount; combo?: boolean }
type Order = Figures & { id: string; channel?: Channel; date: string; products: Product[]; sale_items?: SaleItem[]; freight: Amount; estimated?: Amount; estimated_gross?: Amount; batches: number }
type Report = Figures & { no_logistics_pending?: number; provisional_freight_count?: number; kit_checks?: Pick<Summary, "name" | "code" | "price_check">[]; distribution_fees?: Record<string, {amount:Amount;count:number;missing:number}>; latest: string; order_count: number; has_sales: boolean; has_distribution: boolean; orders: Order[]; products: Summary[]; months: { month: string; value: Amount }[] }
const money = (n: Amount) => n == null ? '—' : formatMoney(n, 'CNY')
const freightMoney = (n?: Amount) => n == null ? '—' : '¥' + n
const qty = (n: Amount) => n == null ? '—' : Number(n).toLocaleString('zh-CN', { maximumFractionDigits: 4 })
const price = (n: Amount) => n == null ? '—' : formatUnitPrice(n, 'CNY')
const unit = (p: Product) => <span className={p.price != null && p.quote != null && Number(p.price) < Number(p.quote) ? 'co-lower' : ''}>{price(p.price)}</span>
const difference = (p: Product) => p.difference == null ? null :
  <small className={Number(p.difference) < 0 ? 'co-lower' : ''}>
    {Number(p.difference) === 0 ? '同价' : (Number(p.difference) > 0 ? '高 ' : '低 ') + price(p.difference.replace(/^-/, ''))}
  </small>
function unitGap(row: PricePair) {
  const delta = Number(row.delta)
  return delta === 0 ? '同价' : <strong className="co-lower">
    {delta < 0 ? '低' : '高'} {price(row.delta.replace(/^-/, ''))}
  </strong>
}

function PriceComparison({ item }: { item: Pick<Summary, "name" | "price_check"> }) {
  const [open, setOpen] = useState(false)
  const check = item.price_check
  if (!check || !(check.checked || check.unavailable)) return '—'
  const row = check.example
  return <div className="co-comparison">
    {row && <>
      <div className="co-prices">
        <span><small>聚水潭单价</small><b>{price(row.actual)}</b></span>
        <span><small>CRM 含运报价</small><b>{price(row.expected)}</b></span>
        <span><small>每件价差</small>{unitGap(row)}</span>
      </div>
      {row.extra != null && Number(row.extra) > 0 && <small>本单另收运费 {money(row.extra)}，不参与比价</small>}
      {check.mismatches > 0 && <small>订单 {row.order} · 报价 {row.number}</small>}
      {check.mismatches > 1 && <>
        <button type="button" className="co-link" onClick={() => setOpen(true)}>查看全部 {check.mismatches} 处价差</button>
        {open && <Modal visible width={780} title={item.name + ' · 分销价差'} footer={null} onCancel={() => setOpen(false)}>
          <Table<PricePair> size="small" rowKey={pair => pair?.order + "/" + pair?.actual} dataSource={check.differences}
            pagination={{pageSize: 8}} columns={[
              {title:'聚水潭订单号', dataIndex:'order'},
              {title:'报价单号', dataIndex:'number'},
              {title:'聚水潭单价', dataIndex:'actual', render:price},
              {title:'CRM 含运报价', dataIndex:'expected', render:price},
              {title:'整单另收运费',dataIndex:'extra',render:money},
              {title:'每件价差', render:(_, pair) => unitGap(pair)},
            ]} />
        </Modal>}
      </>}
    </>}
    {check.unavailable > 0 && <small>{check.unavailable} 单待确认单价</small>}
  </div>
}
const figures = [
  { title: '销售净额', dataIndex: 'net_sales', render: money, align: 'right' as const },
  { title: '毛利', dataIndex: 'gross', render: money, align: 'right' as const },
]
function startDate(today: string, months: number) {
  if (!months) return '1970-01-01'
  const date = new Date(today)
  date.setUTCDate(1)
  date.setUTCMonth(date.getUTCMonth() - months + 1)
  return date.toISOString().slice(0, 10)
}

export default function CustomerOrders({ customerId, batches, channels }: {
  customerId: number
  batches: () => void
  channels?: { ordinary: boolean; distribution: boolean }
}) {
  const [period, setPeriod] = useState(0)
  const [selected, select] = useState<Summary | null>(null)
  const [search, setSearch] = useState('')
  const [channel, setChannel] = useState<Channel | null>(null)
  const { can } = usePermissions()
  const quotes = can('quote:view')
  const today = new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 10)
  const query = useQuery({
    queryKey: ['customer-orders', customerId, period, today, quotes],
    queryFn: () => api.get<Report>('/customer-orders', {
      customer_id: customerId, date_from: startDate(today, period), date_to: today,
    }),
    staleTime: 60000, retry: false,
  })
  const d = query.data
  const peak = Math.max(1, ...(d?.months ?? []).map(m => Math.abs(Number(m.value))))
  const products = d?.products.filter(p => [p.code,p.name].some(v => v.toLowerCase().includes(search.trim().toLowerCase()))) ?? []
  const recordChannels: Channel[] = []
  const hasChannel = (name: Channel) => channels ? Boolean(channels[name]) : (
    d?.orders.some(o => (o.channel === 'distribution' ? 'distribution' : 'ordinary') === name)
    || (name === 'distribution' ? Boolean(d?.has_distribution) : !d?.has_distribution)
  )
  if (hasChannel('ordinary')) recordChannels.push('ordinary')
  if (hasChannel('distribution')) recordChannels.push('distribution')
  const offlineOrders = d?.orders.filter(o => o.channel !== 'distribution') ?? []
  const activeChannel: Channel = channel && recordChannels.includes(channel) ? channel
    : recordChannels.includes('ordinary') && (offlineOrders.length > 0 || !recordChannels.includes('distribution'))
      ? 'ordinary' : (recordChannels[0] ?? 'ordinary')
  const channelOrders = (d?.orders ?? []).filter(o =>
    (o.channel === 'distribution' ? 'distribution' : 'ordinary') === activeChannel)
  const detailCodes = new Set(channelOrders.flatMap(o => o.products.map(p => p.code)))
  const active = selected && detailCodes.has(selected.code) ? selected : null
  const orders = active ? channelOrders.filter(o => o.products.some(p => p.code === active.code)) : channelOrders
  const channelLabel = activeChannel === 'distribution' ? '分销' : '线下'
  return <div className="co-view">
    <div className="co-row">
      <strong>客户采购概览</strong>
      <Select aria-label="建单期间" value={period} onChange={v => { setPeriod(Number(v)); select(null) }}
        optionList={[{value:0,label:'全部期间'},{value:1,label:'本月'},{value:3,label:'近 3 个月'},{value:6,label:'近 6 个月'},{value:12,label:'近 12 个月'}]} />
      {!!d?.orders.length && <Button theme="borderless" onClick={batches}>查看出库记录 →</Button>}
    </div>
    {query.isError ? <Button onClick={() => void query.refetch()}>读取失败，重新加载</Button> :
      !d ? <p role="status">正在汇总订单</p> : !d.has_sales ? <p>所选期间暂无销售记录</p> : <>
      <div className="co-metrics">
        <div>销售净额<b>{money(d.net_sales)}</b></div>
        <div>{d.has_distribution ? '商品毛利' : '毛利'}<b>{money(d.has_distribution ? d.product_gross : d.gross)}</b></div>
        <div>订单数<b>{d.order_count}</b></div>
        <div>最近建单<b>{d.latest}</b></div>
      </div>
      {d.has_distribution && d.distribution_fees && <section className="co-freight">
        <strong>分销运费与毛利</strong>
        <div className="co-metrics">{[['extra','向客户另收运费'],['estimated','公司预估运费'],['estimated_gross','预估毛利'],['freight','账单实际运费'],['gross','实际毛利']].map(([key,label]) => {
          const stat = d.distribution_fees![key]
          return <div key={key}>{label}<b>{key === 'extra' ? money(stat.amount) : freightMoney(stat.amount)}</b>
            <small>{stat.count > 0 ? '已计 ' + stat.count + ' 单' : '暂无数据'}{stat.missing > 0 && ' · ' + stat.missing + (key === 'freight' ? ' 单待对账' : ' 单待补')}</small>
          </div>
        })}</div>
        <small>向客户另收的运费已含在订单应付中。预估毛利扣预估运费，实际毛利按物流账单扣费。</small>
        {!!d.no_logistics_pending && <small>有 {d.no_logistics_pending} 单标记为「无需物流」，运费和实际毛利待账单匹配，商品毛利照常核算。</small>}
        {!!d.provisional_freight_count && <small>其中 {d.provisional_freight_count} 单中通天猫隐私面单运费暂按 0 元预估，未计入实际毛利。</small>}
      </section>}
      {quotes && d.kit_checks?.map(kit => <div key={kit.code} className="co-row">
        <strong>套装核价 · {kit.code}</strong><PriceComparison item={kit} />
      </div>)}
      <div className="co-row"><strong>月度销售净额</strong><small>按出库单建单日统计 · 含待出库</small></div>
      <div className="co-trend">{d.months.map(m => <div key={m.month}>
        <div><i style={{height:m.value == null ? 0 : Math.abs(Number(m.value)) / peak * 74, background:Number(m.value) < 0 ? 'var(--semi-color-danger)' : undefined}} /></div>
        <small>{m.month}</small>
        <span className="co-trend-value">{money(m.value)}</span>
      </div>)}</div>
      <div className="co-row"><strong>采购产品 · {d.products.length} 款</strong>
        <Input showClear style={{width:220}} placeholder="搜索产品名称或编码" value={search} onChange={setSearch} /></div>
      <Table<Summary> key={period+'-'+search} size="small" rowKey="code" dataSource={products} pagination={products.length > 8 ? {pageSize:8} : false}
        columns={[
          {title:'产品', render: (_, p) => {
            const product = <ProductChoice src={p.source_image_url}>{p.name}<small>{p.code}</small></ProductChoice>
            return detailCodes.has(p.code) ? <button className="co-link" onClick={() => {
              select(p)
              document.getElementById('co-records')?.scrollIntoView({block:'center'})
            }}>{product}</button> : product
          }},
          ...(d.has_distribution ? [
            {title:'累计销量',dataIndex:'qty',render:qty},
            {title:'订单数',dataIndex:'count'},
            ...(quotes && d.products.some(p => p.price_check?.checked || p.price_check?.unavailable)
              ? [{title:'分销核价',render:(_: unknown, item: Summary) => <PriceComparison item={item} />}] : []),
            figures[0],
            {title:'商品毛利',dataIndex:'product_gross',render:money,align:'right' as const},
            {title:'最近建单',dataIndex:'date'},
          ] : [
            {title:'累计数量',dataIndex:'qty',render:qty},
            {title:'最近建单',dataIndex:'date'},
            {title:'最近下单单价',render:(_: unknown,p: Product) => unit(p)},
            ...(quotes ? [{title:'对应报价单价',render:(_: unknown,p: Product) => <>{price(p.quote)} {difference(p)}</>}] : []),
            ...figures,
          ]),
        ]} />
      <small>{d.has_distribution
        ? <>商品毛利为销售净额减去商品成本，未扣实际运费。多款商品同单时，无法分摊的金额只计入总览。
          {quotes && ' 分销只核对含基础运费的单价，另收运费不计。优先展示最近低于报价的一单，同价时展示最近核对的一单。'}</>
        : <>多款商品同单时，销售净额和毛利计入总览{quotes && ' · 价差按下单单价减报价单价计算，运费单列'}</>}</small>
      {!!recordChannels.length && <>
      <div className="co-row" id="co-records">
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <strong>{channelLabel}订单记录{active && ' · '+active.name}</strong>
          {recordChannels.length > 1 && <RadioGroup type="button" buttonSize="small" value={activeChannel}
            onChange={e => { setChannel(e.target.value as Channel); select(null) }}>
            <Radio value="ordinary">线下订单{offlineOrders.length ? ` ${offlineOrders.length}` : ''}</Radio>
            <Radio value="distribution">分销订单{d.orders.filter(o => o.channel === 'distribution').length ? ` ${d.orders.filter(o => o.channel === 'distribution').length}` : ''}</Radio>
          </RadioGroup>}
        </div>
        {active && <Button size="small" onClick={() => select(null)}>查看全部订单</Button>}
      </div>
      {orders.length ? <Table<Order> scroll={{ x: 1080 }} key={period+'-'+activeChannel+'-'+active?.code} size="small" rowKey="id" dataSource={orders} pagination={orders.length > 10 ? {pageSize:10}:false}
        columns={[
          {title:'首批建单日',dataIndex:'date'},
          {title:'原订单号',render:(_,o) => o.id.startsWith('io-') ? '出库单 '+o.id.slice(3) : <Link to={'/orders/jst/'+o.id}>{o.id}</Link>},
          {title:'产品 × 数量',render:(_,o) => {
            const lines = o.products.filter(p=>!active || p.code===active.code)
            const showPrices = active || d.has_distribution
            const saleItems = showPrices ? (o.sale_items ?? []) : []
            if (saleItems.some(item => item.combo)) return <>
              {saleItems.map((item, index) => <div key={item.code + '-' + item.price + '-' + index} className={item.combo ? 'co-combo-line' : undefined}>
                {item.name} × {qty(item.qty)}　下单 <b>{price(item.price)}</b>
              </div>)}
            </>
            const pricedCodes = new Set(lines.filter(p => p.price != null).map(p => p.code))
            const saleLines = saleItems.filter(s => !pricedCodes.has(s.code))
            return <>
              {lines.map(p => <div key={p.code}>
                {p.name} × {qty(p.qty)}
                {showPrices && p.price != null && <>　下单 {unit(p)}
                  {quotes && p.quote != null && <>　报价 {price(p.quote)} {difference(p)}</>}</>}
                {showPrices && p.price == null && saleLines.length === 0 && <>　单价待核实</>}
              </div>)}
              {saleLines.length > 0 && <div className="co-sale-line">
                原单商品：{saleLines.map((item, index) => <span key={item.code + '-' + item.price + '-' + index}>
                  {item.name} × {qty(item.qty)} <b>{price(item.price)}</b>
                </span>)}
              </div>}
            </>
          }},
          {title:'批次',dataIndex:'batches'},
          {title:(period ? '期间' : '订单')+'销售净额',dataIndex:'net_sales',render:money,align:'right'},
          {title:'预估运费',dataIndex:'estimated',render:freightMoney,align:'right'},
          {title:'预估毛利',dataIndex:'estimated_gross',render:freightMoney,align:'right'},
          {title:'实际运费',dataIndex:'freight',render:v => v == null ? '待对账' : freightMoney(v),align:'right'},
          {title:(period ? '期间' : '订单')+'实际毛利',render:(_,o) => o.freight == null && o.product_gross != null ? '待对账' : freightMoney(o.gross),align:'right'},
        ]} /> : <p className="co-channel-empty">所选期间暂无{channelLabel}订单记录</p>}
      </>}
    </>}
  </div>
}
