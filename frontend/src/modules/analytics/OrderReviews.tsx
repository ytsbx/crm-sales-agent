import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Table } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'

type Row = { oid: string; orders?: string[]; missing?: string[]; day: string; staff?: string; amount?: string | null; reason: string; category?: string }
type Report = { start: string; end: string; rows: Row[]; total?: string; missing?: number }
export function OrderReviews({ kind, userId }: { kind: 'fees' | 'exceptions'; userId: number }) {
  const [search, setSearch] = useState('')
  const [group, setGroup] = useState('')
  const fees = kind === 'fees'
  const query = useQuery({ queryKey: ['order-reviews', userId, kind],
    queryFn: () => api.get<Report>('/order-reviews', { kind }), staleTime: 60000 })
  const data = query.data
  const rows = data?.rows ?? []
  const groups = Array.from(new Set(rows.map(r => r.category).filter(Boolean))) as string[]
  const visible = rows.filter(r => (!group || group === r.category) &&
    [r.oid, ...(r.orders ?? []), r.staff, r.reason].some(v => v?.includes(search.trim())))
  return <section>
    <h3>{fees ? '日发快递费' : '订单核查'}</h3>
    <p>{fees ? '仅列整单都是日发快递费的订单。金额取订单应付，未扣退款，与快递公司结算账单分开统计。'
      : '列出缺少完整利润报表凭证的订单。寄样付款和退款可单独核实，成本仍需出库凭证。特殊单另列。'}</p>
    {query.isError && <p role="alert">读取失败，请刷新重试</p>}
    {data && <p>发货日期 {data.start} 至 {data.end}　{fees
      ? <>共 {rows.length} 单　整段应付合计 <strong>¥{data.total}</strong>　未计入 {data.missing} 单</>
      : <>共 {rows.length} 组，缺完整凭证 {new Set(rows.flatMap(r => r.missing ?? [])).size} 单</>}</p>}
    {!fees && <div className="margin-views">{['', ...groups].map(g =>
      <button key={g} aria-pressed={g === group} onClick={() => setGroup(g)}>{g || '全部'} {rows.filter(r => !g || r.category === g).length}</button>)}</div>}
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, margin: '14px 0' }}>
      <Input showClear style={{ width: 300 }} placeholder="订单号、业务员或原因" value={search} onChange={setSearch} />
      <Button onClick={() => query.refetch()} loading={query.isFetching}>刷新</Button>
      {data && <span>当前显示 {visible.length} {fees ? '单' : '组'}</span>}
    </div>
    <Table<Row> rowKey={r => [r?.oid, r?.category].join('-')} size="small" loading={query.isFetching}
      dataSource={visible} pagination={{ pageSize: 20 }} empty={query.isError ? '读取失败' : '暂无符合条件的订单'}
      columns={[
        { title: '发货日期', dataIndex: 'day', width: 120 },
        { title: '订单号', width: 145, render: (_, r) => (r.orders ?? [r.oid]).map(id => <div key={id}>{id}{r.missing && !r.missing.includes(id) && '（关联）'}</div>) },
        { title: '业务员', width: 145, render: (_, r) => r.staff || '未归属' },
        { title: fees ? '订单应付' : '核查事项', width: 155, render: (_, r) => fees ? (r.amount == null ? '待核实' : '¥' + r.amount) : r.category },
        { title: fees ? '金额来源' : '核查结果', dataIndex: 'reason' },
      ]} />
  </section>
}
