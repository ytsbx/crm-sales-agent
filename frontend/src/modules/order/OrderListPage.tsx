import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Table } from '@douyinfe/semi-ui'
import { listPayments, type Payment } from '../../shared/api/order'
import PageHeader from '../../shared/components/PageHeader'
import { useQuery } from '@tanstack/react-query'
import { emptyTextNode } from '../../shared/components/EmptyState'
import { usePermissions } from '../../shared/hooks/permissions'
import StatusDot from '../../shared/components/StatusDot'
import SectionCard from '../../shared/components/SectionCard'
import PaymentVoucherControl from '../common/PaymentVoucherControl'
import JstReceivables from './JstReceivables'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

export default function OrderListPage() {
  const { can } = usePermissions()
  const [params] = useSearchParams()
  if (!can('payment:view')) return <p className="workflow-guide">当前账号没有查看回款的权限。</p>
  if (params.get('tab') === 'payments') return <PaymentHistory />
  return <div className="page-container">
    <PageHeader title="回款中心" subtitle="待收按聚水潭整单应付减实付计算，分批出库只计一次。"
      extra={<Link to="/receivables?tab=payments">历史回款记录</Link>} />
    <SectionCard><JstReceivables key={params.get('order') ?? ''} canViewOrder={can('order:view')} /></SectionCard>
  </div>
}

function PaymentHistory() {
  const { can } = usePermissions()
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])
  const [paymentsPage, setPaymentsPage] = useState(1)
  const paymentsQuery = useQuery({
    queryKey: ['payments', paymentsPage],
    queryFn: () => listPayments({ page: paymentsPage, page_size: 20 }),
  })
  const paymentColumns = [
    {
      title: '订单号',
      dataIndex: 'order_no',
      width: compact ? 150 : 160,
      render: (v: string | null, record: Payment) => (
        <div style={{ minWidth: 0 }}>
          <div style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={v ?? '-'}>
            {v && can('order:view') ? <Link to={`/orders/${record.order_id}`}>{v}</Link> : v ?? '-'}
          </div>
          {compact && (
            <div style={{ marginTop: 2, fontSize: 12, color: 'var(--crm-text-3)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {record.plan_name ?? '-'}
            </div>
          )}
        </div>
      ),
    },
    ...(compact
      ? []
      : [{ title: '应收节点', dataIndex: 'plan_name', width: 120, render: (v: string | null) => v ?? '-' }]),
    { title: '收款日期', dataIndex: 'received_date', width: compact ? 108 : 118 },
    {
      title: '金额',
      dataIndex: 'received_amount',
      /* 金额右对齐：位数不同的钱左对齐时右边界参差，一眼读不出量级。 */
      align: 'right' as const,
      /* 全局 CSS 把每个单元格居中，Semi 的 align 不写 inline style，
         所以金额仍被居中；补一个 class 由下面 CSS 用 !important 兜住。 */
      className: 'cell-right',
      width: compact ? 104 : 118,
      render: (v: number, record: Payment) => formatMoney(toTwoDecimals(record.received_amount_exact ?? v), record.currency),
    },
    ...(compact
      ? []
      : [{ title: '方式', dataIndex: 'payment_method', width: 100, render: (v: string | null) => v ?? '-' }]),
    {
      title: '回款凭证',
      width: compact ? 120 : 170,
      render: (_: unknown, record: Payment) => (
        <div style={{ display: 'grid', gap: 2, justifyItems: 'center', minWidth: 0 }}>
          <PaymentVoucherControl payment={record} />
          {compact && (
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>{record.payment_method ?? '-'}</span>
          )}
        </div>
      ),
    },
    {
      title: compact ? '状态 / 确认人' : '状态',
      dataIndex: 'status_label',
      width: compact ? 96 : 110,
      render: (value: string, record: Payment) => {
        const dot = (
          <StatusDot label={value} tone={value === '已确认' ? 'green' : value === '已驳回' ? 'red' : value === '已作废' ? 'grey' : 'orange'} />
        )
        if (!compact) return dot
        return (
          <div style={{ display: 'grid', gap: 2, justifyItems: 'center' }}>
            {dot}
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              {record.status === 'voided'
                ? `作废人 ${record.voided_by_name ?? '-'}`
                : `确认人 ${record.confirmed_by_name ?? '-'}`}
            </span>
          </div>
        )
      },
    },
    ...(compact
      ? []
      : [{
          title: '确认人',
          dataIndex: 'confirmed_by_name',
          width: 100,
          render: (v: string | null) => v ?? '-',
        }]),
  ]

  return (
    <div className="page-container">
      <PageHeader title="历史回款记录" subtitle="仅供查阅，收款请在聚水潭办理" extra={<Link to="/receivables">返回回款中心</Link>} />
      <SectionCard>
        <Table<Payment>
          className="payments-table"
          columns={paymentColumns}
          dataSource={paymentsQuery.data?.items ?? []}
          loading={paymentsQuery.isLoading}
          rowKey="id"
          pagination={{
            currentPage: paymentsPage,
            pageSize: 20,
            total: paymentsQuery.data?.total ?? 0,
            onPageChange: setPaymentsPage,
          }}
          empty={emptyTextNode(paymentsQuery, '暂无历史回款记录')}
        />
      </SectionCard>
    </div>
  )
}
