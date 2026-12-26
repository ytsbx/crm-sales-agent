import { formatBeijingDateTime } from '../../shared/beijing-time'
import { skuCodeLabel } from './skuCodeLabel'
import { QuickCell } from './SkuQuickEdit'
import { usePackingLinks } from './PackingLinks'
import SkuPhoto, { SkuSummary } from './SkuPhoto'
import { useEffect, useRef, useState } from 'react'
import { displayName } from '../../shared/display-name'
import { useNavigate } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Select, Table, Toast } from '@douyinfe/semi-ui'

import { emptyText } from '../../shared/hooks/emptyText'
import { listDictionaries, type DictionaryItemRow } from '../../shared/api/settings'
import { deleteSkuCodes, listSkuOverview, recordSkuInterest } from '../../shared/api/product'
import { formatUnitPrice } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { useAuthStore } from '../../shared/store/auth'
import type { SkuOverview, SkuWarehouseStock } from '../../shared/types'
import SkuStatusDot from './SkuStatusDot'
import SkuClassification from './SkuClassification'
import { usePermissions } from '../../shared/hooks/permissions'
import SkuSheetActions from './SkuSheetActions'
import type { SkuOverviewQuery } from '../../shared/api/product'
import './product-sku-overview.css'

const issueNames: Record<string,string> = {image:'缺产品图', sale_price:'缺基本售价', cost:'缺成本价', box:'缺箱规', inner:'缺内箱', outer:'缺外箱', qty:'缺装箱数', net:'缺净重', gross:'缺毛重', abnormal:'包装异常', stock:'库存不足'}
const UNCATEGORIZED_FILTER = '__uncategorized__'
const PAGE_SIZE_OPTIONS = [10, 20, 30, 50, 100]
const DEFAULT_PAGE_SIZE = 30
type SkuStatusFilter = 'active' | 'all' | 'standby' | 'jst_disabled' | 'local_disabled'

const categoryLabel = (rows: DictionaryItemRow[] | undefined, code?: string | null) =>
  code ? ((rows ?? []).find((row) => row.code === code)?.label ?? code) : ''

const categoryOptions = (rows?: DictionaryItemRow[]) => [
  ...(rows ?? []).filter((row) => row.enabled).map((row) => ({ value: row.code, label: row.label })),
  { value: UNCATEGORIZED_FILTER, label: '未分类' },
]

const issueStorageKey = (userId: number) => `crm-product-sku-issues:${userId}`

function readIssues(userId?: number) {
  if (!userId) return []
  try {
    const values: unknown = JSON.parse(localStorage.getItem(issueStorageKey(userId)) ?? '[]')
    return Array.isArray(values)
      ? values.filter((key): key is string => typeof key === 'string' && Object.hasOwn(issueNames, key))
      : []
  } catch {
    return []
  }
}

const pageSizeStorageKey = (userId?: number) => `crm-product-sku-page-size:${userId ?? 'anonymous'}`

const readStoredPageSize = (userId?: number) => {
  try {
    const value = Number(window.localStorage.getItem(pageSizeStorageKey(userId)))
    return PAGE_SIZE_OPTIONS.includes(value) ? value : DEFAULT_PAGE_SIZE
  } catch {
    return DEFAULT_PAGE_SIZE
  }
}

const storePageSize = (userId: number | undefined, size: number) => {
  try {
    window.localStorage.setItem(pageSizeStorageKey(userId), String(size))
  } catch {
    // 隐私模式/禁用 localStorage 时，只影响记忆，不影响本次分页。
  }
}

/** 聚水潭的尺寸存毫米，首页按厘米显示，和 SKU 编辑弹窗的口径一致。 */
const cmFromMm = (value: number | string | null | undefined) => {
  if (value === null || value === undefined || value === '') return null
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return null
  return Number((numeric / 10).toFixed(2))
}

const numberText = (value: number | string | null | undefined, digits = 3) => {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return '—'
  return numeric.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}

const boxText = (length: number | string | null | undefined,
  width: number | string | null | undefined,
  height: number | string | null | undefined) => {
  const values = [cmFromMm(length), cmFromMm(width), cmFromMm(height)]
  if (values.every((value) => value === null)) return '—'
  return values.map((value) => (value === null ? '?' : numberText(value, 2))).join(' × ')
}

const remainingLabel = (stock: SkuWarehouseStock) =>
  stock.qty == null ? '无记录' : stock.remaining_qty == null ? '待核实' : numberText(stock.remaining_qty)

export default function ProductSkuOverviewPanel({ active }: { active: boolean }) {
  const navigate = useNavigate()
  const manage = usePermissions().can('product:view')
  const [selected, setSelected] = useState<SkuOverview[]>([])
  const cache = useQueryClient()
  const [pending, setPending] = useState<SkuOverview[]>([])
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState('')
  const clearable = selected.filter(row => row.crm_code !== null)
  const confirmCodes = (rows: SkuOverview[]) => {
    setFailure('')
    setPending(rows)
  }
  const saveCodes = async () => {
    if (busy || !pending.length) return
    setBusy(true)
    setFailure('')
    try {
      await deleteSkuCodes(pending)
      Toast.success('已删除商品编码，商品资料已保留')
      setSelected([])
      setPending([])
      for (const key of ['sku-overview', 'product', 'product-skus', 'skus', 'product-bundles', 'product-bundle-catalog', 'skus-for-pricing', 'product-inventory']) {
        void cache.invalidateQueries({ queryKey: [key] })
      }
    } catch (error) {
      setFailure(error instanceof Error ? error.message : '操作结果未确认，请刷新页面核对')
    } finally {
      setBusy(false)
    }
  }
  const packingLinks = usePackingLinks()
  const [editing, setEditing] = useState<SkuOverview[]>([])

  const userId = useAuthStore((state) => state.user?.id)
  const searching = useRef(false)
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [categoryFilter, setCategoryFilter] = useState<string[]>([])
  const [stockState, setStockState] = useState<SkuOverviewQuery['stock_state']>()
  const [stockSku, setStockSku] = useState<SkuOverview>()
  const [savedIssues, setSavedIssues] = useState(() => ({ userId, values: readIssues(userId) }))
  if (savedIssues.userId !== userId) setSavedIssues({ userId, values: readIssues(userId) })
  const issue = savedIssues.values
  function setIssue(values: string[]) {
    setSavedIssues({ userId, values })
    if (!userId) return
    try {
      if (values.length) localStorage.setItem(issueStorageKey(userId), JSON.stringify(values))
      else localStorage.removeItem(issueStorageKey(userId))
    } catch {
      // 浏览器禁用存储时仍保留当前页面的选择。
    }
  }
  const [styleFilter, setStyleFilter] = useState<string[]>([])
  const [skuType, setSkuType] = useState<'all' | 'single' | 'bundle'>('all')
  const [statusFilter, setStatusFilter] = useState<SkuStatusFilter>('active')
  const [sort, setSort] = useState<'recommended' | 'series' | 'code' | 'newest'>('recommended')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(() => readStoredPageSize(userId))

  // 每个登录人一份分页习惯；切换账号时读自己的，读不到就回默认 30。
  useEffect(() => {
    setPageSize(readStoredPageSize(userId))
    setPage(1)
  }, [userId])

  // 与产品页签同一个 300ms 防抖：输入停下再查，回车立即查。
  useEffect(() => {
    const next = keywordInput.trim()
    if (next === keyword) return
    const timer = window.setTimeout(() => {
      setKeyword(next)
      setPage(1)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [keywordInput, keyword])

  const filters: SkuOverviewQuery = {
    keyword, stock_state: stockState, issue: issue.join(',') || undefined,
    product_category: categoryFilter.join(',') || undefined,
    style_category: styleFilter.join(',') || undefined,
    sku_type: skuType === 'all' ? undefined : skuType,
    status: statusFilter, sort,
  }
  useEffect(() => {
    setSelected([])
  }, [userId, keyword, stockState, issue, categoryFilter, styleFilter, skuType, statusFilter, sort])
  const query = useQuery({
    enabled: active,
    refetchInterval: 60000,
    queryKey: ['sku-overview', filters, page, pageSize],
    queryFn: () => listSkuOverview({...filters, page, page_size: pageSize}),
  })

  const interrupted = Object.values(query.data?.items[0]?.warehouses ?? {})
    .filter(w => w.warehouse_failed).map(w => w.name)
  const currentStock = query.data?.items.find(row => row.id === stockSku?.id)
  const detail = currentStock ?? stockSku
  const productCategoryQuery = useQuery({
    enabled: active,
    queryKey: ['dictionaries', 'product_category'],
    queryFn: () => listDictionaries('product_category', false),
  })
  const styleCategoryQuery = useQuery({
    enabled: active,
    queryKey: ['dictionaries', 'product_style_category'],
    queryFn: () => listDictionaries('product_style_category', false),
  })

  const hasFilter = Boolean(keyword || issue.length || categoryFilter.length || styleFilter.length || skuType !== 'all' || statusFilter !== 'active')
  // A broad search must not credit every row on the page.
  const onlyMatch = keyword && keywordInput.trim() === keyword && statusFilter === 'active'
    && query.data?.total === 1 ? query.data.items[0]?.id : undefined
  useEffect(() => {
    if (!onlyMatch || !searching.current) return
    const timer = window.setTimeout(() => {
      searching.current = false
      void recordSkuInterest(onlyMatch).catch(() => {})
    }, 700)
    return () => window.clearTimeout(timer)
  }, [onlyMatch, keyword])

  const openSku = (row: SkuOverview) => {
    if (row.status === 'active') void recordSkuInterest(row.id).catch(() => {})
    const route = row.sku_type === 'bundle'
      ? `/products/${row.product_id}?bundle=${row.id}`
      : `/products/${row.product_id}?sku=${encodeURIComponent(row.sku_code)}`
    void navigate(route)
  }

  const columns = [
    {
      title: 'SKU 名称',
      dataIndex: 'name',
      width: 300,
      render: (_: unknown, row: SkuOverview) => (
        <div className="product-cell">
          <SkuPhoto key={JSON.stringify([row.id, row.has_crm_cover, row.main_image_url, row.display_photo_id, row.source_image_url, row.product_image_url])} row={row} />
          <div style={{minWidth:0}}>
          <button type="button" onClick={() => openSku(row)} className="product-cell-name crm-text-action" title={displayName(row.name).trim() || skuCodeLabel(row)}>
            {displayName(row.name).trim() || skuCodeLabel(row)}
          </button>
          {row.specification && row.specification !== row.name && <span className="sku-spec" title={row.specification}>{row.specification}</span>}
          <div className="sku-issues">{row.packing_warnings?.some(Boolean) && <span>{row.packing_warnings.filter(Boolean).join('，')}</span>}
            {row.issues?.filter(k => Object.hasOwn(issueNames,k) && k !== 'abnormal' && (!['inner','outer','qty','gross','net'].includes(k) || issue.includes(k))).map(k => <span key={k}>{issueNames[k]}</span>)}</div>
          </div>
          {row.sku_type === 'bundle'  && <span className="sku-kind-tag">组合装</span>}
        </div>
      ),
    },
    {
      title: '商品编码',
      dataIndex: 'sku_code',
      width: 136,
      render: (value: string, row: SkuOverview) => {
        if (row.crm_code === null || !value) return <span className="sku-muted">未维护</span>
        const label = <span className="sku-code">{value}</span>
        return manage ? (
          <button type="button" className="sku-quick-value sku-code-action"
            aria-label={`删除编码 ${value}`} title="只删除编码，保留商品资料"
            onClick={event => { event.stopPropagation(); confirmCodes([row]) }}>
            {label}
          </button>
        ) : label
      },
    },
    {
      title: '基本售价',
      dataIndex: 'sale_price',
      width: 90,
      className: 'sku-money-cell',
      render: (value: number | null) => value === null || value === undefined
        ? <span className="sku-muted">未维护</span>
        : formatUnitPrice(value, 'CNY'),
    },
    {
      title: '成本价',
      dataIndex: 'factory_cost',
      width: 90,
      className: 'sku-money-cell',
      render: (value: number | null) => value === null || value === undefined
        ? <span className="sku-muted">未维护</span>
        : formatUnitPrice(value, 'CNY'),
    },
    {
      title: '剩余现货',
      dataIndex: 'warehouses',
      width: 200,
      render: (_: unknown, row: SkuOverview) => {
        const rows = Object.values(row.warehouses ?? {})
        const partial = rows.some(w => w.remaining_qty == null)
        const total = row.known_remaining_qty
        return (
          <button type="button" className="sku-stock sku-stock-link" title="剩余现货＝实际库存－订单占用，点击查看分仓详情"
            aria-label={`查看 ${skuCodeLabel(row)} 的库存详情`} onClick={() => setStockSku(row)}>
            <strong data-negative={Number(total) < 0}>
              {total == null ? (rows.some(w => w.qty != null) ? '待核实' : '无记录') : (partial ? '已知 ' : '') + numberText(total)}
            </strong>
            <span className="sku-stock-warehouses">
              {rows.map((warehouse, index) => (
                <span className="sku-stock-line" key={`${warehouse.name}-${index}`}>
                  <span className="sku-stock-name" title={warehouse.name}>{warehouse.name}</span>
                  <span className="sku-stock-qty" data-negative={Number(warehouse.remaining_qty) < 0}>{remainingLabel(warehouse)}{warehouse.sync_status === 'failed' && '（上次）'}</span>
                </span>
              ))}
            </span>
          </button>
        )
      },
    },
    {
      title: '单位',
      dataIndex: 'unit',
      width: 55,
      render: (value: string | null) => value?.trim() ?? '',
    },
    {
      title: '单件净重 (kg)',
      dataIndex: 'unit_net_weight',
      width: 116,
      className: 'sku-size-cell',
      render: (value: number | null, row: SkuOverview) => (
        <span className={value == null ? 'sku-muted' : ''} title={row.computed_net?"按单品净重和数量合计":"商品净重"}>{numberText(value)}{row.computed_net && <small> · 合计</small>}</span>
      ),
    },
    {
      title: '单件毛重 (kg)',
      dataIndex: 'unit_gross_weight',
      width: 116,
      className: 'sku-size-cell',
      render: (_: unknown, row: SkuOverview) =>
        <QuickCell links={packingLinks} row={row} group="unit_gross_weight">{numberText(row.unit_gross_weight)}</QuickCell>,
    },
    {
      title: '内箱箱规 (cm)',
      className: 'sku-size-cell',
      dataIndex: 'bulk_length',
      width: 158,
      render: (_: unknown, row: SkuOverview) =>
        <QuickCell links={packingLinks} group="bulk" row={row}>{boxText(row.bulk_length, row.bulk_width, row.bulk_height)}</QuickCell>,
    },
    {
      title: '外箱箱规 (cm)',
      className: 'sku-size-cell',
      dataIndex: 'carton_length',
      width: 158,
      render: (_: unknown, row: SkuOverview) => <QuickCell links={packingLinks} group="carton" row={row}>{boxText(row.carton_length, row.carton_width, row.carton_height)}</QuickCell>,
    },
    {
      title: '装箱数',
      dataIndex: 'carton_qty',
      width: 80,
      className: 'sku-size-cell',
      render: (value: number | null, row: SkuOverview) => <QuickCell links={packingLinks} group="carton_qty" row={row}>{numberText(value, 0)}</QuickCell>,
    },
    {
      title: '款号',
      dataIndex: 'jst_style_code',
      width: 90,
      render: (value: string | null) => value || '—',
    },
    {
      title: '分类',
      dataIndex: 'product_category_code',
      width: 130,
      render: (_: unknown, row: SkuOverview) => {
        const main = categoryLabel(productCategoryQuery.data, row.product_category_code)
        const sub = categoryLabel(styleCategoryQuery.data, row.style_category_code)
        const content = (
          <span className="product-category-cell">
            {main ? <span className="product-category-main">{main}</span>
              : <span className="product-category-main is-empty">大类待分类</span>}
            <span className="product-category-sub">{sub || "款式待分类"}</span>
          </span>
        )
        return manage ? (
          <button type="button" className="crm-text-action sku-category-edit"
            aria-label={`编辑 ${skuCodeLabel(row)} 分类`} title="编辑同款产品分类"
            onClick={event => { event.stopPropagation(); setEditing([row]) }}>
            {content}
          </button>
        ) : content
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 70,
      render: (_: unknown, row: SkuOverview) => <SkuStatusDot sku={row} />,
    },
  ].map(column => {
    const align = column.className === 'sku-money-cell' ? 'right' as const
      : ['name','sku_code','jst_style_code','product_category_code'].includes(column.dataIndex ?? '') ? 'left' as const : 'center' as const
    const className = [column.className, 'sku-align-' + align].filter(Boolean).join(' ')
    return {...column, align, className, onHeaderCell: () => ({className})}
  })

  return (
    <SectionCard>
      {interrupted.length > 0 && <div role="status" style={{padding: '10px 14px', marginBottom: 12, borderRadius: 8, background: 'var(--semi-color-warning-light-default)'}}>
        {interrupted.join('、')}本轮同步未完成。标有「上次」的仓库沿用旧数据，点击库存可查看更新时间。
      </div>}
      <div className="sku-overview-toolbar">
        <div className="product-search">
          <Input
            className="product-search-input"
            placeholder="搜索产品 / 款号 / 商品编码 / 颜色及规格"
            value={keywordInput}
            onChange={value => { searching.current = !!value.trim(); setKeywordInput(value) }}
            onEnterPress={() => {
              setKeyword(keywordInput.trim())
              setPage(1)
            }}
            showClear
          />
        </div>
        <Select
          multiple maxTagCount={1} value={categoryFilter}
          placeholder="全部产品大类"
          optionList={categoryOptions(productCategoryQuery.data)}
          onChange={(value) => {
            setCategoryFilter(Array.isArray(value) ? value.map(String) : [])
            setPage(1)
          }}
          style={{ width: 150 }}
          showClear
        />
        <Select
          multiple maxTagCount={1} value={styleFilter}
          placeholder="全部款式分类"
          optionList={categoryOptions(styleCategoryQuery.data)}
          onChange={(value) => {
            setStyleFilter(Array.isArray(value) ? value.map(String) : [])
            setPage(1)
          }}
          style={{ width: 150 }}
          showClear
        />
        <Select
          value={skuType === 'all' ? undefined : skuType}
          placeholder="全部类型"
          optionList={[
            { value: 'single', label: '单品' },
            { value: 'bundle', label: '组合装' },
          ]}
          onChange={(value) => {
            setSkuType((value as 'single' | 'bundle') || 'all')
            setPage(1)
          }}
          style={{ width: 130 }}
          showClear
        />
        <Select
          value={statusFilter}
          optionList={[
            { value: 'all', label: '全部状态' },
            { value: 'active', label: '启用 / 在售' },
            { value: 'standby', label: '备用' },
            { value: 'jst_disabled', label: '禁用' },
            { value: 'local_disabled', label: '停用' },
          ]}
          onChange={(value) => {
            setStatusFilter((value as SkuStatusFilter) || 'active')
            setPage(1)
          }}
          style={{ width: 130 }}
          showClear
        />
        <Select
          value={sort}
          optionList={[
            { value: 'recommended', label: '推荐排序' },
            { value: 'series', label: '按系列排序' },
            { value: 'code', label: '按编码排序' },
            { value: 'newest', label: '最新在前' },
          ]}
          onChange={(value) => {
            setSort((value as 'recommended' | 'series' | 'code' | 'newest') || 'recommended')
            setPage(1)
          }}
          style={{ width: 130 }}
        />
        <Select placeholder="实际库存" aria-label="实际库存" showClear value={stockState} style={{width: 156}}
          optionList={[
            {value:'positive', label:'任一仓实际库存为正'},
            {value:'zero', label:'任一仓实际库存为零'},
            {value:'negative', label:'任一仓实际库存为负'},
            {value:'missing', label:'任一仓无记录或未同步'},
          ]}
          onChange={value => {setStockState((value || undefined) as SkuOverviewQuery['stock_state']); setPage(1)}} />
        <Select placeholder="全部资料检查" multiple maxTagCount={1} value={issue} showClear style={{width:145}}
          optionList={Object.entries(issueNames).map(([value,label]) => ({value,label}))}
          onChange={v => {setIssue(Array.isArray(v) ? v.map(String) : []); setPage(1)}} />
        {manage && <Button disabled={!selected.length}
          onClick={() => setEditing(selected)}>批量分类{selected.length ? `（${selected.length}）` : ''}</Button>}
        {manage && clearable.length > 0 && <Button type="danger" theme="outline"
          onClick={() => confirmCodes(clearable)}>批量删除编码（{clearable.length}）</Button>}
        {manage && selected.length > 0 && <Button theme="borderless" onClick={() => setSelected([])}>清空选择</Button>}
        <SkuSheetActions filters={filters} />
        <span className="sku-overview-total">
          共 <strong>{query.isLoading ? '—' : (query.data?.total ?? 0).toLocaleString('zh-CN')}</strong> 个 SKU
        </span>
      </div>

      {/* 表体限高在视口内滚动：横向滚动条固定贴表格底部，一打开就看得见（2026-12-11） */}
      {/* 保存后商品可能已离开“缺内箱”列表，复核弹窗需独立于表格行。 */}
      {packingLinks.dialog()}
      {manage && editing.length > 0 && <SkuClassification rows={editing}
        categories={productCategoryQuery.data} styles={styleCategoryQuery.data}
        close={saved => {
          setEditing([])
          if (saved) { setSelected([]); setPage(1) }
        }} />}
      {detail && <Modal title="分仓库存" visible footer={null} width="min(620px, 94vw)" onCancel={() => setStockSku(undefined)}>
        <div className="stock-inspector">
          <SkuSummary item={{ ...detail, name: displayName(detail.name) }} />
          {(!currentStock || query.isError) && <div role="alert">列表已变化或刷新失败，下方为打开时的库存记录。</div>}
          {Object.values(detail.warehouses ?? {}).map(stock => {
            const failed = stock.sync_status === 'failed'
            return <section key={stock.name}>
              <header><strong>{stock.name}</strong>
                <span data-negative={failed}>{failed ? (stock.synced_at ? '本轮未更新，显示上次记录' : '尚未同步') : stock.synced_at ? '已同步' : '待同步'}</span>
              </header>
              <dl>
                <div><dt>剩余现货</dt><dd data-negative={Number(stock.remaining_qty) < 0}>{remainingLabel(stock)}</dd></div>
                <div><dt>实际库存</dt><dd data-negative={Number(stock.qty) < 0}>{stock.qty == null ? '无记录' : numberText(stock.qty)}</dd></div>
                <div><dt>订单占用</dt><dd>{numberText(stock.order_lock)}</dd></div>
                <div><dt>仓库待发</dt><dd>{numberText(stock.pick_lock)}</dd></div>
              </dl>
              <footer>
                <span>仓库更新　{stock.source_modified_at ? formatBeijingDateTime(stock.source_modified_at) : '未提供'}</span>
                <span>最近同步　{stock.synced_at ? formatBeijingDateTime(stock.synced_at) : '尚未同步'}</span>
              </footer>
            </section>
          })}
          <div className="sku-muted">剩余现货＝实际库存－订单占用。仓库待发不重复扣减。缺少订单占用时显示「待核实」，无记录不代表零库存。</div>
        </div>
      </Modal>}
      {pending.length > 0 && <Modal visible title={`删除 ${pending.length} 个商品编码？`}
        okText="确认删除编码" cancelText="取消" okType="danger"
        confirmLoading={busy} onOk={saveCodes} onCancel={() => { if (!busy) setPending([]) }}>
        <p style={{color: 'var(--semi-color-danger)', fontWeight: 600}}>删除后无法恢复。产品中心显示「未维护」，新报价、寄样和下单都不能再使用该编码。</p>
        <div style={{maxHeight: 240, overflowY: 'auto', margin: '16px 0'}}>
          {pending.map(row => <div key={row.id} style={{padding:'8px 0', borderBottom:'1px solid var(--semi-color-border)'}}>
            <SkuSummary compact item={{...row, code: row.sku_code,
              name: (row.name || '') + (row.status === 'active' && (row.jst_enabled ?? 1) === 1 ? '（在售）' : '')}} />
          </div>)}
        </div>
        <p>历史报价和订单仍显示原编码。商品资料、价格和库存保留，聚水潭不受影响。系统会记录本次操作。</p>
        {failure && <p role="alert" style={{color:'var(--semi-color-danger)'}}>{failure}</p>}
      </Modal>}
      <Table<SkuOverview>
        rowSelection={manage ? {
          selectedRowKeys: selected.map(r => r.id),
          onChange: keys => {
            const ids = new Set((keys ?? []).map(Number))
            const pageRows = query.data?.items ?? []
            const pageIds = new Set(pageRows.map(r => r.id))
            const next = [...selected.filter(r => !pageIds.has(r.id)), ...pageRows.filter(r => ids.has(r.id))]
            if (next.length > 200) { Toast.warning('一次最多选择 200 个 SKU'); return }
            setSelected(next)
          },
        } : undefined}
        className="sku-overview-table"
        columns={columns}
        dataSource={query.data?.items ?? []}
        loading={query.isLoading}
        rowKey="id"
        empty={emptyText(query, hasFilter ? '没有符合筛选条件的 SKU' : '暂无 SKU 资料')}
        scroll={{ x: manage ? 1903 : 1809, y: 'calc(100vh - 470px)' }}
        pagination={{
          currentPage: page,
          pageSize,
          total: query.data?.total ?? 0,
          showSizeChanger: true,
          pageSizeOpts: PAGE_SIZE_OPTIONS,
          onPageChange: (next: number) => setPage(next),
          onPageSizeChange: (size: number) => {
            setPageSize(size)
            setPage(1)
            storePageSize(userId, size)
          },
        }}
      />
    </SectionCard>
  )
}
