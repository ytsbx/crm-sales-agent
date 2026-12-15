import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Button, Popconfirm, Table, Toast } from '@douyinfe/semi-ui'
import { listPayments, rejectPayment, type Payment } from '../../shared/api/order'
import PageHeader from '../../shared/components/PageHeader'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { emptyTextNode } from '../../shared/components/EmptyState'
import { usePermissions } from '../../shared/hooks/permissions'
import StatusDot from '../../shared/components/StatusDot'
import SectionCard from '../../shared/components/SectionCard'
import PaymentVoucherControl from '../common/PaymentVoucherControl'
import PaymentConfirmButton from '../common/PaymentConfirmButton'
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
  const queryClient = useQueryClient()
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
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['timeline', 'customer'] })
    void queryClient.invalidateQueries({ queryKey: ['jst-receivables'] })
    void queryClient.invalidateQueries({ queryKey: ['receivables'] })
    void queryClient.invalidateQueries({ queryKey: ['payments'] })
  }

  const rejectMutation = useMutation({
    mutationFn: (id: number) => rejectPayment(id, '金额或凭证有误'),
    onSuccess: () => {
      Toast.success('回款已驳回。')
      refresh()
      void queryClient.invalidateQueries({ queryKey: ['dashboard-summary'] })
      void queryClient.invalidateQueries({ queryKey: ['dashboard-team'] })
      void queryClient.invalidateQueries({ queryKey: ['dashboard-freight-details'] })
      void queryClient.invalidateQueries({ queryKey: ['analytics-freight-details'] })
    },
    onError: (error: Error) => Toast.error(error.message),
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
          <PaymentVoucherControl
            payment={record}
            onChanged={() => void queryClient.invalidateQueries({ queryKey: ['payments'] })}
          />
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
    {
      title: '操作',
      width: compact ? 100 : 130,
      render: (_: unknown, record: Payment) =>
        record.status === 'pending' && can('payment:manage') ? (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
            {/* 回款确认/驳回是财务动作、点一下立即生效，必须二次确认
                （主人 2026-10-06：表格里的动作「点一下就转换成功了，有点儿戏」）。 */}
            <PaymentConfirmButton payment={record} label="确认" onChanged={refresh} />
            <Popconfirm
              title="驳回这笔回款？"
              content="驳回后，这笔记录不计入实收。请告知登记人核对金额和凭证，再从订单对应期重新登记。"
              onConfirm={() => rejectMutation.mutate(record.id)}
            >
              <Button size="small" theme="borderless" type="danger">驳回</Button>
            </Popconfirm>
          </div>
        ) : (
          '-'
        ),
    },
  ]

  return (
    <div className="page-container">
      <PageHeader title="历史回款记录" extra={<Link to="/receivables">返回回款中心</Link>} />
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
