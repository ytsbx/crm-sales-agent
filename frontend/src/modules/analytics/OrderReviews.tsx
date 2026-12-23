import { formatBeijingDateTime } from '../../shared/beijing-time'
import HelpTip from '../../shared/components/HelpTip'
import { weeklyReviewRefresh, reviewRefreshTip } from './weeklyReviewRefresh'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Select, Table } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'

type Row = { oid: string; orders?: string[]; missing?: string[]; day: string; staff?: string; amount?: string | null; reason: string; status?: string; category?: string }
type Report = { start: string; end: string; rows: Row[]; total?: string; missing?: number }
export function OrderReviews({ kind, userId }: { kind: 'fees' | 'exceptions'; userId: number }) {
  const [search, setSearch] = useState('')
  const [group, setGroup] = useState('')
  const [status, setStatus] = useState('待人工核实')
  const fees = kind === 'fees'
  const query = useQuery({ queryKey: ['order-reviews', userId, kind],
    queryFn: () => api.get<Report>('/order-reviews', { kind }), ...weeklyReviewRefresh })
  const data = query.data
  const rows = data?.rows ?? []
  const statuses = ['待人工核实', '自动跟踪', '已核实']
  const filtered = fees || !status ? rows : rows.filter(r => (r.status ?? '待人工核实') === status)
  const groups = Array.from(new Set(filtered.map(r => r.category).filter(Boolean))) as string[]
  const selected = groups.includes(group) ? group : ''
  const visible = filtered.filter(r => (!selected || selected === r.category) &&
    [r.oid, ...(r.orders ?? []), r.staff, r.reason].some(v => v?.includes(search.trim())))
  return <section>
    <h3>{fees ? '日发快递费单' : '订单核查'}</h3>
    <p>{fees ? '按商品名称或编码识别，仅列整单都是「日发快递费」的订单。订单应付未扣退款，实际运费以物流结算账单为准。'
      : '默认显示需要人工处理的订单。自动跟踪的订单随凭证更新，已核实仅代表对应事项已确认。'}</p>
    {query.isError && <p role="alert">读取失败，请刷新重试</p>}
    {data && <p>发货日期 {data.start} 至 {data.end}　{fees
      ? <>共 {rows.length} 单　整段应付合计 <strong>¥{data.total}</strong>　未计入 {data.missing} 单</>
      : <>{statuses.map(k => <span key={k} style={{ marginRight: 16 }}>{k} {rows.filter(r => (r.status ?? '待人工核实') === k).length} 组</span>)}</>}</p>}
    <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12, margin: '14px 0' }}>
      {!fees && <Select aria-label="处理状态" style={{ width: 155 }} value={status}
        optionList={['', ...statuses].map(value => ({ value, label: value || '全部状态' }))}
        onChange={v => { setStatus(String(v)); setGroup('') }} />}
      {!fees && <Select aria-label="核查类型" style={{ width: 190 }} value={selected}
        onChange={value => setGroup(String(value))}
        optionList={['', ...groups].map(value => ({
          value, label: (value || '全部核查类型') + '（' + filtered.filter(r => !value || r.category === value).length + '）',
        }))} />}
      <Input showClear style={{ width: 300 }} placeholder="订单号、业务员或原因" value={search} onChange={setSearch} />
      <Button onClick={() => query.refetch()} loading={query.isFetching}>刷新</Button>
      <HelpTip forLabel="刷新时间" text={reviewRefreshTip + ' 按发货日期统计至昨天。'} />
      {query.dataUpdatedAt > 0 && <small>上次刷新 {formatBeijingDateTime(query.dataUpdatedAt, true)}（北京时间）</small>}
      {data && <span>当前显示 {visible.length} {fees ? '单' : '组'}</span>}
    </div>
    <Table<Row> key={[status, selected, search].join('|')} rowKey={r => [r?.oid, r?.category].join('-')} size="small" loading={query.isFetching}
      dataSource={visible} pagination={{ pageSize: 20 }} empty={query.isError ? '读取失败' : '暂无符合条件的订单'}
      columns={[
        { title: '发货日期', dataIndex: 'day', width: 120 },
        { title: '订单号', width: 145, render: (_, r) => (r.orders ?? [r.oid]).map(id => <div key={id}>{id}{r.missing && !r.missing.includes(id) && '（关联）'}</div>) },
        { title: '业务员', width: 145, render: (_, r) => r.staff || '未归属' },
        { title: fees ? '订单应付' : '核查事项', width: 155, render: (_, r) => fees ? (r.amount == null ? '待核实' : '¥' + r.amount) : <>{r.category}<div style={{color: r.status === '待人工核实' ? 'var(--semi-color-warning)' : 'var(--crm-text-3)'}}>{r.status}</div></> },
        { title: fees ? '金额来源' : '核查结果', dataIndex: 'reason' },
      ]} />
  </section>
}
