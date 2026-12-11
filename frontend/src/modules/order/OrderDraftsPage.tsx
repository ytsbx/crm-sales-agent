import { formatBeijingDateTime } from '../../shared/beijing-time'
import { orderDraftSourceLabel } from './order-draft-labels'
import { showDownloadResult } from '../../shared/download-feedback'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Banner, Button, DatePicker, Input, Modal, Popconfirm, Select, Table, Tabs, Tag, TextArea, Toast } from '@douyinfe/semi-ui'
import PageHeader from '../../shared/components/PageHeader'
import SectionCard from '../../shared/components/SectionCard'
import BlockedHint from '../../shared/components/BlockedHint'
import GuardedButton from '../../shared/components/GuardedButton'
import FormLabel from '../../shared/components/FormLabel'
import { formatMoney } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import { cancelOrderDraft, confirmOrderDraft, generateOrderDraftDocument, getOrderDraft, listJstShops, listOrderDrafts, updateOrderDraft, type OrderDraft, type OrderDraftLine } from '../../shared/api/order'
import { listQuotes } from '../../shared/api/quote'
import { getMetaConfig } from '../../shared/api/meta'
import { getCustomer } from '../../shared/api/customer'
import { downloadBizDoc, listBizDocs } from '../../shared/api/bizdoc'
import { formatQuantityText } from '../../shared/number-input'
import { ApiError } from '../../shared/api/client'

function draftForm(draft: OrderDraft) {
  return {
    currency: draft.currency,
    delivery_date: draft.delivery_date ?? '',
    payment_terms: draft.payment_terms ?? '',
    remark: draft.remark ?? '',
  }
}

function decimalIdentity(value: number | string | null) {
  if (value == null) return null
  const match = /^([+-]?)([0-9]*)(?:\.([0-9]*))?(?:e([+-]?[0-9]+))?$/i.exec(String(value).trim())
  if (!match) return value
  const [, sign, whole, fraction = '', exponent = '0'] = match
  if (!whole && !fraction) return value
  const digits = (whole + fraction).replace(/^0+/, '')
  if (!digits) return '0'
  const trimmed = digits.replace(/0+$/, '')
  const power = Number(exponent) - fraction.length + digits.length - trimmed.length
  return Number.isSafeInteger(power) ? `${sign === '-' ? '-' : ''}${trimmed}e${power}` : value
}

function compareDraftInput(latest: OrderDraft, form: ReturnType<typeof draftForm>, rows: OrderDraftLine[]) {
  const differences: { label: string; saved: string | number | null; local: string | number | null }[] = []
  function compare(label: string, saved: string | number | null, local: string | number | null, decimal = false) {
    if (decimal ? decimalIdentity(saved) !== decimalIdentity(local) : saved !== local) {
      differences.push({ label, saved, local })
    }
  }
  const savedForm = draftForm(latest)
  compare('币种', savedForm.currency, form.currency)
  compare('计划交期', savedForm.delivery_date, form.delivery_date)
  compare('付款条件', savedForm.payment_terms, form.payment_terms)
  compare('备注', savedForm.remark, form.remark)
  const savedRows = new Map(latest.items.map(row => [row.source_item_id, row]))
  for (const row of rows) {
    const saved = savedRows.get(row.source_item_id)
    if (!saved) continue
    savedRows.delete(row.source_item_id)
    compare(`${row.name} · 数量`, saved.quantity_exact ?? saved.quantity, row.quantity, true)
    compare(`${row.name} · 单价`, saved.unit_price_exact ?? saved.unit_price, row.unit_price, true)
    compare(`${row.name} · 规格`, saved.specification ?? '', row.specification ?? '')
    compare(`${row.name} · 备注`, saved.remark ?? '', row.remark ?? '')
  }
  const sameItems = savedRows.size === 0 && latest.items.length === rows.length
  return { sameItems, differences }
}

export default function OrderDraftsPage() {
  const { id } = useParams()
  const draftId = Number(id)
  const navigate = useNavigate()
  const client = useQueryClient()
  const { can } = usePermissions()
  const query = useQuery({ queryKey: ['order-draft', draftId], queryFn: () => getOrderDraft(draftId), enabled: !!id, refetchOnWindowFocus: false, refetchOnReconnect: false })
  /* 草稿本身只有 customer_id，没有客户名 —— 详情页标题只写「订单草稿」时，
     打开三个草稿页签根本分不清哪个是哪个客户（2026-11-20 截图）。
     单独补一次客户读取，只为了在标题里写出客户名。 */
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
  const [rows, setRows] = useState<OrderDraftLine[]>([])
  const [form, setForm] = useState({ currency: 'CNY', delivery_date: '', payment_terms: '', remark: '' })
  const [quoteSelection, setQuoteSelection] = useState<{ draftId: number; versionId: number }>()
  const [dirty, setDirty] = useState(false)
  const [saveConflict, setSaveConflict] = useState<OrderDraft>()
  const editingVersion = useRef<{ id: number; revision: number } | null>(null)
  /* 数量/单价是 decimal 原值，后端给的是 "3200.000"、"22.0000" 这种带尾零的字符串，
     直接塞进输入框，满屏都是没意义的小数位（2026-11-20 截图）。
     只清掉无意义的尾零，数值本身不变。 */
  const trimZeros = (v: string | number | null | undefined) => {
    if (v == null || v === '') return ''
    const s = String(v)
    return s.includes('.') ? s.replace(/\.0+$/, '').replace(/(\.\d*[1-9])0+$/, '$1') : s
  }
  const markDirty = setDirty
  const loadDraftInput = (draft: OrderDraft) => {
    editingVersion.current = { id: draft.id, revision: draft.revision }
    setRows(draft.items.map(i => ({ ...i, quantity: trimZeros(i.quantity_exact ?? i.quantity), unit_price: i.unit_price_exact == null && i.unit_price == null ? null : trimZeros(i.unit_price_exact ?? i.unit_price) })))
    setForm(draftForm(draft))
    setSaveConflict(undefined)
    markDirty(false)
  }
  useEffect(() => {
    if (query.data && editingVersion.current?.id !== query.data.id) loadDraftInput(query.data)
  }, [query.data])
  const quotes = useQuery({ queryKey: ['draft-confirmed-quotes', query.data?.customer_id, query.data?.opportunity_id],
    queryFn: async () => {
      const filter = { status: 'accepted', customer_id: query.data!.customer_id, opportunity_id: query.data!.opportunity_id ?? undefined, page_size: 100 }
      const first = await listQuotes({ ...filter, page: 1 })
      const all = [...first.items]
      for (let page = 2; all.length < first.total; page += 1) { const next = await listQuotes({ ...filter, page }); if (!next.items.length) break; all.push(...next.items) }
      return { ...first, items: all }
    },
    enabled: query.data?.status === 'draft' && can('quote:view') })
  const quoteOptions = (quotes.data?.items ?? []).filter(quote => quote.current_version_id != null)
  const selectedQuote = quoteSelection?.draftId === draftId
    ? quoteOptions.find(quote => quote.current_version_id === quoteSelection.versionId)
    : undefined
  const docs = useQuery({ queryKey: ['draft-documents', draftId], queryFn: () => listBizDocs({ order_draft_id: draftId }), enabled: !!id })
  const error = (e: Error) => Toast.error(e.message)
  const save = useMutation({
    mutationFn: async ({ id, revision }: { id: number; revision: number }) => {
      try {
        const draft = await updateOrderDraft(id, {
          revision, ...form, delivery_date: form.delivery_date || null,
          items: rows.map(i => ({ source_item_id: i.source_item_id, quantity: i.quantity,
            unit_price: i.unit_price, specification: i.specification, remark: i.remark })),
        })
        return { draft, conflict: false }
      } catch (error) {
        const status = error instanceof ApiError ? error.status : undefined
        if (status && status < 500 && status !== 409 && status !== 408) throw error
        const latest = await getOrderDraft(id).catch(() => undefined)
        if (!latest || (latest.revision === revision && latest.status === 'draft')) {
          throw new Error('暂未确认保存结果，你的输入已保留，请稍后再点保存核对。')
        }
        const { sameItems, differences } = compareDraftInput(latest, form, rows)
        return {
          draft: latest,
          conflict: latest.status !== 'draft' || latest.revision <= revision || !sameItems || differences.length > 0,
        }
      }
    },
    onSuccess: ({ draft, conflict }, { id }) => {
      if (conflict) {
        if (editingVersion.current?.id === id) setSaveConflict(draft)
        return
      }
      client.setQueryData(['order-draft', id], draft)
      if (editingVersion.current?.id !== id) return
      editingVersion.current = { id, revision: draft.revision }
      markDirty(false)
      Toast.success('草稿已保存')
    },
    onError: error,
  })
  // 确认即推聚水潭（2026-12-11 主人口径：聚水潭建成单，CRM 才算有单）。
  // 受 `order_push_on_confirm` 开关控制，默认关：关了就不露店铺、不传店铺、不置灰按钮。
  const metaQuery = useQuery({ queryKey: ['meta-config'], queryFn: getMetaConfig })
  const pushOnConfirm = metaQuery.data?.order_push_on_confirm ?? false
  const shopsQuery = useQuery({ queryKey: ['jst-shops'], queryFn: listJstShops, enabled: pushOnConfirm })
  const [jstShopId, setJstShopId] = useState<string | null>(null)
  const effectiveShop = jstShopId ?? shopsQuery.data?.last_shop?.shop_id ?? null
  const confirm = useMutation({
    mutationFn: ({ id, revision, versionId, shopId }: { id: number; revision: number; versionId: number; shopId: string | null }) =>
      confirmOrderDraft(id, revision, versionId, shopId),
    onSuccess: data => {
      void client.invalidateQueries({ queryKey: ['orders'] })
      void client.invalidateQueries({ queryKey: ['quote-version'] })
      void client.invalidateQueries({ queryKey: ['order-drafts'] })
      void client.invalidateQueries({ queryKey: ['order-draft', draftId] })
      navigate(`/orders/${data.order_id}`)
      Toast.success(`正式订单 ${data.order_no} 已建立`)
    },
  })
  const [cancelVisible, setCancelVisible] = useState(false)
  const [cancelReason, setCancelReason] = useState('')
  const cancel = useMutation({
    mutationFn: () => {
      const reason = cancelReason.trim()
      if (!reason) throw new Error('请填写作废原因')
      return cancelOrderDraft(draftId, reason)
    },
    onSuccess: (data) => {
      Toast.success('草稿已作废；明细、审计和已生成文件都保留')
      setCancelVisible(false)
      setCancelReason('')
      client.setQueryData(['order-draft', draftId], data)
      void client.invalidateQueries({ queryKey: ['order-drafts'] })
    },
    onError: error,
  })
  const generate = useMutation({
    mutationFn: () => generateOrderDraftDocument(draftId),
    onSuccess: () => Toast.success('草稿需求单已生成'),
    onError: error,
    onSettled: () => void docs.refetch(),
  })
  const busy = save.isPending || confirm.isPending || generate.isPending
  function patch(index: number, change: Partial<OrderDraftLine>) { if (Object.entries(change).every(([key, value]) => rows[index]?.[key as keyof OrderDraftLine] === value)) return; markDirty(true); setRows(old => old.map((row, i) => i === index ? { ...row, ...change } : row)) }
  if (!id) return <div className="page-container"><PageHeader title="订单准备" subtitle="提前准备资料，不进入生产、应收或成交统计" extra={<Link to="/orders">返回订单中心</Link>} />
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
          <Link to={`/order-drafts/${row.id}`}>{row.status === 'draft' ? '继续填写' : '查看'}</Link>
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
  const editable = draft.status === 'draft' && can('order:manage') && !busy
  const conflict = saveConflict?.id === draftId ? saveConflict : undefined
  const comparison = conflict ? compareDraftInput(conflict, form, rows) : undefined
  const quoteAmount = selectedQuote?.current_version_amount_exact ?? selectedQuote?.current_version_amount
  // 草稿如果是从某张报价建的，直接回到那张报价去点「客户接受」；
  // 从询价建的就先回询价转报价；只有手工草稿没有来源时才落到报价中心列表。
  // 报价链接不带 ?version：客户接受只对当前版本生效，带历史版本反而会落错版本。
  const sourceContext = draft.source_context
  const sourceQuoteLink = sourceContext.type === 'quote_version' && sourceContext.quote_id
    ? `/quotes/${sourceContext.quote_id}`
    : sourceContext.type === 'inquiry'
      ? `/inquiries?inquiry_id=${sourceContext.id}`
      : '/quotes'
  const sourceQuoteAction = sourceContext.type === 'quote_version' && sourceContext.quote_id
    ? '打开来源报价登记客户接受'
    : sourceContext.type === 'inquiry'
      ? '去来源询价转报价'
      : '去报价中心登记客户接受'
  const confirmationError = confirm.variables?.id === draftId ? confirm.error?.message : undefined
  const draftMismatch = confirmationError?.startsWith('草稿明细、币种或付款条件与客户确认报价不一致')
  const confirmBlocked = !can('order:manage')
    ? '需要订单管理权限才能正式下单。'
    : !can('quote:view')
      ? '需要报价查看权限才能选择下单依据。'
      : quotes.isError
        ? '请先重新读取报价。'
        : quotes.isPending
          ? '正在读取报价。'
          : quoteOptions.length === 0
            ? '还没有可用的已接受报价。'
            : dirty
              ? '请先在上方保存草稿。'
              : !selectedQuote
                ? '请先选择客户已确认的报价。'
                : busy && !confirm.isPending
                  ? '请等待当前操作完成。'
                  : ''
  return <div className="page-container"><PageHeader
    title={customerQuery.data?.name ? `订单准备 · ${customerQuery.data.name}` : '订单准备'}
    subtitle={`来源 ${draftSource}${draft.created_at ? ` · 创建于 ${formatBeijingDateTime(draft.created_at)}` : ''} · 第 ${draft.revision} 版 · 币种 ${draft.currency} · 草稿不代表客户已下单`}
    extra={<Link to="/order-drafts">返回订单准备</Link>}
  />
    <SectionCard id="order-draft-details" title="来源与本次明细">
      {rows.map((row, index) => <div key={row.id} style={{ borderTop: '1px solid var(--crm-border)', padding: '12px 0' }}>
        {/* 同一份报价里「中空板箱01-1」常按规格拆成两行，两条都写同名，
            上下两段看着像重复录入。加序号区分第几项。 */}
        <b>第 {index + 1} 项 · {row.name}</b>
        {row.source_snapshot.original_quantity != null && <p>原报价数量：{formatQuantityText(row.source_snapshot.original_quantity)}</p>}
        {/* 「本次数量：」「单价：」原来跟输入框平铺在一个 flex 行里：窄屏放不下时，
            标签会被压成「本/次/数/量」逐字换行（461px 实拍）。现在每组包一层
            nowrap 小盒子，整组往下掉，标签和输入框不会被拆开。 */}
        <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, whiteSpace: 'nowrap' }}>
            本次数量：<Input style={{ width: 130 }} aria-label="草稿数量" inputMode="decimal" value={String(row.quantity)} disabled={!editable} onChange={v => patch(index, { quantity: v })} />
          </span>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, whiteSpace: 'nowrap' }}>
            单价：<Input style={{ width: 130 }} aria-label="草稿单价" inputMode="decimal" value={String(row.unit_price ?? '')} placeholder="未核价" disabled={!editable} onChange={v => patch(index, { unit_price: v === '' ? null : v })} />
          </span>
        </div>
        {/* 只读时也是 TextArea，默认给的是多行大框：一行「1200×800×5mm」被塞进
            100px 高的空框里，空白比字还多（2026-11-20 截图）。autosize 按内容收高。 */}
        <p>本次规格</p><TextArea autosize={{ minRows: 1, maxRows: 4 }} value={row.specification ?? ''} disabled={!editable} onChange={v => patch(index, { specification: v })} />
        {(row.specification ?? '') !== (row.source_snapshot.specification ?? '') && <p>原规格：{row.source_snapshot.specification || '未记录'}</p>}
        <p>本次备注</p><TextArea autosize={{ minRows: 1, maxRows: 4 }} placeholder="没有就留空" value={row.remark ?? ''} disabled={!editable} onChange={v => patch(index, { remark: v })} />
      </div>)}
      <p>计划交期</p><DatePicker type="date" format="yyyy-MM-dd" showClear style={{ width: '100%' }} placeholder="选择计划交期" value={form.delivery_date ? new Date(form.delivery_date) : undefined} disabled={!editable} onChange={(_, v) => { markDirty(true); setForm({ ...form, delivery_date: (v as string) || '' }) }} />
      <p>付款条件</p><Input aria-label="付款条件" value={form.payment_terms} disabled={!editable} onChange={v => { markDirty(true); setForm({ ...form, payment_terms: v }) }} />
      <p>备注</p><TextArea value={form.remark} disabled={!editable} onChange={v => { markDirty(true); setForm({ ...form, remark: v }) }} />
      {/* 全页表单是灰的时候必须说清为什么（主人 2026-10-12：「点又点不了，又不给
          提示为什么点不了」）。这里只有一个判据 `editable`，三种原因分开写。 */}
      <BlockedHint blocked={[
        { ok: !busy, reason: '上一次操作还在进行中，稍等一下再改。' },
        { ok: draft.status === 'draft',
          reason: draft.status === 'cancelled'
            ? '这份草稿已作废，内容不能再改。'
            : '这份草稿已经转成正式订单，草稿内容不能再改。' },
        { ok: can('order:manage'), reason: '你的账号没有「订单管理」权限，只能查看；需要修改请让有权限的同事来改，或请管理员开通。' },
      ]} action="修改草稿和保存" />
      {conflict && comparison && (
        <Banner type="warning" fullMode={false} closeIcon={null} title="草稿已有更新">
          <p>你的输入已保留。请核对服务器第 {conflict.revision} 版。</p>
          {conflict.status !== 'draft' && <p>服务器上的草稿已结束编辑，请核对后查看最新状态。</p>}
          {!comparison.sameItems && <p>商品明细已变化，请先核对最新版。</p>}
          {comparison.differences.length > 0 && <ul>
            {comparison.differences.map(({ label, saved, local }, index) => (
              <li key={index}>{label}：服务器 {saved === '' || saved == null ? '空' : saved}，你的输入 {local === '' || local == null ? '空' : local}</li>
            ))}
          </ul>}
          {comparison.sameItems && conflict.status === 'draft' && (
            <Button size="small" onClick={() => {
              editingVersion.current = { id: draftId, revision: conflict.revision }
              client.setQueryData(['order-draft', draftId], conflict)
              setSaveConflict(undefined)
            }}>核对完毕，保留我的输入</Button>
          )}
          <Popconfirm title="使用服务器版本？" content="当前未保存的输入将被替换。" onConfirm={() => {
            client.setQueryData(['order-draft', draftId], conflict)
            loadDraftInput(conflict)
          }}>
            <Button size="small" theme="borderless">使用服务器版本</Button>
          </Popconfirm>
        </Banner>
      )}
      {draft.status === 'draft' && can('order:manage') && <GuardedButton
          style={{ marginTop: 12 }}
          loading={save.isPending}
          disabled={!editable || !dirty || Boolean(conflict)}
          blockedReasons={conflict ? ['请先核对服务器版本。'] : !editable || !dirty ? ['草稿没有改动，不需要保存。'] : []}
          action="保存草稿"
          onClick={() => {
            if (editingVersion.current?.id === draftId) save.mutate(editingVersion.current)
          }}
        >
          保存草稿
        </GuardedButton>}
      {draft.status === 'draft' && can('order:manage') && (
        <Button
          type="danger"
          theme="borderless"
          style={{ marginTop: 12, marginLeft: 12 }}
          onClick={() => { setCancelReason(''); setCancelVisible(true) }}
        >
          作废草稿
        </Button>
      )}
      {draft.status === 'cancelled' && (
        <Banner
          type="warning"
          fullMode={false}
          closeIcon={null}
          title="草稿已作废"
          description={`${draft.cancel?.reason ?? ''}（作废后不能修改或转正式订单；明细、审计和已生成文件保留）`}
        />
      )}
    </SectionCard>
    <SectionCard title="确认正式下单" className="order-draft-confirm" accent="var(--crm-primary)">
      {draft.status === 'cancelled' ? (
        <p className="workflow-guide">这张草稿已作废，不能转正式订单。需要下单请重新打开表单新建一张草稿。</p>
      ) : draft.order_id ? (
        <Link to={`/orders/${draft.order_id}`}>查看正式订单</Link>
      ) : (
        <div className="order-draft-confirm-body">
          <p className="workflow-guide">
            选择同一客户、同一商机中客户已接受的报价。草稿的全部明细、价格和付款条件须与选定版本一致。
          </p>
          <div className="order-draft-quote-picker">
            <FormLabel required>下单依据</FormLabel>
            <Select
              aria-label="下单依据"
              placeholder="选择客户已确认报价"
              style={{ width: '100%' }}
              value={selectedQuote?.current_version_id ?? undefined}
              disabled={busy || !can('order:manage') || !can('quote:view') || quotes.isError || quoteOptions.length === 0}
              loading={quotes.isFetching}
              optionList={quoteOptions.map(quote => ({
                value: quote.current_version_id!,
                label: [quote.quote_no, quote.current_version_no ? `V${quote.current_version_no}` : null].filter(Boolean).join(' · '),
              }))}
              onChange={value => {
                setQuoteSelection({ draftId, versionId: Number(value) })
                confirm.reset()
              }}
            />
          </div>
          {pushOnConfirm && (
            <div className="order-draft-quote-picker">
              <FormLabel required>目标店铺</FormLabel>
              <Select
                aria-label="目标聚水潭店铺"
                placeholder={shopsQuery.isLoading ? '店铺列表加载中…' : '选择聚水潭店铺（默认带出上次用的）'}
                style={{ width: '100%' }}
                value={effectiveShop ?? undefined}
                disabled={busy || !can('order:manage') || shopsQuery.isLoading}
                loading={shopsQuery.isFetching}
                optionList={(shopsQuery.data?.items ?? []).map(shop => ({
                  value: shop.shop_id,
                  label: `${shop.shop_name}（${shop.shop_id}）`,
                }))}
                onChange={value => setJstShopId(String(value))}
              />
            </div>
          )}
          {selectedQuote && (
            <div className="order-draft-quote-summary">
              {quoteAmount != null && <span>报价金额 <strong>{formatMoney(quoteAmount, 'CNY')}</strong></span>}
              <Link to={`/quotes/${selectedQuote.id}?version=${selectedQuote.current_version_id}`}>查看选定报价明细</Link>
            </div>
          )}
          {quotes.isError && (
            <Banner type="danger" fullMode={false} closeIcon={null} description={quotes.error.message}>
              <Button size="small" onClick={() => void quotes.refetch()}>重新读取报价</Button>
            </Banner>
          )}
          {confirmationError && (
            <Banner
              type="danger"
              fullMode={false}
              closeIcon={null}
              title="下单未完成"
              description={draftMismatch
                ? '草稿与客户确认报价不一致。填错了就按报价改正草稿并保存。如果客户改了约定，请先更新报价并重新取得客户确认。'
                : confirmationError}
            >
              {draftMismatch && (
                <Button
                  size="small"
                  theme="borderless"
                  onClick={() => document.getElementById('order-draft-details')?.scrollIntoView({ block: 'start' })}
                >
                  回到草稿明细
                </Button>
              )}
            </Banner>
          )}
          <p className="workflow-guide">
            下单后会打开正式订单。系统先生成一条全款应收，可到订单的「应收计划」核对或拆分。
          </p>
          {confirmBlocked ? (
            <>
              <GuardedButton theme="outline" disabled action="正式下单" blockedReasons={[confirmBlocked]}>
                确认正式下单
              </GuardedButton>
              {can('quote:view') && !quotes.isPending && !quotes.isError && quoteOptions.length === 0 && (
                <p className="workflow-guide">
                  还没有可用的已接受报价，<Link className="crm-text-action" to={sourceQuoteLink}>{sourceQuoteAction}</Link>后回来下单。
                </p>
              )}
            </>
          ) : (
            <Popconfirm
              title="确认正式下单？"
              content={pushOnConfirm
                ? '确认后当场推送聚水潭：聚水潭建成单，CRM 才算有单，单号就是聚水潭单号。请先核对明细、付款条件和计划交期。'
                : '确认后会生成正式订单并进入履约。请先核对明细、付款条件和计划交期。'}
              onConfirm={() => {
                if (selectedQuote?.current_version_id && (!pushOnConfirm || effectiveShop)) {
                  confirm.mutate({
                    id: draftId, revision: draft.revision, versionId: selectedQuote.current_version_id,
                    shopId: pushOnConfirm ? effectiveShop : null,
                  })
                }
              }}
            >
              <Button type="primary" theme="outline" loading={confirm.isPending} disabled={pushOnConfirm && !effectiveShop}>确认正式下单</Button>
            </Popconfirm>
          )}
        </div>
      )}
    </SectionCard>
    <SectionCard title="草稿需求单" style={{ marginTop: 16 }}><p>生成文件会保存当时的草稿和差异；以后修改不会覆盖旧文件。</p>
      {can('order:manage') && draft.status === 'draft' && <GuardedButton
          disabled={busy || dirty}
          blockedReasons={dirty ? ['草稿有新改动：请先点上面那张卡里的「保存草稿」，再生成需求单。'] : []}
          action="生成草稿需求单"
          loading={generate.isPending}
          onClick={() => generate.mutate()}
        >
          生成草稿需求单
        </GuardedButton>}
      {(docs.data ?? []).map(doc => <p key={doc.id}>{doc.doc_no} V{doc.version} · <button type="button" className="crm-text-action" onClick={() => void showDownloadResult(downloadBizDoc(doc))}>下载 PDF</button></p>)}
    </SectionCard>

    <Modal
      title="作废这张草稿？"
      visible={cancelVisible}
      onCancel={() => { if (!cancel.isPending) setCancelVisible(false) }}
      onOk={() => cancel.mutate()}
      confirmLoading={cancel.isPending}
      okText="确认作废"
      cancelText="取消"
      okButtonProps={{ disabled: !cancelReason.trim(), type: 'danger' }}
      width={460}
    >
      <div style={{ display: 'grid', gap: 10 }}>
        <div style={{ fontSize: 12, color: 'var(--crm-text-3)', lineHeight: 1.7 }}>
          作废后不能修改、不能转正式订单；草稿明细、审计记录和已生成的需求单都会保留。
        </div>
        <div>
          <div style={{ marginBottom: 4 }}>作废原因（必填）</div>
          <TextArea
            aria-label="作废原因"
            rows={3}
            placeholder="例如：客户取消 / 建错了 / 已重新建草稿"
            value={cancelReason}
            onChange={setCancelReason}
            disabled={cancel.isPending}
          />
        </div>
      </div>
    </Modal>
  </div>
}
