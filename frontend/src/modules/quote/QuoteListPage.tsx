import RecordSearchSelect from '../../shared/components/RecordSearchSelect'
import { listCustomInquiries, type CustomInquiryRow } from '../../shared/api/inquiry'
import QuoteOrderButton from './QuoteOrderButton'
import SandboxOrderButton from './SandboxOrderButton'
import './quote-new.css'
import './quote-list.css'
import { formatBeijingDate } from '../../shared/beijing-time'
import QuoteItemPrices, { LinePreview } from './QuoteItemPrices'
import InquiryQuoteDialog from "./InquiryQuoteDialog"
import { useEffect, useState } from 'react'
import PageHeader from '../../shared/components/PageHeader'
import { formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Button, Input, Modal, Select, Table, Tabs, Toast } from '@douyinfe/semi-ui'

import { getCustomer, listCustomers } from '../../shared/api/customer'
import { useAuthStore } from '../../shared/store/auth'
import { listSkusForPricing } from '../../shared/api/pricing'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { quoteSkuLabel } from '../../shared/sku-label'
import { archiveQuotes, batchDeleteQuotes, deleteArchivedQuotes, deleteQuote, createQuote, listQuotes, type Quote } from '../../shared/api/quote'
import { usePermissions } from '../../shared/hooks/permissions'
import type { TagTone } from '../../shared/types'
import { optionMatcher, optionsWithCodeOnDuplicate } from '../../shared/components/optionMatch'
import StatusDot from '../../shared/components/StatusDot'
import UserSearchSelect from '../../shared/components/UserSearchSelect'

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
const blankLine = () => ({ custom:false, alternatePrice:undefined as string|undefined, inquiry:undefined as number|undefined, cost:'', sku: undefined as number | undefined, qty: '1', price: undefined as string | undefined })

const QUOTE_TABS = [
  { itemKey: 'active', tab: '报价中' },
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

export default function QuoteListPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const inquiryId = Number(searchParams.get("inquiry_id"))
  const requestedCustomer = Number(searchParams.get('customer_id'))
  const customerFromLink = Number.isSafeInteger(requestedCustomer) && requestedCustomer > 0 ? requestedCustomer : undefined
  const queryClient = useQueryClient()
  const { can, isAdmin } = usePermissions()
  const userId = useAuthStore(state => state.user?.id)
  const [lines, setLines] = useState([blankLine()])
  const [action, setAction] = useState<{kind: '归档' | '恢复' | '删除'; ids: number[]; label: string; skipped?: number}>()
  const [reason, setReason] = useState('')
  const [other, setOther] = useState('')
  const canViewCustomers = can('customer:view')

  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [status, setStatus] = useState<string | undefined>()
  const [listScope, setListScope] = useState<'active' | 'history'>('active')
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
  const [selectedCustomer, setSelectedCustomer] = useState<{ label: string; value: number } | null>(null)
  const [quoteOwnerId, setQuoteOwnerId] = useState<number | undefined>(undefined)
  const [customerSearch, setCustomerSearch] = useState('')
  const [customerKeyword, setCustomerKeyword] = useState('')

  const [distributionPricing, setDistributionPricing] = useState(false)
  const [validUntil, setValidUntil] = useState('')

  const query = useQuery({
    queryKey: ['quotes', { keyword, status, page, pageSize, scope: listScope }],
    refetchInterval: query => query.state.data?.items.some(row =>
      row.submitted_jst_order_id && row.order_progress !== '已出库' && row.order_progress !== '订单已取消'
    ) ? 60000 : false,
    queryFn: () => listQuotes({
      keyword,
      status: listScope === 'active' ? status : undefined,
      scope: listScope,
      page,
      page_size: pageSize,
    }),
  })
  useEffect(() => {
    const timer = setTimeout(() => setCustomerKeyword(customerSearch.trim()), 250)
    return () => clearTimeout(timer)
  }, [customerSearch])
  const customersQuery = useInfiniteQuery({
    queryKey: ['customers-for-quote', customerKeyword],
    initialPageParam: 1,
    queryFn: ({ pageParam }) => listCustomers({
      keyword: customerKeyword, page: pageParam, page_size: 20,
    }),
    getNextPageParam: (last, pages) =>
      last.items.length > 0 && pages.length * 20 < last.total ? pages.length + 1 : undefined,
    enabled: createVisible && canViewCustomers,
  })
  const initialCustomerQuery = useQuery({
    queryKey: ['customer', customerFromLink],
    queryFn: () => getCustomer(customerFromLink!),
    enabled: Boolean(customerFromLink) && createVisible && canViewCustomers,
  })
  const initialCustomer = initialCustomerQuery.data
  const quoteCustomer = selectedCustomer ?? (initialCustomer ? { label: initialCustomer.name, value: initialCustomer.id } : null)

  const skus = useQuery({queryKey: ['skus-for-pricing'], queryFn: listSkusForPricing, enabled: createVisible && can('quote:manage')})
  const options = (skus.data ?? []).map(sku => ({value: sku.id, label: <ProductChoice src={sku.source_image_url} references={sku.reference_images}>{quoteSkuLabel(sku)}</ProductChoice>}))
  const closeCreate = () => {
    setLines([blankLine()])
    setQuoteOwnerId(undefined)
    setDistributionPricing(false)
    setValidUntil('')
    setCreateVisible(false)
    setSelectedCustomer(null)
    if (customerFromLink) setSearchParams({}, { replace: true })
  }

  const customerOptions = optionsWithCodeOnDuplicate(
    customersQuery.data?.pages.flatMap((result) => result.items) ?? [],
    (item) => item.name,
    (item) => item.id,
  )
  if (quoteCustomer && !customerOptions.some(({ value }) => value === quoteCustomer.value)) {
    customerOptions.push(quoteCustomer)
  }

  const createMutation = useMutation({
    mutationFn: (customerId: number) =>
      createQuote({
        customer_id: customerId,
        owner_id: quoteOwnerId,
        stock_lines: lines.map(line => line.custom
          ? {inquiry_id:line.inquiry!, quantity:line.qty.trim(), quoted_price:line.price!.trim(), unit_cost:line.cost.trim()}
          : ({sku_id: line.sku!, quantity: line.qty.trim(), quoted_price: line.price?.trim() || undefined})),
        distribution_pricing: distributionPricing,
        valid_until: validUntil || undefined,
      }),
    onSuccess: (data) => {
      // 缺少已维护售价的需求行不会自动写入报价；服务端会在 warnings 中提示人工定价。
      Toast.success('报价已创建')
      for (const warning of data.warnings ?? []) {
        Toast.warning({ content: warning, duration: 6 })
      }
      // §8.14 复审：主数据未确认的提醒由后端放在**另一个字段** `master_warnings`
      // 里（内容形如「ZX-6040 的「规格、单位」主数据尚未确认」）。原来前端只读
      // `warnings`，这条提示等于没接上 —— 用户看不到缺什么，直到发送被拒。
      for (const warning of data.master_warnings ?? []) {
        Toast.warning({ content: warning, duration: 8 })
      }
      closeCreate()
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      navigate(`/quotes/${data.quote_id}`)
    },
    onError: (error: Error) => {
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
      Toast.error(error.message)
    },
  })

  const selectionKey = JSON.stringify([userId, listScope, page, pageSize, keyword, status])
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
    { title: '预估运费', width: 120, render: (row: Quote) => row.estimated_freight?.length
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
        <div style={{ display: 'grid', gap: 2, justifyItems: 'center' }}>
          <StatusDot label={value} tone={(STATUS_TONE[record.status] ?? 'grey') as TagTone} />
          {record.approval_status === 'pending' && record.status !== 'pending_approval' && (
            <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>审批中</span>
          )}
        </div>
      ),
    },
    {
      title: '订单进度', width: 146,
      render: (_: unknown, row: Quote) => {
        const id = row.submitted_jst_order_id
        const label = row.order_progress ?? (row.distribution_pricing ? '仅分销核价' : row.status === 'accepted' ? '待下单' : null)
        return label ? <div style={{ display: 'grid', justifyItems: 'center', gap: 2 }}>
          <span>{label}</span>
          {id && (can('order:view') ? <Link to={`/orders/jst/${id}`}>{id}</Link> : <span>{id}</span>)}
        </div> : null
      },
    },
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
        {listScope === 'active' && !row.distribution_pricing && row.status === 'accepted' && row.current_version_id && !row.submitted_jst_order_id && row.order_progress !== '已关联订单' &&
          <QuoteOrderButton label={row.order_progress === '订单已取消' ? '重新下单' : row.order_progress ? '回查原单' : '下单'} quoteNo={row.quote_no} customerName={row.customer_name} customerId={row.customer_id} customerAddress={row.customer_address} quoteId={row.id} versionId={row.current_version_id} />}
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
        subtitle="查看报价进度，或选择客户新建报价"
      />

      <SectionCard>
        <Tabs
          type="line"
          activeKey={listScope}
          onChange={(key) => {
            setListScope(key as 'active' | 'history')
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
          {can('quote:manage') && (
            <Button type="primary"
              theme="outline"
              onClick={() => {
                setSelectedCustomer(null)
                setQuoteOwnerId(undefined)
                setCustomerSearch('')
                setCustomerKeyword('')
                setCreateVisible(true)
              }}
            >
              新建报价
            </Button>
          )}
          {can('quote:manage') && (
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
        ) : '恢复到「报价中」，原报价状态保持不变。'}
      </Modal>}
      <Modal
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M6 3h9l4 4v14H6z" />
                <path d="M14 3v5h5" />
                <path d="M9 13h6M9 17h4" />
              </svg>
            </span>
            <div>
              新建报价
              <div className="modal-subtitle">选客户和商品 → 创建报价 → 核对费用并确认报价</div>
            </div>
          </div>
        }
        width="min(860px, 96vw)"
        bodyStyle={{maxHeight:"70vh", overflowY:"auto"}}
        visible={createVisible}
        onCancel={() => { if (!createMutation.isPending) closeCreate() }}
        onOk={() => {
          if (createMutation.isPending) return
          if (!quoteCustomer) {
            Toast.warning('请选择客户')
            return
          }
          if (distributionPricing && lines.some(line => !(Number(line.price) > 0))) {
            Toast.warning('请逐款填写含基础运费的分销单价')
            return
          }
          if (lines.some(l => l.custom && (!l.inquiry || !l.cost.trim() || !(Number(l.cost)>=0) || !(Number(l.price)>0)))) {
            Toast.warning('请选择已审批的定制需求，填写出厂单价和报价单价')
            return
          }
          if (lines.some(l => (!l.custom && !l.sku) || !(Number(l.qty) > 0) || (l.price?.trim() && !(Number(l.price) > 0)))) {
            Toast.warning('请选择商品，数量和已填写的单价须大于零')
            return
          }
          createMutation.mutate(quoteCustomer.value)
        }}
        confirmLoading={createMutation.isPending}
        okButtonProps={{ disabled: !canViewCustomers || !quoteCustomer }}
        okText="创建报价"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">报价类型</div>
            <div className="quote-mode" role="radiogroup" aria-label="报价类型">
              {[false,true].map(isDistribution=><label key={String(isDistribution)}>
                <input type="radio" name="pricing-mode" checked={distributionPricing===isDistribution}
                  onChange={()=>{
                    if (isDistribution && lines.some(line=>line.custom)) {
                      Toast.warning('分销报价需按商品编码核价，请先移除定制明细或改选现货')
                      return
                    }
                    setLines(prev=>prev.map(l=>({...l,price:l.alternatePrice,alternatePrice:l.price})))
                    setDistributionPricing(isDistribution)
                  }}/>
                <span><strong>{isDistribution?'分销报价':'普通报价'}</strong>
                  <small>{isDistribution?'含基础运费，仅核价，不可从 CRM 下单':'现货和定制可混合，客户接受后可下单'}</small>
                </span>
              </label>)}
            </div>
            <div className="form-card-grid is-single">
              <div className="full">
                <div className="form-field-label">客户</div>
                {canViewCustomers ? <Select
          placeholder="按客户名称搜索"
          value={quoteCustomer?.value}
          onChange={(value) => {
            if (value !== quoteCustomer?.value) setLines(prev=>prev.map(l=>l.custom?{...blankLine(), custom:true}:l))
            setSelectedCustomer(customerOptions.find((option) => option.value === value) ?? null)
          }}
          optionList={customerOptions}
          filter
          remote
          onSearch={setCustomerSearch}
          loading={customersQuery.isFetching}
          outerBottomSlot={customersQuery.isError ? (
            <Button theme="borderless" onClick={() => {
              if (customersQuery.isFetchNextPageError) void customersQuery.fetchNextPage()
              else void customersQuery.refetch()
            }}>加载失败，点击重试</Button>
          ) : customersQuery.hasNextPage ? (
            <Button theme="borderless" loading={customersQuery.isFetchingNextPage} onClick={() => {
              if (!customersQuery.isFetching && customerSearch.trim() === customerKeyword) {
                void customersQuery.fetchNextPage()
              }
            }}>加载更多客户</Button>
          ) : undefined}
          style={{ width: '100%' }}
                /> : <p className="workflow-guide">当前账号没有查看客户的权限</p>}
              </div>
              <div className="full">
                <div className="form-field-label">负责人</div>
                <UserSearchSelect
                  queryScope="quote-owner"
                  enabled={createVisible}
                  placeholder="默认自己，可搜索同事"
                  value={quoteOwnerId}
                  onChange={(value) => setQuoteOwnerId(value)}
                  style={{ width: '100%' }}
                />
              </div>
              <label className="full">
                <div className="form-field-label">有效期至（选填）</div>
                <Input type="date" aria-label="报价有效期至" value={validUntil} onChange={setValidUntil} />
              </label>

            </div>
          </section>
          <section className="form-card">
            <div className="form-card-title">商品明细</div>
            <p className="workflow-guide">{distributionPricing ? '每款填一件代发的含运单价。偏远地区另收的运费不填在这里。' : '现货选商品后自动查价，定制选已审批的需求。报价单价是给客户的价格，运费另计。'}</p>
            {lines.map((line, i) => {
              const patch = (values: Partial<typeof line>) => setLines(prev => prev.map((item, n) => n === i ? {...item,...values} : item))
              return <div key={i} className="quote-new-item">
                {!distributionPricing && <div className="quote-row-mode">
                  <span>明细 {i+1}</span>
                  {['现货','定制'].map((name,n)=><button type="button" key={name} aria-pressed={line.custom===!!n}
                    onClick={()=>{if(line.custom!==!!n) patch({...blankLine(),qty:line.qty,custom:!!n})}}>{name}</button>)}
                </div>}
                <div className={line.custom ? "quote-new-line is-custom" : "quote-new-line is-stock"}>
                {line.custom ? <>
                  <div>定制需求
                    <RecordSearchSelect<CustomInquiryRow> key={quoteCustomer?.value}
                      scope={'quote-inquiry-'+quoteCustomer?.value} enabled={!!quoteCustomer} disabled={!quoteCustomer}
                      placeholder={quoteCustomer?'搜索已审批的需求标题或编号':'请先选择客户'}
                      value={line.inquiry} list={input=>listCustomInquiries({...input,customer_id:quoteCustomer!.value})}
                      labelOf={item=>(item.inquiry_no || item.id)+' · '+item.title}
                      accept={row=>row.oa_price_approved===true && !row.linked_quotes?.length && !row.is_superseded && row.status!=='archived'}
                      onChange={item=>patch({inquiry:item?.id,cost:item?.extra?.factory_price??'',price:undefined})}
                      style={{width:'100%'}}/>
                  </div>
                  <label>数量<Input value={line.qty} onChange={qty=>patch({qty})}/></label>
                  <label>报价单价（元）<Input value={line.price??''} onChange={price=>patch({price})}/></label>
                  <label>出厂单价（元/件）<Input placeholder="按核价结果填写" value={line.cost} onChange={cost=>patch({cost})}/></label>
                  <div className="quote-cost-guide">
                    {!line.inquiry ? '请先选择该客户已审批的定制需求。没有可选需求时，请先到「定制需求」完成询价审批。'
                      : '出厂单价是内部成本，不含税和运费。请按 OA 核价结果核对或填写。'}
                  </div>
                  <LinePreview quantity={line.qty} price={line.price ?? ''} cost={can('price:manage') ? line.cost : undefined}/>
                </> : <>
                <div style={{minWidth:0}}>商品
                  <Select style={{width:'100%'}} aria-label={'商品'+(i+1)} placeholder="搜索商品名称或编码" filter={optionMatcher}
                    optionList={options} loading={skus.isFetching} value={line.sku} onChange={v => patch({sku:Number(v), price:undefined, alternatePrice:undefined})}/>
                </div>
                <label style={{minWidth:0}}>数量<Input value={line.qty} onChange={qty => patch({qty})}/></label>
                <QuoteItemPrices preview distributionPricing={distributionPricing} sku={skus.data?.find(s => s.id === line.sku)} customerId={quoteCustomer?.value}
                  quantity={line.qty} value={line.price} onChange={price => patch({price})}/>
                </>}
                <Button className="quote-new-remove" type="danger" theme="borderless" disabled={lines.length === 1} onClick={() => setLines(lines.filter((_, n) => n !== i))}>移除</Button>
                </div>
              </div>
            })}
            {skus.isError && <Button onClick={() => void skus.refetch()}>商品加载失败，重试</Button>}
            <Button disabled={lines.length >= 100} onClick={() => setLines([...lines,blankLine()])}>＋ 添加商品</Button>
            <p className="quote-cost-guide">{distributionPricing
              ? '创建后核对含运单价并确认报价，客户接受后用于分销核价。'
              : '创建后核对运费和其他费用，再确认报价。如需审批，通过后再发给客户。客户接受后可下单。'}</p>
          </section>
        </div>
      </Modal>
    </div>
  )
}
