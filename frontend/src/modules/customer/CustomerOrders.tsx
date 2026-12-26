import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { IconChevronDown, IconSearch } from '@douyinfe/semi-icons'
import { Button, Input, Radio, RadioGroup, Select } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatBeijingDate } from '../../shared/beijing-time'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'
import { formatQuantityText } from '../../shared/number-input'
import { useAuthStore } from '../../shared/store/auth'
import './customer-orders.css'

type Price = { price: string; qty: string; amount: string }
type Product = {
  code: string; name: string; image: string | null
  qty: string; amount: string | null; pending_qty: string | null; prices: Price[]
}
type Channel = 'ordinary' | 'distribution'
type Summary = { products: Product[]; amount: string | null; incomplete: boolean }
type Report = Record<Channel, Summary>

const money = (value: string | null) => value == null ? '待核实' : formatMoney(toTwoDecimals(value), 'CNY')
const unit = (value: string) => formatUnitPrice(value, 'CNY')
const periods = [
  { value: 0, label: '全部时间' }, { value: 1, label: '本月' }, { value: 3, label: '近 3 个月' },
  { value: 6, label: '近 6 个月' }, { value: 12, label: '近 12 个月' },
]

function startDate(today: string, months: number) {
  if (!months) return '1970-01-01'
  const date = new Date(today)
  date.setUTCDate(1)
  date.setUTCMonth(date.getUTCMonth() - months + 1)
  return date.toISOString().slice(0, 10)
}

function SalesRow({ product }: { product: Product }) {
  const [open, setOpen] = useState(false)
  const { prices, pending_qty: pending } = product
  const multiple = prices.length > 1
  const expandable = multiple || (prices.length > 0 && !!pending)
  const displayPrice = !prices.length ? '待核实' : multiple
    ? unit(prices[prices.length - 1].price) + ' – ' + unit(prices[0].price)
    : unit(prices[0].price)
  return (
    <tbody>
      <tr>
        <th scope="row">
          <ProductChoice src={product.image}>
            {product.name}
            {product.code !== product.name && <small>{product.code}</small>}
          </ProductChoice>
        </th>
        <td>
          {displayPrice}
          {expandable && <button type="button" className="cs-toggle" aria-expanded={open}
            aria-label={product.name + (open ? '收起价格明细' : '展开价格明细')}
            onClick={() => setOpen(!open)}>
            {open ? '收起明细' : multiple ? prices.length + ' 个成交价' : '查看明细'}
            <IconChevronDown size="small" />
          </button>}
        </td>
        <td>{formatQuantityText(product.qty)}</td>
        <td>
          <strong>{money(product.amount)}</strong>
          {pending && product.amount != null && <small>部分待核实</small>}
        </td>
      </tr>
      {expandable && open && <>
        {prices.map((level, index) => (
          <tr className="cs-level" key={level.price}>
            <th scope="row">{index === 0 ? '价格明细' : ''}</th>
            <td>{unit(level.price)}</td>
            <td>{formatQuantityText(level.qty)}</td>
            <td>{money(level.amount)}</td>
          </tr>
        ))}
        {pending && <tr className="cs-level">
          <th scope="row">未计入金额</th>
          <td>待核实</td><td>{formatQuantityText(pending)}</td><td>—</td>
        </tr>}
      </>}
    </tbody>
  )
}

function SalesTable({ data }: { data: Summary }) {
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const [size, setSize] = useRememberedPageSize()
  const term = search.trim().toLowerCase()
  const products = data.products.filter(p => [p.code, p.name].some(s => s.toLowerCase().includes(term)))
  const current = Math.max(1, Math.min(page, Math.ceil(products.length / size)))
  return <>
    <div className="cs-summary">
      <div className="cs-amount">
        <span>{term && '全部产品'}{data.incomplete ? '已核实销售额' : '累计销售额'}</span>
        <b>{money(data.amount)}</b>
        <span>共 {data.products.length} 款产品{term && ' · 匹配 ' + products.length + ' 款'}</span>
      </div>
      <Input showClear prefix={<IconSearch />} aria-label="搜索产品名称或编码" placeholder="搜索产品名称或编码"
        value={search} onChange={value => { setSearch(value); setPage(1) }} style={{ width: 260, maxWidth: '100%' }} />
    </div>
    {data.incomplete && <div className="cs-notice" role="status">部分商品或价格待核实，销售额仅含已核实的部分</div>}
    {products.length ? <div className="cs-scroll">
      <table className="cs-table" aria-label="产品销售汇总">
        <thead><tr>
          <th scope="col">产品名称 / 编码</th><th scope="col">成交单价</th>
          <th scope="col">累计销量</th><th scope="col">累计销售额</th>
        </tr></thead>
        {products.slice((current - 1) * size, current * size).map(p => <SalesRow key={p.code} product={p} />)}
      </table>
    </div> : <p role="status">{term ? '没有匹配的产品' : '商品资料待核实'}</p>}
    {products.length > 0 && <div className="cs-foot">
      <small>按聚水潭出库单建单日期统计，含待出库。商品金额不含另收运费，未扣整单优惠及退款</small>
      {(products.length > 10 || current > 1) && <AppPagination page={current} total={products.length}
        pageSize={size} onPageChange={setPage} onPageSizeChange={setSize} />}
    </div>}
  </>
}

export default function CustomerOrders({ customerId }: { customerId: number }) {
  const [period, setPeriod] = useState(0)
  const [channel, setChannel] = useState<Channel | null>(null)
  const userId = useAuthStore(s => s.user?.id)
  const today = formatBeijingDate(new Date())
  const query = useQuery({
    queryKey: ['customer-product-sales', customerId, userId, period, today],
    queryFn: () => api.get<Report>('/customer-product-sales', {
      customer_id: customerId, date_from: startDate(today, period), date_to: today,
    }),
    staleTime: 60000, retry: false,
  })
  const d = query.data
  const hasOrdinary = d && (d.ordinary.products.length > 0 || d.ordinary.incomplete)
  const hasDistribution = d && (d.distribution.products.length > 0 || d.distribution.incomplete)
  // 已选渠道在筛选期间无销售时保留空态，避免切换日期后看到另一渠道的金额。
  const active = channel ?? (hasOrdinary || !hasDistribution ? 'ordinary' : 'distribution')
  const showChannels = !!channel || (hasOrdinary && hasDistribution)
  return <section className="customer-sales">
    <div className="cs-head">
      {showChannels
        ? <RadioGroup type="button" value={active} onChange={e => setChannel(e.target.value as Channel)}>
          <Radio value="ordinary">线下</Radio>
          <Radio value="distribution">分销</Radio>
        </RadioGroup>
        : <strong>{hasDistribution ? '分销产品' : hasOrdinary ? '线下产品' : '销售汇总'}</strong>}
      <Select aria-label="销售期间" value={period} onChange={v => {
        if (showChannels) setChannel(active)
        setPeriod(Number(v))
      }}
        optionList={periods} style={{ width: 130 }} />
    </div>
    {query.isError ? <div role="alert">
      {query.error.message || '销售汇总加载失败'} <Button onClick={() => void query.refetch()}>重试</Button>
    </div> : !d ? <p role="status">正在汇总产品销售数据</p>
      : d[active].products.length > 0 || d[active].incomplete ? <SalesTable key={active + period} data={d[active]} />
        : <p role="status">所选期间暂无产品销售记录</p>}
  </section>
}
