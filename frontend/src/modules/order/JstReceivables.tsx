import { paymentGap } from './verification'
import { useEffect, useState } from 'react'
import { Button, Input, Modal, Table, Tabs } from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import { api } from '../../shared/api/client'
import { emptyTextNode } from '../../shared/components/EmptyState'
import { formatMoney } from '../../shared/components/money'
import './jst-orders.css'

type MonthlyGroup = { key: string; name: string; count: number; amount: string }
type ReceivablePage = { groups?: MonthlyGroup[]; items: JstReceivable[]; total?: number; next_offset?: number | null }

interface Batch {
  buyer_account?: string | null
  receiver_name?: string | null
  outbound_no: string
  confirmed_date: string
  amount_excluding_freight: string | null
  source_freight: string | null
}

interface JstReceivable {
  jst_order_id: string
  customer_name: string | null
  buyer_accounts?: string[]
  confirmed_batches: number
  amount: string | null
  quote_tax?: { tax_amount: string; gross_total: string; note_matches: boolean } | null
  payment_status: string
  confirmed_refund: string | null
  received_amount: string | null
  received_source: 'jst_legacy_sandbox' | 'jst_legacy_readonly' | 'jst_supply_export' | null
  jst_paid_amount: string | null
  outstanding_amount: string | null
  quoted_freight: string | null
  order_freight: string | null
  freight_note: string | null
  legacy_plan_amount: string | null
  issues: string[]
  batches: Batch[]
}

export function receivableParty(row?: Pick<JstReceivable, 'customer_name' | 'buyer_accounts'>) {
  const customer = row?.customer_name?.trim()
  if (customer) return { label: '客户', name: customer }
  const buyer = row?.buyer_accounts?.join('、')
  return buyer ? { label: '聚水潭买家', name: buyer } : undefined
}

function PartyCell({ customer, buyers = [], batches }: {
  customer?: string | null
  buyers?: string[]
  batches: Batch[]
}) {
  const accounts = new Set(buyers)
  const recipients = new Set<string>()
  for (const batch of batches) {
    if (batch.buyer_account) accounts.add(batch.buyer_account)
    if (batch.receiver_name) recipients.add(batch.receiver_name)
  }
  const lines = [
    ['客户', customer?.trim()],
    ['买家', [...accounts].join('、')],
    ['收件人', [...recipients].join('、')],
  ].filter(([, value]) => value)
  if (!lines.length) return <span className="jst-orders-muted">暂无客户信息</span>
  return <div className="jst-orders-customer-context" style={{ textAlign: 'left', lineHeight: '18px' }}>
    {lines.map(([role, name]) => {
      const Line = role === '收件人' ? 'span' : 'strong'
      return <Line className="jst-orders-customer-hint" key={role} title={role === '买家' ? '聚水潭买家' : undefined}>
        {role}：{name}
      </Line>
    })}
  </div>
}

const money = (value: string | null) => value == null ? '—' : formatMoney(value, 'CNY')
const RECEIVED_LABEL = {
  jst_legacy_sandbox: '聚水潭沙箱实付',
  jst_supply_export: '聚水潭实付（网页补查）',
  jst_legacy_readonly: '聚水潭已付',
}

const isMonthly = (row?: JstReceivable) =>
  ['已结清', '未结清', '历史未打标'].includes(row?.payment_status ?? '')

function settlementLabel(status: string) {
  if (status === '已付清') return '应付与已付相符'
  if (status === '已结清') return '月结已结清'
  if (status === '未结清') return '月结未结清'
  if (status === '历史未打标') return '月结历史未打标'
  return status || '—'
}

const receivedLabel = (row?: JstReceivable) =>
  row?.received_source ? RECEIVED_LABEL[row.received_source] : '已收'

export function useJstReceivables(orderNo: string, page: number, enabled = true, outstandingOnly = false, reviewOffset?: number, pageSize = 20, channel?: string, ledger?: string, groupKey?: string) {
  return useQuery({
    enabled: enabled,
    staleTime: outstandingOnly || reviewOffset != null ? 180_000 : 0,
    queryKey: ['jst-receivables', orderNo, page, outstandingOnly, reviewOffset, pageSize, channel, ledger, groupKey],
    queryFn: ({signal}) => api.get<ReceivablePage>('/receivables/jst', {
      channel, ledger_tab: ledger, group_key: groupKey, review_offset: reviewOffset, outstanding_only: outstandingOnly, order_no: orderNo || undefined, page, page_size: pageSize,
    }, {signal, timeout: 60000}),
  })
}

export default function JstReceivables({ canViewOrder }: { canViewOrder: boolean }) {
  const [params] = useSearchParams()
  const initial = params.get('order') ?? ''
  const [input, setInput] = useState(initial)
  const [orderNo, setOrderNo] = useState(initial)
  const [page, setPage] = useState(1)
  const [selectedOrder, setSelectedOrder] = useState<string | null>(null)
  const [tab, setTab] = useState(initial ? 'all' : 'due')
  const [pageSize, setPageSize] = useRememberedPageSize()
  const review = tab === 'review'
  const [group, setGroup] = useState<MonthlyGroup>()
  const monthly = tab === 'monthly'
  const query = useJstReceivables(orderNo, page, true, tab === 'due', undefined, pageSize,
    undefined, review || monthly ? tab : undefined, group?.key)
  const total = query.data?.total
  function changeView(key: string) {
    setTab(key)
    setGroup(undefined)
    setPage(1)
    setOrderNo('')
    setInput('')
    setSelectedOrder(null)
  }
  useEffect(() => {
    if (total != null && page > Math.max(1, Math.ceil(total / pageSize))) setPage(1)
  }, [page, pageSize, total])
  const hint = monthly ? '仅显示 2026-12-20 起财务尚未标记结清的月结单。应付合计不代表欠款。'
    : review ? '应付、实付或拆单信息不完整，暂不计入待收金额。'
    : tab === 'due' ? '按聚水潭应付减去已付计算待收金额，月结单不计入' : '聚水潭已付金额仅供核对，月结以财务收款标记为准'
  const detail = query.data?.items?.find((row) => row.jst_order_id === selectedOrder)
  const party = receivableParty(detail)
  const showBatchParties = canViewOrder && detail?.batches?.some(batch => batch.buyer_account || batch.receiver_name)

  function search() {
    if (input.trim()) setTab('all')
    setGroup(undefined)
    setSelectedOrder(null)
    setOrderNo(input.trim())
    setPage(1)
    if (input.trim() === orderNo && page === 1) {
      void query.refetch({ cancelRefetch: false })

    }
  }

  return <>
    <Tabs activeKey={tab} onChange={changeView}>
      <Tabs.TabPane itemKey="due" tab="待收款" />
      <Tabs.TabPane itemKey="monthly" tab="月结" />
      <Tabs.TabPane itemKey="review" tab="待核实" />
      <Tabs.TabPane itemKey="all" tab="全部" />
    </Tabs>
    <div className="toolbar" style={{marginBlock:16, flexWrap:'wrap'}}>
      <span style={{color:'var(--crm-text-3)', fontSize:13, marginRight:'auto'}}>{hint}</span>
      <Input aria-label="聚水潭订单号" placeholder="搜索聚水潭原订单号" value={input} onChange={setInput}
        onEnterPress={search} maxLength={19} style={{ width: 220 }} />
      <Button onClick={search} loading={query.isFetching && input.trim() === orderNo}>查询</Button>
    </div>
    {group && <div className="toolbar" style={{marginBottom:12}}>
      <Button theme="borderless" onClick={() => {setGroup(undefined); setPage(1); setSelectedOrder(null)}}>← 返回月结汇总</Button>
      <strong>{group.name}</strong>
    </div>}
    {/* 汇总行和订单行结构不同，切换时不能让表格按新列渲染缓存的旧行。 */}
    {monthly && !group ? <Table<MonthlyGroup> key="monthly-groups" rowKey="key" pagination={false}
      dataSource={query.data?.groups ?? []} loading={query.isLoading}
      empty={query.isLoading ? null : emptyTextNode(query, '暂无未结清月结单')}
      columns={[
        { title: '客户 / 买家', dataIndex:'name' },
        { title:'未结清订单数', dataIndex:'count', align:'center' },
        { title:'订单应付合计', dataIndex:'amount', align:'right', render:(value:string) => <strong>{money(value)}</strong> },
        { title:'操作', align:'center', render:(_,row) => <Button size="small" theme="borderless"
          onClick={() => { setGroup(row); setPage(1) }}>查看订单</Button> },
      ]} /> : <Table<JstReceivable>
      key="receivable-orders"
      rowKey="jst_order_id"
      dataSource={query.data?.items ?? []}
      loading={query.isLoading}
      pagination={false}
      empty={query.isLoading ? null : emptyTextNode(query, '没有符合条件的记录', orderNo ? '请核对原订单号' : review ? '暂无需要核实的订单' : tab === 'due' ? '暂无已核实的待收款项，可切换到「待核实」或「全部」查看其他订单' : '暂无订单')}
      columns={[
        { title: '聚水潭订单号', dataIndex: 'jst_order_id', render: (id: string) =>
          canViewOrder ? <Link to={`/orders/jst/${id}`}>{id}</Link> : id },
        { title: '客户信息', dataIndex: 'customer_name', width: '22%', render: (_, row) =>
          <PartyCell customer={row?.customer_name} buyers={row?.customer_name ? [] : row?.buyer_accounts}
            batches={canViewOrder ? row?.batches ?? [] : []} /> },
        { title: '明细', dataIndex: 'confirmed_batches', render: (count: number, row?: JstReceivable) =>
          <Button theme="borderless" onClick={() => row && setSelectedOrder(row.jst_order_id)}>
            查看 {count} 批
          </Button> },
        { title: '聚水潭应付', dataIndex: 'amount', align: 'right', render: (value: string | null, row?: JstReceivable) =>
          <><strong>{value == null ? paymentGap(row?.issues ?? [], 'due') : money(value)}</strong>
            {row?.quote_tax && <div style={{ fontSize: 12 }}>报价含税 {money(row.quote_tax.gross_total)}</div>}</> },
        { title: '聚水潭已付', dataIndex: 'received_amount', align: 'right',
          render: (value: string | null, row?: JstReceivable) => isMonthly(row) ? '—' : value == null ? paymentGap(row?.issues ?? [], 'paid') : money(value) },
        { title: '待收金额', dataIndex: 'outstanding_amount', align: 'right',
          render: (value: string | null, row?: JstReceivable) => isMonthly(row) || value == null ? '—' : <strong style={{color: Number(value) > 0 ? 'var(--semi-color-warning)' : undefined}}>{money(value)}</strong> },
        { title: '结算状态', dataIndex: 'payment_status', render: (status: string) =>
          status === '已结清' ? <span style={{ color: 'var(--semi-color-success)' }}>{settlementLabel(status)}</span>
            : settlementLabel(status) },
        { title: '数据状态', dataIndex: 'issues', render: (issues: string[], row?: JstReceivable) =>
          issues?.length || row?.freight_note
            ? <Button size="small" theme="borderless" type="warning" onClick={() => row && setSelectedOrder(row.jst_order_id)}>{issues?.[0]?.split('，')[0] || '查看运费说明'}</Button>
            : '—' },
      ]}
    />}
    <div style={{display:'flex', alignItems:'center', justifyContent:'flex-end', flexWrap:'wrap', gap:12, marginTop:16}}>
      {total != null && total > 0 && <AppPagination page={page} pageSize={pageSize} total={total}
        showTotal onPageChange={setPage} onPageSizeChange={setPageSize} />}
    </div>
    {detail && <Modal title={`订单 ${detail.jst_order_id} · 整单应付`} visible footer={null}
      width={Math.min(780, window.innerWidth - 24)} onCancel={() => setSelectedOrder(null)}>
      {party && (!showBatchParties || party.label === '客户') && <p style={{overflowWrap:'anywhere'}}>{party.label}　<strong>{party.name}</strong></p>}
      <p className="workflow-guide">
        {settlementLabel(detail.payment_status)}　应付 {detail.amount == null ? paymentGap(detail.issues ?? [], 'due') : money(detail.amount)}{!isMonthly(detail) && <>　{receivedLabel(detail)} {detail.received_amount == null ? paymentGap(detail.issues ?? [], 'paid') : money(detail.received_amount)}　待收 {money(detail.outstanding_amount)}</>}
      </p>
      {detail.payment_status === '已付清' && <p>这里只核对聚水潭金额，实际到账以财务记录为准。</p>}
      {detail.payment_status === '寄样已支付' && <p>原单与拆分后的付款记录对应同一笔款项，按原单计一次。</p>}
      {detail.payment_status === '未结清' && <p>这笔订单按月结算，聚水潭原单还没有「已收款（财务用）」标签。</p>}
      {detail.payment_status === '历史未打标' && <p>该订单在 2026-12-20 前按月结算，财务未补打历史收款标签，不计入月结未结清。</p>}
      {detail.payment_status === '已结清' && <p>结清依据　聚水潭原单「已收款（财务用）」标签</p>}
      {detail.quote_tax && <p className="workflow-guide">
        原报价含税应收 {money(detail.quote_tax.gross_total)}　其中税额 {money(detail.quote_tax.tax_amount)}
        <br />税款到账以财务记录为准
        {!detail.quote_tax.note_matches && <strong>　聚水潭便签与原报价不一致</strong>}
      </p>}
      {detail.confirmed_refund && <p>已确认退款 {money(detail.confirmed_refund)}</p>}
      {(detail.order_freight != null || detail.freight_note) && <p className="workflow-guide">
        {detail.quoted_freight != null && <>报价代收运费 {money(detail.quoted_freight)}　</>}
        聚水潭原单运费 {detail.order_freight == null ? '未提供' : money(detail.order_freight)}
        {detail.freight_note && <>　{detail.freight_note}</>}
      </p>}
      <Table<Batch> size="small" rowKey="outbound_no" pagination={false} dataSource={detail.batches}
        columns={[
          { title: '出库单号', dataIndex: 'outbound_no' },
          { title: '出库日期', dataIndex: 'confirmed_date' },
          ...(showBatchParties ? [{
            title: '买家 / 收件人', dataIndex: 'receiver_name', width: '28%',
            render: (_: unknown, batch?: Batch) => <PartyCell batches={batch ? [batch] : []} />,
          }] : []),
          { title: '本批金额（不含运费）', dataIndex: 'amount_excluding_freight', align: 'right', render: money },
          { title: '买家支付运费', dataIndex: 'source_freight', align: 'right', render: money },
        ]}
      />
      {detail.legacy_plan_amount != null && <p className="workflow-guide">
        原应收计划 {money(detail.legacy_plan_amount)}
      </p>}
      {!!detail.issues?.length && <p className="workflow-guide">{detail.issues.join('、')}</p>}
    </Modal>}
  </>
}
