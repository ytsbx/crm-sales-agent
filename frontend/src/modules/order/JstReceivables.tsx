import { useState } from 'react'
import { Button, Input, Modal, Table } from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../../shared/api/client'
import { emptyTextNode } from '../../shared/components/EmptyState'
import { formatMoney } from '../../shared/components/money'
import type { PageResult } from '../../shared/types'

interface Batch {
  outbound_no: string
  confirmed_date: string
  amount_excluding_freight: string | null
  source_freight: string | null
}

interface JstReceivable {
  jst_order_id: string
  customer_name: string | null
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

const money = (value: string | null) => value == null ? '—' : formatMoney(value, 'CNY')
const RECEIVED_LABEL = {
  jst_legacy_sandbox: '聚水潭沙箱实付',
  jst_supply_export: '聚水潭实付（网页补查）',
  jst_legacy_readonly: '聚水潭已付',
}

const receivedLabel = (row?: JstReceivable) =>
  row?.received_source ? RECEIVED_LABEL[row.received_source] : '已收'

export function useJstReceivables(orderNo: string, page: number, enabled = true, outstandingOnly = false) {
  return useQuery({
    enabled: enabled,
    staleTime: outstandingOnly ? 180_000 : 0,
    queryKey: ['jst-receivables', orderNo, page, outstandingOnly],
    queryFn: () => api.get<PageResult<JstReceivable>>('/receivables/jst', {
      outstanding_only: outstandingOnly, order_no: orderNo || undefined, page, page_size: 20,
    }),
  })
}

export default function JstReceivables({ canViewOrder }: { canViewOrder: boolean }) {
  const [params] = useSearchParams()
  const initial = params.get('order') ?? ''
  const [input, setInput] = useState(initial)
  const [orderNo, setOrderNo] = useState(initial)
  const [page, setPage] = useState(1)
  const [selectedOrder, setSelectedOrder] = useState<string | null>(null)
  const query = useJstReceivables(orderNo, page, true, !orderNo)
  const detail = query.data?.items.find((row) => row.jst_order_id === selectedOrder)

  function search() {
    setOrderNo(input.trim())
    setPage(1)
    if (input.trim() === orderNo && page === 1) void query.refetch({ cancelRefetch: false })
  }

  return <>
    <div className="toolbar">
      <Input aria-label="聚水潭订单号" placeholder="输入聚水潭原订单号" value={input} onChange={setInput}
        onEnterPress={search} maxLength={19} style={{ width: 220 }} />
      <Button onClick={search} loading={query.isFetching && input.trim() === orderNo}>查询</Button>
    </div>
    <Table<JstReceivable>
      rowKey="jst_order_id"
      dataSource={query.data?.items ?? []}
      loading={query.isLoading}
      pagination={{ currentPage: page, pageSize: 20, total: query.data?.total ?? 0, onPageChange: setPage }}
      empty={emptyTextNode(query, '没有符合条件的记录', orderNo ? '请核对原订单号' : '暂无已核实的待收款项')}
      columns={[
        { title: '聚水潭订单号', dataIndex: 'jst_order_id', render: (id: string) =>
          canViewOrder ? <Link to={`/orders/jst/${id}`}>{id}</Link> : id },
        { title: '客户', dataIndex: 'customer_name', render: (name: string | null) => name ?? '待认领' },
        { title: '明细', dataIndex: 'confirmed_batches', render: (count: number, row?: JstReceivable) =>
          <Button theme="borderless" onClick={() => row && setSelectedOrder(row.jst_order_id)}>
            查看 {count} 批
          </Button> },
        { title: '聚水潭应付', dataIndex: 'amount', align: 'right', render: (value: string | null, row?: JstReceivable) =>
          <><strong>{value == null ? '待核实' : money(value)}</strong>
            {row?.quote_tax && <div style={{ fontSize: 12 }}>报价含税 {money(row.quote_tax.gross_total)}</div>}</> },
        { title: '聚水潭已付', dataIndex: 'received_amount', align: 'right',
          render: (value: string | null, row?: JstReceivable) => row?.payment_status === '未结清' ? '—' : money(value) },
        { title: '待收金额', dataIndex: 'outstanding_amount', align: 'right',
          render: (value: string | null, row?: JstReceivable) => row?.payment_status === '未结清' ? '—' : <strong style={{color: Number(value) > 0 ? 'var(--semi-color-warning)' : undefined}}>{money(value)}</strong> },
        { title: '结算状态', dataIndex: 'payment_status', render: (status: string) =>
          status === '已结清' ? <span style={{ color: 'var(--semi-color-success)' }}>财务已结清</span>
            : status || '—' },
        { title: '数据状态', dataIndex: 'issues', render: (issues: string[], row?: JstReceivable) =>
          issues.length || row?.freight_note
            ? <Button size="small" theme="borderless" type="warning" onClick={() => row && setSelectedOrder(row.jst_order_id)}>查看说明</Button>
            : '—' },
      ]}
    />
    {detail && <Modal title={`订单 ${detail.jst_order_id} · 整单应付`} visible footer={null}
      width={Math.min(780, window.innerWidth - 24)} onCancel={() => setSelectedOrder(null)}>
      <p className="workflow-guide">
        {detail.payment_status}　应付 {detail.amount == null ? '待核实' : money(detail.amount)}{detail.payment_status !== '未结清' && <>　{receivedLabel(detail)} {money(detail.received_amount)}　待收 {money(detail.outstanding_amount)}</>}
      </p>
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
          { title: '本批金额（不含运费）', dataIndex: 'amount_excluding_freight', align: 'right', render: money },
          { title: '买家支付运费', dataIndex: 'source_freight', align: 'right', render: money },
        ]}
      />
      {detail.legacy_plan_amount != null && <p className="workflow-guide">
        原应收计划 {money(detail.legacy_plan_amount)}
      </p>}
      {!!detail.issues.length && <p className="workflow-guide">{detail.issues.join('、')}</p>}
    </Modal>}
  </>
}
