import { OrderNumber } from '../../shared/components/OrderNumber'
import CreateQuoteDialog from './CreateQuoteDialog'
import QuoteOrderButton from './QuoteOrderButton'
import { quoteOrderMode } from '../../shared/quote-todo'
import SandboxOrderButton from './SandboxOrderButton'
import './quote-new.css'
import './quote-list.css'
import { formatBeijingDate } from '../../shared/beijing-time'
import InquiryQuoteDialog from "./InquiryQuoteDialog"
import { useEffect, useState } from 'react'
import PageHeader from '../../shared/components/PageHeader'
import { formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Button, Input, Modal, Select, Table, Tabs, Toast } from '@douyinfe/semi-ui'

import { useAuthStore } from '../../shared/store/auth'
import { archiveQuotes, batchDeleteQuotes, deleteArchivedQuotes, deleteQuote, listQuotes, type Quote } from '../../shared/api/quote'
import { usePermissions } from '../../shared/hooks/permissions'
import type { TagTone } from '../../shared/types'
import StatusDot from '../../shared/components/StatusDot'

const STATUS_OPTIONS = [
  { value: 'draft', label: '草稿' },
  { value: 'pending_approval', label: '待审批' },
  { value: 'approved', label: '已通过' },
  { value: 'sent', label: '已发送' },
  { value: 'accepted', label: '已接受' },
  { value: 'declined', label: '客户拒绝' },
  { value: 'approval_rejected', label: '审批未通过' },
  { value: 'voided', label: '已作废' },
]

const reasons = ['客户觉得价格高', '客户长期未回复', '客户暂无下单需求', '客户选择其他供应商', '其他']

const QUOTE_TABS = [
  { itemKey: 'ordinary', tab: '线下报价' },
  { itemKey: 'distribution', tab: '分销报价' },
  { itemKey: 'history', tab: '已归档报价' },
]

const STATUS_TONE: Record<string, TagTone> = {
  draft: 'grey',
  pending_approval: 'orange',
  approved: 'blue',
  sent: 'cyan',
  accepted: 'green',
  declined: 'red',
  approval_rejected: 'red',
  voided: 'grey',
}

function needsOrderFreight(row: Quote) {
  return !!row.order_freight_reason && !row.submitted_jst_order_id &&
    (!row.order_progress || row.order_progress === '订单已取消') &&
    quoteOrderMode(row.status, row.approval_status, row.distribution_pricing) === 'ready'
}

export default function QuoteListPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const inquiryId = Number(searchParams.get("inquiry_id"))
  const requestedCustomer = Number(searchParams.get('customer_id'))
  const customerFromLink = Number.isSafeInteger(requestedCustomer) && requestedCustomer > 0 ? requestedCustomer : undefined
  const queryClient = useQueryClient()
  const { can, isAdmin } = usePermissions()
  const userId = useAuthStore(state => state.user?.id)
  const [action, setAction] = useState<{kind: '归档' | '恢复' | '删除'; ids: number[]; label: string; skipped?: number}>()
  const [reason, setReason] = useState('')
  const [other, setOther] = useState('')
  const canViewCustomers = can('customer:view')

  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [status, setStatus] = useState<string | undefined>()
  const requestedTab = searchParams.get('tab')
  const tab = requestedTab === 'distribution' || requestedTab === 'history' ? requestedTab : 'ordinary'
  const listScope = tab === 'history' ? 'history' : 'active'
  const [archiveType, setArchiveType] = useState<'ordinary' | 'distribution' | undefined>()
  const quoteType = tab === 'history' ? archiveType : tab
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  /* 2026-12-08 主人："报价中心的模糊搜索做了吧" —— 后端一直是 ilike %kw% 模糊匹配，
     但前端过去只认回车/点「查询」，打字时列表纹丝不动，看起来像没做搜索。
     改成输入即搜（300ms 防抖），回车和「查询」按钮保留，行为不变。 */
  useEffect(() => {
    const timer = setTimeout(() => {
      setKeyword(keywordInput.trim())
      setPage(1)   // 关键词变了就回第一页，否则会停在第 N 页看到一屏空白
    }, 300)
    return () => clearTimeout(timer)
  }, [keywordInput])
  const [createVisible, setCreateVisible] = useState(Boolean(customerFromLink) && can('quote:manage'))
  const query = useQuery({
    queryKey: ['quotes', { keyword, status, page, pageSize, quoteType, scope: listScope }],
    refetchInterval: query => query.state.data?.items.some(row =>
      row.submitted_jst_order_id && row.order_progress !== '已出库' && row.order_progress !== '订单已取消'
    ) ? 60000 : false,
    queryFn: () => listQuotes({
      keyword,
      status: listScope === 'active' ? status : undefined,
      scope: listScope,
      quote_type: quoteType,
      page,
      page_size: pageSize,
    }),
  })

  const selectionKey = JSON.stringify([userId, listScope, quoteType, page, pageSize, keyword, status])
  const [selection, setSelection] = useState<{key: string; ids: number[]}>()
  const select = (ids: number[]) => setSelection({key: selectionKey, ids})
  const selected = selection?.key === selectionKey
    ? selection.ids.filter(id => query.data?.items.some(row => row.id === id)) : []
  const deletableIds = (query.data?.items ?? [])
    .filter(row => selected.includes(row.id) && row.deletable)
    .map(row => row.id)
  const archiveReason = reason === '其他' ? other.trim() : reason
  const resetAction = () => { setAction(undefined); setReason(''); setOther('') }
  const change = useMutation({
    mutationFn: async () => {
      if (!action) return
      if (action.kind === '删除') {
        if (listScope === 'history') await deleteArchivedQuotes(action.ids)
        else if (action.ids.length === 1) await deleteQuote(action.ids[0])
        else await batchDeleteQuotes(action.ids)
      } else await archiveQuotes(action.ids, action.kind === '恢复', action.kind === '归档' ? archiveReason : undefined)
    },
    onSuccess: async () => {
      Toast.success('已' + action?.kind)
      if (action && action.ids.length === query.data?.items.length && page > 1) setPage(page - 1)
      select([])
      resetAction()
      await queryClient.invalidateQueries({queryKey: ['quotes']})
    },
    onError: (err: Error) => {
      Toast.error(err.message)
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
    },
  })
  const archiveAction = listScope === 'active' ? '归档' : '恢复'
  const cell = (value?: string | null) => (
    <div title={value || undefined} style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
      {value || ''}
    </div>
  )
  const fields = [
    { title: tab === 'distribution' ? '预估运费' : '运费', width: 120, render: (row: Quote) => row.estimated_freight?.length
      ? row.estimated_freight.map(({amount, payer}, index) => (
        <div key={index} className="quote-list-freight">
          {amount != null && <strong>{formatMoney(amount, 'CNY')}</strong>}
          <small className="quote-list-muted">
            {payer === 'company' ? '公司承担' : payer === 'customer' ? '客户承担' : '待确认'}
          </small>
        </div>
      )) : null },
    { title: '负责人', width: 124, render: (row: Quote) => cell(row.owner_name) },
    { title: '有效期至', width: 116, render: (row: Quote) => cell(row.valid_until) },
    { title: '创建日期', width: 116, render: (row: Quote) => cell(formatBeijingDate(row.created_at)) },
  ]
  const columns = [
    {
      title: '报价单号', dataIndex: 'quote_no', width: 194,
      onCell: () => ({ className: 'quote-list-link-cell' }),
      render: (text: string, record: Quote) => (
        <div className="quote-list-reference">
          <Link to={`/quotes/${record.id}`}>{text}</Link>
          {record.current_version_no != null && (
            <span className="quote-list-version" title={`第 ${record.current_version_no} 版`}>V{record.current_version_no}</span>
          )}
        </div>
      ),
    },
    ...(tab === 'history' ? [{ title: '报价类型', width: 110,
      render: (_: unknown, row: Quote) => row.distribution_pricing ? '分销报价' : '线下报价' }] : []),
    {
      title: '客户名称', dataIndex: 'customer_name', width: 204,
      onCell: () => ({ className: 'quote-list-link-cell' }),
      render: (name: string | null, row: Quote) => {
        if (!name) return null
        return canViewCustomers && row.customer_id
          ? <Link className="quote-list-wrap quote-list-customer" title={name} to={`/customers/${row.customer_id}`}>{name}</Link>
          : <span className="quote-list-wrap quote-list-customer" title={name}>{name}</span>
      },
    },
    {
      title: '产品及数量', width: 224,
      render: (_: unknown, row: Quote) => {
        const [first, ...remaining] = row.product_summary ?? []
        if (!first) return null
        return (
          <div className="quote-list-products" title={row.product_summary?.join('\n')}>
            <span className="quote-list-wrap">{first}</span>
            {remaining.length > 0 && (
              <small className="quote-list-muted">另有 {remaining.length} 项</small>
            )}
          </div>
        )
      },
    },
    {
      title: '报价总额', dataIndex: 'current_version_amount', width: 142,
      align: 'right' as const, className: 'cell-right',
      render: (v: number | null, record: Quote) => (
        <strong style={{ whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>
          {formatMoney(record.current_version_amount_exact ?? v, record.currency)}
        </strong>
      ),
    },
    {
      title: '报价状态',
      dataIndex: 'status_label',
      width: 104,
      render: (value: string, record: Quote) => (
        <div style={{ display: 'grid', gap: 2, justifyItems: 'start' }}>
          <StatusDot label={value} tone={(STATUS_TONE[record.status] ?? 'grey') as TagTone} />
          {record.approval_status === 'pending' && record.status !== 'pending_approval' && (
            <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>审批中</span>
          )}
        </div>
      ),
    },
    ...(tab === 'distribution' ? [] : [{
      title: '订单进度', width: 146,
      render: (_: unknown, row: Quote) => {
        const id = row.submitted_jst_order_id
        const label = needsOrderFreight(row) && !row.order_progress ? '待补运费' : row.order_progress ?? (row.distribution_pricing ? '仅分销核价' : quoteOrderMode(row.status, row.approval_status) === 'ready' ? '待下单' : null)
        return label ? <div style={{ display: 'grid', justifyItems: 'start', gap: 2 }}>
          <span>{label}</span>
          {id && <OrderNumber id={id} linked={can('order:view')} />}
        </div> : null
      },
    }]),
    ...fields.map(field => ({
      title: field.title, width: field.width,
      align: 'center' as const,
      render: (_: unknown, row: Quote) => field.render(row),
    })),
    ...(listScope === 'history' ? [{title: '归档原因', width: 180, render: (_: unknown, row: Quote) => cell(row.archive_reason)}] : []),
    ...(can('quote:manage') ? [{title: '操作', width: 136, fixed: 'right' as const, render: (_: unknown, row: Quote) => (
      <>
        {(listScope === 'active' ? row.deletable : isAdmin) &&
          <Button size="small" theme="borderless" type="danger" disabled={!row.deletable}
            title={row.deletable ? undefined : '有未取消或待核实的订单，暂不能删除'}
            onClick={() => setAction({kind:'删除', ids:[row.id], label:row.quote_no})}>删除</Button>}
        {listScope === 'active' && !row.distribution_pricing && quoteOrderMode(row.status, row.approval_status) === 'ready' && row.current_version_id && !row.submitted_jst_order_id && row.order_progress !== '已关联订单' && (
          needsOrderFreight(row)
            ? <Link to={`/quotes/${row.id}?focus=freight`}>{row.status === 'accepted' ? '查看报价' : '填写运费'}</Link>
            : <QuoteOrderButton label={row.order_progress === '订单已取消' ? '重新下单' : row.order_progress ? '回查原单' : '下单'} quoteNo={row.quote_no} customerName={row.customer_name} customerId={row.customer_id} customerAddress={row.customer_address} quoteId={row.id} versionId={row.current_version_id} />)}
        <Button size="small" theme="borderless" onClick={() => setAction({kind:archiveAction, ids:[row.id], label:row.quote_no})}>{archiveAction}</Button>
      </>
    )}] : []),
  ]

  return (
    <div className="page-container">
      {can("quote:manage") && Number.isSafeInteger(inquiryId) && inquiryId > 0 && (
        <InquiryQuoteDialog key={inquiryId} id={inquiryId} close={() => setSearchParams(prev => {
          prev.delete("inquiry_id")
          return prev
        }, { replace: true })} />
      )}
      <PageHeader
        title="报价中心"
        subtitle={tab === 'distribution' ? '正式分销报价从分销客户档案发起；历史成交价按商品和单价去重，也列在客户档案的分销报价里' : tab === 'history' ? '按报价类型查找已归档的报价单' : '价格超出权限须先审批，下单前请填好运费'}
      />

      <SectionCard>
        <Tabs
          type="line"
          activeKey={tab}
          onChange={(key) => {
            const next = new URLSearchParams(searchParams)
            if (key === 'ordinary') next.delete('tab')
            else next.set('tab', key)
            setSearchParams(next, { replace: true })
            setSelection(undefined)
            setArchiveType(undefined)
            setStatus(undefined)
            setPage(1)
          }}
          tabList={QUOTE_TABS}
        />

        <div className="toolbar" style={{ marginTop: 16 }}>
          <Input
            placeholder="搜索报价单号或客户名"
            value={keywordInput}
            onChange={setKeywordInput}
            onEnterPress={() => {
              setKeyword(keywordInput.trim())
              setPage(1)
            }}
            style={{ width: 220 }}
            showClear
          />
          {tab === 'history' && <Select placeholder="全部报价类型" showClear value={archiveType}
            style={{ width: 150 }} optionList={[
              { value: 'ordinary', label: '线下报价' }, { value: 'distribution', label: '分销报价' },
            ]} onChange={value => {
              setArchiveType(value === 'ordinary' || value === 'distribution' ? value : undefined)
              setSelection(undefined)
              setPage(1)
            }} />}
          {listScope === 'active' && (
            <Select
              placeholder="报价状态"
              value={status}
              onChange={(value) => {
                setStatus(value as string | undefined)
                setPage(1)
              }}
              optionList={STATUS_OPTIONS}
              style={{ width: 150 }}
              showClear
            />
          )}
          {isAdmin && listScope === 'active' && query.data?.items.some(row => row.sandbox_order_enabled) &&
            <SandboxOrderButton rows={query.data.items.filter(row => selected.includes(row.id))} />}
          {selected.length > 0 && <Button theme="light" onClick={() => setAction({kind:archiveAction, ids:selected, label:selected.length + ' 份报价'})}>
            批量{archiveAction}（{selected.length}）
          </Button>}
          {(listScope === 'active' || isAdmin) && selected.length > 0 && can('quote:manage') && (
            <Button type="danger" theme="outline" disabled={!deletableIds.length}
              title={deletableIds.length ? undefined : listScope === 'history' ? '有未取消或待核实的订单' : '所选报价中没有可删除的草稿'}
              onClick={() => setAction({
                kind: '删除',
                ids: deletableIds,
                label: listScope === 'history' ? `${deletableIds.length} 份已归档报价` : `${deletableIds.length} 份报价草稿`,
                skipped: selected.length - deletableIds.length,
              })}>
              批量删除（{deletableIds.length}）
            </Button>
          )}
          <div style={{ flex: 1 }} />
          {tab === 'distribution' && canViewCustomers && can('quote:manage') &&
            <Button theme="solid" type="primary" onClick={() => navigate('/customers?tab=distribution')}>查看分销客户报价与历史成交价</Button>}
          {tab === 'ordinary' && can('quote:manage') && (
            <Button type="primary"
              theme="outline"
              onClick={() => setCreateVisible(true)}
            >
              新建报价
            </Button>
          )}
          {tab === 'ordinary' && can('quote:manage') && (
            <Button theme="outline" onClick={() => navigate('/inquiries?new=1')}>登记定制需求</Button>
          )}
        </div>

        <Table<Quote>
          scroll={{x: columns.reduce((sum, col) => sum + col.width, can('quote:manage') ? 48 : 0)}}
          tableLayout="fixed"
          className="quotes-table"
          rowSelection={can('quote:manage') ? {selectedRowKeys: selected, onChange: keys => select((keys ?? []).map(Number))} : undefined}
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          size="middle"
          empty={emptyText(query, listScope === 'history' ? '暂无已归档报价' : '暂无报价单')}
          pagination={{
            currentPage: page,
            pageSize,
            total: query.data?.total ?? 0,
            showSizeChanger: true,
            onPageChange: (next: number) => setPage(next),
            onPageSizeChange: (size: number) => {
              setPageSize(size)
              setPage(1)
            },
          }}
        />
      </SectionCard>

      {action && <Modal visible title={action.kind + ' · ' + action.label} width={440}
        onCancel={() => { if (!change.isPending) resetAction() }} confirmLoading={change.isPending}
        okText={'确认' + action.kind} okButtonProps={{type:action.kind === '删除' ? 'danger' : 'primary', disabled:action.kind === '归档' && !archiveReason}}
        onOk={() => change.mutate()}>
        {action.kind === '归档' ? <div style={{display:'grid', gap:12}}>
          <Select aria-label="归档原因" placeholder="请选择归档原因" optionList={reasons.map(value => ({value,label:value}))}
            value={reason || undefined} onChange={v => setReason(String(v))}/>
          {reason === '其他' && <Input placeholder="填写其他原因" maxLength={300} value={other} onChange={setOther}/>}
        </div> : action.kind === '删除' ? (
          <div>
             {listScope === 'history' ? <>
              <div>确认删除以下已归档报价？删除后无法恢复，历史订单和报价记录保留供追溯。</div>
              <div style={{marginTop: 12, maxHeight: 150, overflow: 'auto'}}>
                {query.data?.items.filter(row => action.ids.includes(row.id)).map(row => <div key={row.id}>{row.quote_no} · {row.customer_name}</div>)}
              </div>
            </> : <div>确认删除 {action.ids.length} 份报价草稿？历史记录将保留</div>}
            {Boolean(action.skipped) && <div>其余 {action.skipped} 份报价将保留</div>}
          </div>
        ) : '按原类型恢复到线下报价或分销报价，原报价状态保持不变。'}
      </Modal>}
      {createVisible && <CreateQuoteDialog customerFromLink={customerFromLink} onClose={() => {
        setCreateVisible(false)
        if (customerFromLink) setSearchParams({}, { replace: true })
      }} />}
    </div>
  )
}
