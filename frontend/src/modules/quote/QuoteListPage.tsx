import { useEffect, useState } from 'react'
import PageHeader from '../../shared/components/PageHeader'
import { formatMoney } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Button, Input, Modal, Select, Table, Tabs, Toast } from '@douyinfe/semi-ui'

import { getCustomer, listCustomers } from '../../shared/api/customer'
import { createQuote, listQuotes, type Quote } from '../../shared/api/quote'
import { usePermissions } from '../../shared/hooks/permissions'
import type { TagTone } from '../../shared/types'
import { optionsWithCodeOnDuplicate } from '../../shared/components/optionMatch'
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

/** 「报价中」不提供客户拒绝选项；客户拒绝只在「客户已拒绝」标签出现。 */
const ACTIVE_STATUS_OPTIONS = STATUS_OPTIONS.filter(({ value }) => value !== 'declined')

const QUOTE_TABS = [
  { itemKey: 'active', tab: '报价中' },
  { itemKey: 'history', tab: '客户已拒绝' },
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
  const requestedCustomer = Number(searchParams.get('customer_id'))
  const customerFromLink = Number.isSafeInteger(requestedCustomer) && requestedCustomer > 0 ? requestedCustomer : undefined
  const queryClient = useQueryClient()
  const { can } = usePermissions()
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

  /* 1024 宽时内容区约 704px，七列固定宽度合计 825px，「有效期 / 负责人」
     两列被裁到卡片外（2026-11-18）。窄屏切紧凑档：列宽收紧，负责人并进
     客户/商机的第二行小字，七列变六列 —— 不出现横向滚动条。 */
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const query = useQuery({
    queryKey: ['quotes', { keyword, status, page, pageSize, scope: listScope }],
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

  const closeCreate = () => {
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
      }),
    onSuccess: (data) => {
      // 缺少已维护售价的需求行不会自动写入报价；服务端会在 warnings 中提示人工定价。
      Toast.success('报价草稿已建立')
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

  const columns = [

    {
      // 版本号并到单号下面一行小字：V1/V2 单独占一整列（100px 放两个字）太奢侈，
      // 而看单子又必须知道是第几版 —— 和单号放一起最省地方
      title: '报价单号',
      dataIndex: 'quote_no',
      width: compact ? 124 : 145,
      render: (text: string, record: Quote) => (
        <div>
          <Link to={`/quotes/${record.id}`} style={{ color: 'var(--crm-primary)' }}>
            {text}
          </Link>
          <div style={{ marginTop: 2, fontSize: 12, color: 'var(--crm-text-3)' }}>
            {record.current_version_no ? `第 ${record.current_version_no} 版` : '无版本'}
          </div>
        </div>
      ),
    },
    {
      // 商机名同理：并到客户名下面做小字，省掉一整个自适应列
      title: '客户',
      dataIndex: 'customer_name',
      width: compact ? 168 : 175,
      render: (v: string | null, record: Quote) => (
        <div style={{ minWidth: 0 }}>
          <div className="cell-strong" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={v ?? '-'}>
            {v ?? '-'}
          </div>
          {(record.opportunity_title || compact) && <div
            title={[record.opportunity_title, compact ? `负责人 ${record.owner_name ?? '-'}` : null].filter(Boolean).join(' · ')}
            style={{
              marginTop: 2,
              fontSize: 12,
              color: 'var(--crm-text-3)',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
            }}
          >
            {[record.opportunity_title, compact ? `负责人 ${record.owner_name ?? '-'}` : null].filter(Boolean).join(' · ')}
          </div>}
        </div>
      ),
    },
    {
      title: '报价总额',
      dataIndex: 'current_version_amount',
      /* 窄屏 640 下这一列被压到 90 出头，"¥135,000.00" 会被省略号吞掉
         尾巴（金额被截断比文字截断更糟：读者无法判断量级）。加宽并禁掉省略。 */
      width: compact ? 124 : 115,
      ellipsis: false,
      /* 金额右对齐：位数不同的报价左对齐时右边界参差，
         ¥100.00 和 ¥34,343.00 摆一起读不出量级（与回款中心一致）。 */
      align: 'right' as const,
      className: 'cell-right',
      render: (v: number | null, record: Quote) => (
        <span style={{ whiteSpace: 'nowrap', fontSize: compact ? 12 : undefined }}>
          {formatMoney(record.current_version_amount_exact ?? v, record.currency)}
        </span>
      ),
    },
    {
      title: '报价状态',
      dataIndex: 'status_label',
      width: compact ? 92 : 112,
      render: (value: string, record: Quote) => (
        <div style={{ display: 'grid', gap: 2, justifyItems: 'center' }}>
          <StatusDot label={value} tone={(STATUS_TONE[record.status] ?? 'grey') as TagTone} />
          {record.approval_status === 'pending' && record.status !== 'pending_approval' && (
            <span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>审批中</span>
          )}
        </div>
      ),
    },
    /* 窄屏（640）不放有效期：五列挤在 590px 里，日期只露出「20」两个字符，
       还不如不给 —— 报价单号、客户、金额、状态四个才是列表里要扫的东西。 */
    ...(compact
      ? []
      : [{
          title: '有效期',
          dataIndex: 'valid_until',
          width: 105,
          render: (v: string | null) => v ?? '-',
        }]),
    ...(compact
      ? []
      : [{ title: '负责人', dataIndex: 'owner_name', width: 90, render: (v: string | null) => v ?? '-' }]),
  ]

  return (
    <div className="page-container">
      <PageHeader
        title="报价中心"
        subtitle="查看报价进度，或选择客户新建报价。"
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
              optionList={ACTIVE_STATUS_OPTIONS}
              style={{ width: 150 }}
              showClear
            />
          )}
          {listScope === 'history' && (
            <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>
              这里只放客户拒绝的报价，可查不可删
            </span>
          )}
          <Button
            type="primary"
            theme="outline"
            onClick={() => {
            setKeyword(keywordInput.trim())
            setPage(1)
            }}
          >
            查询
          </Button>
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
              新建现货报价
            </Button>
          )}
          {can('quote:manage') && (
            <Button theme="outline" onClick={() => navigate('/inquiries?new=1')}>登记定制需求</Button>
          )}
        </div>

        <Table<Quote>
          /* 固定列宽：不设的话表格按内容撑宽，商机那行小字会把客户列顶到 220px，
             「审批 / 有效期」被挤出卡片（1024 宽）。 */
          tableLayout="fixed"
          className="quotes-table"
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          size="middle"
          empty={emptyText(query, listScope === 'history' ? '还没有客户拒绝的报价' : '还没有报价单')}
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
              <div className="modal-subtitle">选择客户，建立报价草稿</div>
            </div>
          </div>
        }
        // 不写 width 时 Semi 用 448（比全站小表单还窄 72）
        width={560}
        visible={createVisible}
        onCancel={() => { if (!createMutation.isPending) closeCreate() }}
        onOk={() => {
          if (createMutation.isPending) return
          if (!quoteCustomer) {
            Toast.warning('请选择客户')
            return
          }
          createMutation.mutate(quoteCustomer.value)
        }}
        confirmLoading={createMutation.isPending}
        okButtonProps={{ disabled: !canViewCustomers || !quoteCustomer }}
        okText="新建报价"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">报价信息</div>
            <div className="form-card-grid is-single">
              <div className="full">
                <div className="form-field-label">客户</div>
                {canViewCustomers ? <Select
          placeholder="按客户名称搜索"
          value={quoteCustomer?.value}
          onChange={(value) => setSelectedCustomer(customerOptions.find((option) => option.value === value) ?? null)}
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
                /> : <p className="workflow-guide">当前账号没有查看客户的权限。</p>}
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
              {canViewCustomers && !quoteCustomer && (
                <div className="full">
                  <p className="workflow-guide" style={{ margin: 0 }}>
                    请选择客户后新建报价。
                  </p>
                </div>
              )}
            </div>
          </section>
        </div>
      </Modal>
    </div>
  )
}
