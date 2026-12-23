import HelpTip from '../../shared/components/HelpTip'
import { weeklyReviewRefresh, reviewRefreshTip } from './weeklyReviewRefresh'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Table } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatBeijingDate, formatBeijingDateTime } from '../../shared/beijing-time'

type Row = {
  oid: string; staff: string | null; products: string[]; status: string; version: number
  pending: boolean; independent: boolean; tagged: boolean; classified: boolean
  reason: string; operator?: string; action: string; checked?: string
  amount: string | null; cost: string | null; report: Record<string, string | null>
}
const money = (value?: string | null) => value == null ? '待核实' : '¥' + value
export function useSpecialOrders(id?: number) {
  return useQuery({ queryKey: ['special-orders', id], enabled: id != null,
    queryFn: () => api.get<Row[]>('/special-orders'), ...weeklyReviewRefresh })
}

export function SpecialOrders({ query }: { query: ReturnType<typeof useSpecialOrders> }) {
  const [all, setAll] = useState(false)
  const rows = query.data ?? []
  return <section className="analytics-view">
    <h3>特殊单核实</h3>
    <p>仅列供销、线下和定制订单。聚胜算可能只扣费用。请核实订单用途。如有误标，请在聚水潭处理。这里仅供查看。</p>
    <div className="margin-views">
      <button aria-pressed={!all} onClick={() => setAll(false)}>待核实 {rows.filter(r => r.pending).length}</button>
      <button aria-pressed={all} onClick={() => setAll(true)}>全部记录 {rows.length}</button>
      <Button size="small" loading={query.isFetching} onClick={() => query.refetch()}>刷新</Button>
      <HelpTip forLabel="刷新时间" text={reviewRefreshTip} />
      {query.dataUpdatedAt > 0 && <small>上次刷新 {formatBeijingDateTime(query.dataUpdatedAt, true)}（北京时间）</small>}
    </div>
    {query.isError ? <p role="alert">核实记录读取失败，请刷新重试</p> :
    <Table<Row> rowKey="oid" size="small" loading={query.isLoading} scroll={{ x: 1140 }}
      dataSource={all ? rows : rows.filter(r => r.pending)} empty="暂无相关订单"
      columns={[
        { title: '订单号 / 业务员', render: (_, r) => <>{r.oid}<br/>{r.staff || '未归属'}</> },
        { title: '商品', width: 175, render: (_, r) => r.products.join('、') || '待核实' },
        { title: '标记', render: (_, r) => <>{r.tagged && <div>聚水潭特殊单</div>}{r.classified && <div>聚胜算分类单</div>}{!r.tagged && !r.classified && '待复查'}</> },
        { title: '聚水潭', render: (_, r) => <>金额 {money(r.amount)}<br/>成本 {money(r.cost)}</> },
        { title: '聚胜算', render: (_, r) => <>净额 {money(r.report.netSales)}<br/>成本 {money(r.report.salesCost)}</> },
        { title: '聚胜算费用及利润', width: 165, render: (_, r) => <>预估运费 {money(r.report.estimatedFreight)}<br/>费用合计 {money(r.report.expenses)}<br/>经营利润 {money(r.report.operatingProfit)}</> },
        { title: '核实结果', width: 165, render: (_, r) => <><strong>{r.status}</strong><div>{r.operator} {r.reason}</div>{r.checked && <small>报表 {formatBeijingDate(r.checked)}</small>}</> },
      ]}/>}
  </section>
}
