import { useEffect, useState } from 'react'
import { Banner, Button, Input, SideSheet, Table, Tabs } from '@douyinfe/semi-ui'
import { IconRefresh, IconSearch } from '@douyinfe/semi-icons'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import './mes-orders.css'

import MesPlanDetail from './MesPlanDetail'
import {
  getMesReadiness,
  listMesQueue,
  type MesQueueItem,
  type MesQueueStatus,
} from '../../shared/api/mes'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import HelpTip from '../../shared/components/HelpTip'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import { usePermissions } from '../../shared/hooks/permissions'

const STATUS_TABS: { key: MesQueueStatus | 'all'; label: string }[] = [
  { key: 'pending', label: '待确认' },
  { key: 'submitted', label: '待审批' },
  { key: 'approved', label: '已通过' },
  { key: 'pushed', label: '已推送' },
  { key: 'not_required', label: '无需生产' },
  { key: 'all', label: '全部' },
]

const STATUS_TONE = {
  pending: 'amber',
  submitted: 'blue',
  approved: 'cyan',
  pushed: 'green',
  not_required: 'grey',
} as const

const JST_STATUS: Record<string, string> = {
  WaitPay: '待付款',
  WaitConfirm: '待确认',
  WaitFConfirm: '待财务确认',
  Confirmed: '已确认',
  WaitSend: '待发货',
  WaitOuterSent: '外仓待发',
  Cancelled: '已取消',
  SentCancelled: '发货后取消',
  Delete: '已作废',
}

function qty(value: string | null | undefined): string {
  if (!value) return '0'
  return value.replace(/\.?0+$/, '') || '0'
}

function pushHint(row: MesQueueItem): string {
  const push = row.last_push
  if (!push) return ''
  if (push.status === 'unknown') return '推送结果待查证，可打开后重试'
  if (push.status === 'failed' || push.status === 'skipped') return '上次推送未完成，可打开后重试'
  if (push.state) return `MES 状态：${push.state}`
  return ''
}

export default function MesOrdersPage() {
  const { can } = usePermissions()
  const [status, setStatus] = useState<MesQueueStatus | 'all'>('pending')
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [selected, setSelected] = useState<MesQueueItem | null>(null)

  useEffect(() => {
    const timer = setTimeout(() => {
      const next = keywordInput.trim()
      setKeyword((current) => {
        if (current !== next) setPage(1)
        return next
      })
    }, 300)
    return () => clearTimeout(timer)
  }, [keywordInput])

  const readiness = useQuery({
    queryKey: ['mes-readiness'],
    queryFn: getMesReadiness,
    staleTime: 60000,
    retry: false,
    refetchOnWindowFocus: false,
  })
  const queue = useQuery({
    queryKey: ['mes-queue', status, keyword, page, pageSize],
    queryFn: () => listMesQueue({ status, keyword, page, page_size: pageSize }),
    staleTime: 10000,
    retry: false,
    refetchOnWindowFocus: false,
  })

  const counts = queue.data?.counts ?? {}
  const items = queue.data?.items ?? []
  const emptyText = keyword
    ? '没有符合条件的待确认订单'
    : status === 'pending'
      ? '当前没有待确认份额的未出库正式单'
      : '当前状态下没有订单'

  function openDetail(row: MesQueueItem) {
    setSelected(row)
  }

  return (
    <div className="page-container">
      <PageHeader
        title={(
          <span className="mes-title-with-help">
            MES 待发
            <HelpTip
              forLabel="MES 待发规则"
              text="聚水潭未出库的正式销售单先在这里按原报价行拆分供货份额：外仓、工厂、待分配三者之和等于有效应交量；工厂份额再分现货与需生产。提交主管审批通过后，只把工厂份额推送 MES，待分配量不投产；全外仓或没有工厂份额时不推送"
            />
          </span>
        )}
        subtitle="先核对每行供货份额，主管审批后只把工厂份额推送 MES"
        extra={(
          <Button
            icon={<IconRefresh />}
            loading={queue.isFetching}
            onClick={() => { void queue.refetch() }}
          >刷新</Button>
        )}
      />
      <SectionCard className="mes-orders-card auto-height">
        {readiness.data && !readiness.data.configured && (
          <Banner
            type="warning"
            fullMode={false}
            closeIcon={null}
            className="mes-readiness-banner"
            description={`MES 连接尚未配置完整（缺少：${readiness.data.missing_config.join('、')}）；可以先核对保存份额，但审批后自动推送会失败并保留「已通过」，待配置补齐后再重试。当前接收厂：${readiness.data.receiving_factory}`}
          />
        )}
        <Tabs activeKey={status} onChange={(key) => { setStatus(key as MesQueueStatus | 'all'); setPage(1) }}>
          {STATUS_TABS.map((tab) => (
            <Tabs.TabPane
              key={tab.key}
              itemKey={tab.key}
              tab={`${tab.label}${counts[tab.key] != null ? `（${counts[tab.key]}）` : ''}`}
            />
          ))}
        </Tabs>
        <div className="mes-orders-toolbar">
          <Input
            prefix={<IconSearch />}
            value={keywordInput}
            onChange={setKeywordInput}
            placeholder="搜索客户 / 订单号 / 报价单号"
            showClear
            maxLength={80}
            style={{ maxWidth: 320 }}
            aria-label="搜索 MES 待发订单"
          />
          <span className="mes-toolbar-meta">
            共 <strong>{queue.data?.total ?? 0}</strong> 单
            {readiness.data?.receiving_factory && <> · 接收厂：{readiness.data.receiving_factory}</>}
          </span>
        </div>

        {queue.isError && <Banner type="warning" description={queue.error instanceof Error ? queue.error.message : '加载失败'} />}
        {!queue.isError && (
          <div className="mes-orders-scroll">
            <Table<MesQueueItem>
              className="mes-orders-table"
              size="small"
              rowKey="jst_order_id"
              dataSource={items}
              loading={queue.isLoading}
              pagination={false}
              empty={emptyText}
              onRow={(record) => ({ onDoubleClick: () => { if (record) openDetail(record) } })}
              columns={[
                {
                  title: '客户 / 订单',
                  width: 250,
                  render: (_: unknown, row: MesQueueItem) => {
                    const jstLabel = JST_STATUS[row.jst_status] ?? row.jst_status
                    return (
                      <div className="mes-order-cell">
                        <strong>{row.customer_name || '未命名客户'}</strong>
                        <span>
                          {can('order:view') ? (
                            <Link to={`/orders/jst/${row.jst_order_id}`}>{row.order_no}</Link>
                          ) : row.order_no}
                          {jstLabel ? ` · ${jstLabel}` : ''}
                        </span>
                      </div>
                    )
                  },
                },
                {
                  title: '报价', width: 150,
                  render: (_: unknown, row: MesQueueItem) => (
                    <div className="mes-quote-cell">
                      {row.quote_id && can('quote:view') ? (
                        <Link to={`/quotes/${row.quote_id}`}>{row.quote_no}</Link>
                      ) : <span>{row.quote_no || '—'}</span>}
                      {row.version_no != null && <span>第 {row.version_no} 版 · {row.line_count} 行</span>}
                    </div>
                  ),
                },
                {
                  title: '供货份额',
                  width: 230,
                  render: (_: unknown, row: MesQueueItem) => (
                    <div className="mes-share-cell">
                      <span>外仓 <strong>{qty(row.shares_summary.external_qty)}</strong></span>
                      <span>工厂 <strong>{qty(row.shares_summary.factory_qty)}</strong></span>
                      <span className={Number(row.shares_summary.unassigned_qty) > 0 ? 'mes-text-warn' : undefined}>
                        待分配 <strong>{qty(row.shares_summary.unassigned_qty)}</strong>
                      </span>
                    </div>
                  ),
                },
                {
                  title: '交期', width: 110,
                  render: (_: unknown, row: MesQueueItem) => row.promised_date
                    ? <span className="mes-date">{row.promised_date}</span>
                    : <span className="mes-muted">未填写</span>,
                },
                {
                  title: '状态', width: 190,
                  render: (_: unknown, row: MesQueueItem) => {
                    const hint = pushHint(row)
                    return (
                      <div className="mes-status-cell">
                        <StatusDot label={row.status_label} tone={STATUS_TONE[row.queue_status]} bold />
                        {!row.eligible && (
                          <span className="mes-status-blocked" title={row.blocked_reason ?? '当前订单状态不可推送'}>
                            不可推送：{row.blocked_reason || '聚水潭状态异常'}
                          </span>
                        )}
                        {hint && <span className={row.last_push?.status !== 'success' ? 'mes-status-warn' : 'mes-muted'}>{hint}</span>}
                      </div>
                    )
                  },
                },
                {
                  title: '操作', width: 100, align: 'center',
                  render: (_: unknown, row: MesQueueItem) => (
                    <button type="button" className="crm-text-action" onClick={() => openDetail(row)}>
                      {row.queue_status === 'pending' ? '核对份额' : '查看'}
                    </button>
                  ),
                },
              ]}
            />
          </div>
        )}
        {queue.data && queue.data.total > pageSize && (
          <div className="mes-orders-pagination">
            <AppPagination
              page={page}
              pageSize={pageSize}
              total={queue.data.total}
              showTotal
              onPageChange={setPage}
              onPageSizeChange={(size) => { setPageSize(size); setPage(1) }}
            />
          </div>
        )}
      </SectionCard>

      <SideSheet
        visible={Boolean(selected)}
        onCancel={() => setSelected(null)}
        width={Math.min(1120, window.innerWidth)}
        title={selected
          ? `MES 份额核对 · ${selected.customer_name || '未命名客户'} / ${selected.order_no}`
          : 'MES 份额核对'}
        bodyStyle={{ padding: 0 }}
      >
        {selected && <MesPlanDetail jstOrderId={selected.jst_order_id} />}
      </SideSheet>
    </div>
  )
}