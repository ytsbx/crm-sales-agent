import { formatBeijingDateTime } from '../../shared/beijing-time'
import { orderDraftSourceLabel } from './order-draft-labels'
import { showDownloadResult } from '../../shared/download-feedback'
import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Table, Tabs, Tag } from '@douyinfe/semi-ui'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { getOrderDraft, listOrderDrafts, type OrderDraft } from '../../shared/api/order'
import { getCustomer } from '../../shared/api/customer'
import { downloadBizDoc, listBizDocs } from '../../shared/api/bizdoc'
export default function OrderDraftsPage() {
  const { id } = useParams()
  const draftId = Number(id)
  const query = useQuery({ queryKey: ['order-draft', draftId], queryFn: () => getOrderDraft(draftId), enabled: !!id, refetchOnWindowFocus: false, refetchOnReconnect: false })
  const customerQuery = useQuery({
    queryKey: ['customer', query.data?.customer_id],
    queryFn: () => getCustomer(query.data!.customer_id),
    enabled: !!query.data?.customer_id,
    staleTime: 60_000,
  })
  const draftSource = query.data ? orderDraftSourceLabel(query.data.source_context) : null
  useTabLabel(id && draftSource ? `订单准备 · ${draftSource}` : null)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  // 默认只看还在准备中的草稿；已转订单/已作废各自一个页签，不再混在一个列表里
  const [statusFilter, setStatusFilter] = useState('draft')
  const list = useQuery({ queryKey: ['order-drafts', statusFilter, page, pageSize], queryFn: () => listOrderDrafts({ status: statusFilter, page, page_size: pageSize }), enabled: !id })
  const docs = useQuery({ queryKey: ['draft-documents', draftId], queryFn: () => listBizDocs({ order_draft_id: draftId }), enabled: !!id })
  if (!id) return <div className="page-container"><PageHeader title="订单准备" subtitle="历史草稿仅供查阅，请在聚水潭录单" extra={<Link to="/orders">返回订单中心</Link>} />
    {list.error && <p>{list.error.message}</p>}
    {/* auto-height：单卡列表页会被 .page-container 的 flex 规则拉满整屏，
        草稿只有一条时卡片下半截全是白，像没加载完。内容少就按内容高度收住。
        注意注释必须放在花括号里，否则会被当成正文渲染到页面上。 */}
    <SectionCard className="auto-height">
      <Tabs
        type="line"
        activeKey={statusFilter}
        onChange={(key) => { setStatusFilter(key); setPage(1) }}
        tabList={[
          { tab: '草稿', itemKey: 'draft' },
          { tab: '已转正式订单', itemKey: 'converted' },
          { tab: '已作废', itemKey: 'cancelled' },
        ]}
      />
      <Table<OrderDraft> dataSource={list.data?.items ?? []} loading={list.isPending} rowKey="id" /* 一页装得下就不画分页条（2026-11-21 巡检）：草稿往往只有一两条，
   原来照样挂「显示第 1 条-第 1 条，共 1 条 + 翻页 + 每页条数：20」，
   翻页键和每页条数都是死的，白占一行。数据多过一页时原样出现。 */
          pagination={(list.data?.total ?? 0) <= pageSize ? false : { currentPage: page, pageSize, total: list.data?.total ?? 0, onPageChange: setPage, showSizeChanger: true, pageSizeOpts: [10, 20, 50, 100], onPageSizeChange: (size: number) => { setPageSize(size); setPage(1) } }} columns={[
      { title: '来源单据', width: 260, render: (_: unknown, row: OrderDraft) => orderDraftSourceLabel(row.source_context) },
      { title: '创建时间', width: 180, render: (_: unknown, row: OrderDraft) => formatBeijingDateTime(row.created_at) },
      {
        title: '状态',
        width: 170,
        render: (_: unknown, row: OrderDraft) => row.status === 'converted'
          ? <Tag color="green" size="small">已转正式订单</Tag>
          : row.status === 'cancelled'
            ? <Tag color="grey" size="small">已作废</Tag>
            : <Tag color="orange" size="small">草稿</Tag>,
      },
      { title: '明细数', width: 130, render: (_: unknown, row: OrderDraft) => `${row.items.length} 项` },
      {
        title: '操作',
        render: (_: unknown, row: OrderDraft) => (
          <Link to={`/order-drafts/${row.id}`}>查看</Link>
        ),
      },
    ]} />
      {/* 分页条被收掉时总数就没人说了（一屏最多装 pageSize 条），
          右下角补一句「共 N 条」把口径补回来。 */}
      {((list.data?.total ?? 0) <= pageSize) && (
        <div style={{ marginTop: 10, textAlign: 'right', fontSize: 12, color: 'var(--crm-text-3)' }}>
          共 {list.data?.total ?? 0} 条
        </div>
      )}
    </SectionCard></div>
  if (!query.data) return <div className="page-container">{query.error?.message ?? '读取草稿中…'}</div>
  const draft = query.data
  return <div className="page-container">
    <PageHeader title={customerQuery.data?.name ?? '历史订单草稿'} subtitle="历史草稿仅供查阅，请在聚水潭录单" extra={<Link to="/order-drafts">返回列表</Link>} />
    <SectionCard title={draftSource ?? '草稿明细'}>
      <p>交期 {draft.delivery_date ?? '—'} · 付款条件 {draft.payment_terms ?? '—'} · 备注 {draft.remark ?? '—'}</p>
      {draft.cancel && <p>作废原因 {draft.cancel.reason}</p>}
      {draft.order_id && <Link to={`/orders/${draft.order_id}`}>查看历史订单</Link>}
      <Table dataSource={draft.items} rowKey="id" pagination={false} columns={[
        { title: '名称', dataIndex: 'name' }, { title: '规格', dataIndex: 'specification' },
        { title: '数量', dataIndex: 'quantity' }, { title: '单价', dataIndex: 'unit_price' },
        { title: '备注', dataIndex: 'remark' },
      ]} />
      {(docs.data ?? []).map(doc => <p key={doc.id}>{doc.doc_no} V{doc.version} · <button type="button" className="crm-text-action" onClick={() => void showDownloadResult(downloadBizDoc(doc))}>下载 PDF</button></p>)}
    </SectionCard>
  </div>
}
