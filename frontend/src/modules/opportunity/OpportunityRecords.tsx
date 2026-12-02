import { formatBeijingDateTime } from '../../shared/beijing-time'
import { orderDraftSourceLabel } from '../order/order-draft-labels'
import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Table, TextArea, Toast } from '@douyinfe/semi-ui'
import { createCustomInquiry, listCustomInquiries, type CustomInquiryRow } from '../../shared/api/inquiry'
import { createQuote, listQuotes, type Quote } from '../../shared/api/quote'
import { listSamples, type SampleRequestRow } from '../../shared/api/sample'
import { listOrders, listOrderDrafts, type OrderDraft, type Order } from '../../shared/api/order'
import { usePermissions } from '../../shared/hooks/permissions'
import { emptyText } from '../../shared/hooks/emptyText'
import FormLabel from '../../shared/components/FormLabel'
import HelpTip from '../../shared/components/HelpTip'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

/** 一条商机承载一次独立采购需求，各单据保留自己的业务状态。 */
export default function OpportunityRecords({ opportunityId, customerId, title }: {
  opportunityId: number; customerId: number; title: string
}) {
  const { can } = usePermissions()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [inquiryVisible, setInquiryVisible] = useState(false)
  const [confirmNewQuote, setConfirmNewQuote] = useState(false)
  const [inquiryForm, setInquiryForm] = useState({ title, description: '', quantity: '' })
  const [pages, setPages] = useState({ inquiries: 1, quotes: 1, samples: 1, orders: 1, drafts: 1 })
  const [pageSizes, setPageSizes] = useState({ inquiries: 10, quotes: 10, samples: 10, orders: 10, drafts: 10 })
  // 一次"生成报价"意图一把键（第八批 8.15）：在 mutationFn 里现生成的话，
  // 弱网重试会换新键、服务端仍会建第二条报价。
  const inquiries = useQuery({
    queryKey: ['custom-inquiries', { opportunityId, page: pages.inquiries, pageSize: pageSizes.inquiries }],
    queryFn: () => listCustomInquiries({ opportunity_id: opportunityId, page: pages.inquiries, page_size: pageSizes.inquiries }),
    enabled: can('quote:view'),
  })
  const quotes = useQuery({
    queryKey: ['quotes', { opportunityId, page: pages.quotes, pageSize: pageSizes.quotes }],
    queryFn: () => listQuotes({ opportunity_id: opportunityId, page: pages.quotes, page_size: pageSizes.quotes }),
    enabled: can('quote:view'),
  })
  const samples = useQuery({
    queryKey: ['samples', { opportunityId, page: pages.samples, pageSize: pageSizes.samples }],
    queryFn: () => listSamples({ opportunity_id: opportunityId, page: pages.samples, page_size: pageSizes.samples }),
    enabled: can('sample:view'),
  })
  const orders = useQuery({
    queryKey: ['orders', { opportunityId, page: pages.orders, pageSize: pageSizes.orders }],
    queryFn: () => listOrders({ opportunity_id: opportunityId, page: pages.orders, page_size: pageSizes.orders }),
    enabled: can('order:view'),
  })
  const drafts = useQuery({ queryKey: ['order-drafts', { opportunityId, page: pages.drafts, pageSize: pageSizes.drafts }], queryFn: () => listOrderDrafts({ opportunity_id: opportunityId, page: pages.drafts, page_size: pageSizes.drafts }), enabled: can('order:view') })
  // 一页装得下时不画分页条（2026-11-21 巡检）
  // ------------------------------------------------------------
  // 这一页竖直排着「定制询价 / 报价 / 打样 / 订单草稿 / 订单」五块表，每块各带一条
  // 分页栏：只有 1 条数据也照样摆出「显示第 1 条-第 1 条，共 1 条 + 翻页 + 每页条数」，
  // 五条分页栏把页面切成一段一段，翻页按钮永远灰着。数据装得下一页就返回 false，
  // 条数改由每块标题旁的「共 N 条」交代。
  const pagination = (key: keyof typeof pages, total: number) =>
    total <= pageSizes[key]
      ? (false as const)
      : {
          currentPage: pages[key], pageSize: pageSizes[key], total, showSizeChanger: true,
          pageSizeOpts: [10, 20, 50, 100],
          onPageChange: (page: number) => setPages((current) => ({ ...current, [key]: page })),
          onPageSizeChange: (size: number) => {
            setPageSizes((current) => ({ ...current, [key]: size }))
            setPages((current) => ({ ...current, [key]: 1 }))
          },
        }
  const count = (total: number) => (
    <span style={{ marginLeft: 8, fontSize: 12, fontWeight: 400, color: 'var(--crm-text-3)' }}>
      共 {total} 条
    </span>
  )
  const inquiryMutation = useMutation({
    mutationFn: () => createCustomInquiry({
      title: inquiryForm.title.trim(), description: inquiryForm.description.trim() || null,
      quantity: inquiryForm.quantity.trim() ? Number(inquiryForm.quantity) : null,
      customer_id: customerId, opportunity_id: opportunityId,
    }),
    onSuccess: () => {
      setInquiryVisible(false)
      void queryClient.invalidateQueries({ queryKey: ['custom-inquiries'] })
      void queryClient.invalidateQueries({ queryKey: ['custom-inquiry-summary'] })
      Toast.success('定制询价已记录并关联当前商机')
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const quoteMutation = useMutation({
    mutationFn: () =>
      createQuote({
        opportunity_id: opportunityId,
      }),
    onSuccess: (data) => {
      setConfirmNewQuote(false)
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      navigate(`/quotes/${data.quote_id}`)
    },
    onError: (error: Error) => {
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      Toast.error(error.message)
    },
  })
  const quoteCount = quotes.data?.total ?? 0
  const createNewQuote = () => {
    if (!quoteMutation.isPending) quoteMutation.mutate()
  }

  return <div style={{ display: 'grid', gap: 24 }}>
    <div style={{ color: 'var(--crm-text-3)', fontSize: 13 }}>
      当前商机对应本次采购需求。下面只展示关联这条商机的单据；客户的其他采购独立管理。
    </div>
    {can('quote:view') && <>
      <div>
        <div className="toolbar"><strong>定制询价及修订</strong>{count(inquiries.data?.total ?? 0)}<div style={{ flex: 1 }} />
          {can('quote:manage') && <Button onClick={() => {
            setInquiryForm({ title, description: '', quantity: '' }); setInquiryVisible(true)
          }}>记录定制询价</Button>}
        </div>
        <Table<CustomInquiryRow> rowKey="id" loading={inquiries.isLoading}
          dataSource={inquiries.data?.items ?? []} empty={emptyText(inquiries, '暂无关联定制询价')}
          pagination={pagination('inquiries', inquiries.data?.total ?? 0)} columns={[
            { title: '需求编号', dataIndex: 'inquiry_no' },
            { title: '需求', render: (_: unknown, row: CustomInquiryRow) => <Link to={`/inquiries?opportunity_id=${opportunityId}`}>{row.title}</Link> },
            { title: '版本', render: (_: unknown, row: CustomInquiryRow) => `V${row.version ?? 1} · ${row.version_state_label ?? '当前版'}` },
            { title: '状态', dataIndex: 'status_label' },
          ]} />
      </div>
      <div>
        <div className="toolbar"><strong>报价</strong>{quotes.isSuccess && count(quoteCount)}<div style={{ flex: 1 }} />
          {can('quote:manage') && quotes.isSuccess && (
            <Button loading={quoteMutation.isPending} onClick={() => {
              if (quoteCount > 0) setConfirmNewQuote(true)
              else createNewQuote()
            }}>新建报价</Button>
          )}
        </div>
        {quotes.isSuccess && (
          <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginBottom: 8 }}>
            {quoteCount > 0
              ? '继续编辑或出新版，请打开下方的报价单。'
              : '新建报价会带入已登记的商品。无 SKU 的定制件请从上方的定制询价转报价。'}
          </div>
        )}
        <Table<Quote> rowKey="id" loading={quotes.isLoading} dataSource={quotes.data?.items ?? []}
          empty={emptyText(quotes, '暂无关联报价')} pagination={pagination('quotes', quotes.data?.total ?? 0)} columns={[
            { title: '报价单号', render: (_: unknown, row: Quote) => <Link to={`/quotes/${row.id}`}>{row.quote_no}</Link> },
            { title: '当前版本', render: (_: unknown, row: Quote) => row.current_version_no ? `V${row.current_version_no}` : '-' },
            { title: '报价状态', dataIndex: 'status_label' },
          ]} />
      </div>
    </>}
    {can('sample:view') && <div>
      <div className="toolbar"><strong>打样</strong>{count(samples.data?.total ?? 0)}<div style={{ flex: 1 }} />
        {can('sample:manage') && <Button onClick={() => navigate(`/samples?create_opportunity_id=${opportunityId}`)}>申请打样</Button>}
      </div>
      <Table<SampleRequestRow> rowKey="id" loading={samples.isLoading} dataSource={samples.data?.items ?? []}
        empty={emptyText(samples, '暂无关联打样')} pagination={pagination('samples', samples.data?.total ?? 0)} columns={[
          { title: '申请', render: (_: unknown, row: SampleRequestRow) => <Link to={`/samples/${row.id}`}>打样申请 #{row.id}</Link> },
          { title: '状态', dataIndex: 'status_label' },
          {
            title: (
              <span className="crm-help-label">
                客户确认
                <HelpTip forLabel="客户确认" text="客户收到样品后对样品的结论：接受或未通过。它和签收是两件事，签收只代表客户收到了。" />
              </span>
            ),
            dataIndex: 'confirm_status_label',
          },
        ]} />
    </div>}
    {can('order:view') && (
      <div>
        <strong>订单准备</strong>{count(drafts.data?.total ?? 0)}
        <Table<OrderDraft>
          rowKey="id"
          loading={drafts.isLoading}
          dataSource={drafts.data?.items ?? []}
          empty={emptyText(drafts, '暂无订单准备记录')}
          pagination={pagination('drafts', drafts.data?.total ?? 0)}
          columns={[
            {
              title: '来源单据',
              render: (_: unknown, row: OrderDraft) => (
                <Link to={`/order-drafts/${row.id}`}>{orderDraftSourceLabel(row.source_context)}</Link>
              ),
            },
            { title: '创建时间', render: (_: unknown, row: OrderDraft) => formatBeijingDateTime(row.created_at) },
            {
              title: '状态',
              render: (_: unknown, row: OrderDraft) =>
                row.status === 'converted' ? '已转正式订单' : row.status === 'cancelled' ? '已作废' : '草稿',
            },
          ]}
        />
      </div>
    )}
    {can('order:view') && <div>
      <div className="toolbar"><strong>订单</strong>{count(orders.data?.total ?? 0)}</div>
      <Table<Order> rowKey="id" loading={orders.isLoading} dataSource={orders.data?.items ?? []}
        empty={emptyText(orders, '暂无关联订单')} pagination={pagination('orders', orders.data?.total ?? 0)} columns={[
          { title: '订单单号', render: (_: unknown, row: Order) => <Link to={`/orders/${row.id}`}>{row.order_no}</Link> },
          { title: '状态', dataIndex: 'status_label' },
          { title: '金额', className: 'cell-money', render: (_: unknown, row: Order) => formatMoney(toTwoDecimals(row.total_amount), 'CNY') },
        ]} />
    </div>}
    <Modal
      title="另建一张报价单"
      visible={confirmNewQuote}
      confirmLoading={quoteMutation.isPending}
      closable={!quoteMutation.isPending}
      maskClosable={false}
      onCancel={() => { if (!quoteMutation.isPending) setConfirmNewQuote(false) }}
      onOk={createNewQuote}
      okText="另建报价"
      cancelText="返回报价列表"
    >
      这笔商机已有 {quoteCount} 张报价。继续编辑或出新版，请返回列表打开原报价单。另建会生成新的报价单号。
    </Modal>
    <Modal
      width={520} title="记录本次需求的定制询价" visible={inquiryVisible} onCancel={() => setInquiryVisible(false)}
      confirmLoading={inquiryMutation.isPending} okText="保存" onOk={() => {
        if (!inquiryForm.title.trim()) { Toast.warning('需求标题必填'); return }
        if (inquiryForm.quantity.trim() && (!Number.isFinite(Number(inquiryForm.quantity)) || Number(inquiryForm.quantity) <= 0)) {
          Toast.warning('需求数量须大于 0'); return
        }
        inquiryMutation.mutate()
      }}>
      <div style={{ display: 'grid', gap: 12 }}>
        <div>关联商机：{title}（客户自动带入）</div>
        <div>
          <FormLabel required>需求标题</FormLabel>
          <Input value={inquiryForm.title} onChange={(value) => setInquiryForm({ ...inquiryForm, title: value })} />
        </div>
        <div>需求描述<TextArea value={inquiryForm.description} onChange={(value) => setInquiryForm({ ...inquiryForm, description: value })} placeholder="材料、尺寸、图纸要求等" /></div>
        <div>需求数量<Input value={inquiryForm.quantity} onChange={(value) => setInquiryForm({ ...inquiryForm, quantity: value })} /></div>
      </div>
    </Modal>
  </div>
}
