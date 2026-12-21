import { useEffect, useState } from 'react'
import { displayName } from '../../shared/display-name'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Select, Table, Toast } from '@douyinfe/semi-ui'

import { emptyText } from '../../shared/hooks/emptyText'
import { listDictionaries, type DictionaryItemRow } from '../../shared/api/settings'
import { listSkuOverview } from '../../shared/api/product'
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

const issueNames: Record<string,string> = {image:'缺产品图', cost:'缺成本价', box:'缺箱规', stock:'库存不足'}
const PENDING_FILTER = '__pending__'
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

const stockSummary = (warehouses?: Record<string, SkuWarehouseStock>) => {
  const rows = Object.values(warehouses ?? {}).filter((row) => row.qty !== null && row.qty !== undefined)
  if (!rows.length) return { total: null, rows: [] as SkuWarehouseStock[] }
  const total = rows.reduce((sum, row) => sum + Number(row.qty), 0)
  return { total, rows }
}

function ProductThumb({ src }: { src?: string | null }) {
  return (
    <span className="product-thumb" aria-hidden>
      <svg className="product-thumb-placeholder" viewBox="0 0 24 24" fill="none"
        stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 8l-9-5-9 5 9 5 9-5z" />
        <path d="M3 8v8l9 5 9-5V8" />
        <path d="M12 13v8" />
      </svg>
      {src && (
        <img
          src={src}
          alt=""
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={(event) => { event.currentTarget.style.display = 'none' }}
        />
      )}
    </span>
  )
}

export default function ProductSkuOverviewPanel() {
  const navigate = useNavigate()
  const manage = usePermissions().can('product:view')
  const [selected, setSelected] = useState<SkuOverview[]>([])
  const [editing, setEditing] = useState<SkuOverview[]>([])

  const userId = useAuthStore((state) => state.user?.id)
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [categoryFilter, setCategoryFilter] = useState<string[]>([])
  const [issue,setIssue] = useState<string[]>([])
  const [styleFilter, setStyleFilter] = useState<string[]>([])
  const [skuType, setSkuType] = useState<'all' | 'single' | 'bundle'>('all')
  const [statusFilter, setStatusFilter] = useState<SkuStatusFilter>('active')
  const [sort, setSort] = useState<'series' | 'code' | 'newest'>('series')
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
    keyword, issue: issue.join(',') || undefined,
    product_category: categoryFilter.join(',') || undefined,
    style_category: styleFilter.join(',') || undefined,
    sku_type: skuType === 'all' ? undefined : skuType,
    status: statusFilter, sort,
  }
  useEffect(() => {
    setSelected([])
  }, [userId, keyword, issue, categoryFilter, styleFilter, skuType, statusFilter, sort])
  const query = useQuery({
    queryKey: ['sku-overview', filters, page, pageSize],
    queryFn: () => listSkuOverview({...filters, page, page_size: pageSize}),
  })

  const productCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_category'],
    queryFn: () => listDictionaries('product_category', false),
  })
  const styleCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_style_category'],
    queryFn: () => listDictionaries('product_style_category', false),
  })

  const hasFilter = Boolean(issue.length || categoryFilter.length || styleFilter.length || skuType !== 'all' || statusFilter !== 'active')
  const openSku = (row: SkuOverview) => {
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
          <ProductThumb src={row.source_image_url || row.product_image_url} />
          <div style={{minWidth:0}}>
          <span className="product-cell-name" title={displayName(row.name).trim() || row.sku_code}>
            {displayName(row.name).trim() || row.sku_code}
          </span>
          {row.specification && row.specification !== row.name && <span className="sku-spec" title={row.specification}>{row.specification}</span>}
          <div className="sku-issues">{row.issues?.map(k => <span key={k}>{issueNames[k]}</span>)}</div>
          </div>
          {row.sku_type === 'bundle'  && <span className="sku-kind-tag">组合装</span>}
        </div>
      ),
    },
    {
      title: '商品编码',
      dataIndex: 'sku_code',
      width: 135,
      render: (value: string) => <span className="sku-code">{value}</span>,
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
      title: '库存',
      dataIndex: 'warehouses',
      width: 200,
      render: (_: unknown, row: SkuOverview) => {
        const stock = stockSummary(row.warehouses)
        if (stock.total === null) return <span className="sku-muted">无记录</span>
        return (
          <span className="sku-stock">
            <strong>{numberText(stock.total, 3)}</strong>
            <span className="sku-stock-warehouses">
              {stock.rows.map((warehouse, index) => (
                <span className="sku-stock-line" key={`${warehouse.name}-${index}`}>
                  <span className="sku-stock-name" title={warehouse.name}>{warehouse.name}</span>
                  <span className="sku-stock-qty">{numberText(warehouse.qty, 3)}</span>
                </span>
              ))}
            </span>
          </span>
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
      title: '单件重量（kg）',
      dataIndex: 'unit_net_weight',
      width: 130,
      className: 'sku-number-cell',
      render: (value: number | null, row: SkuOverview) => {
        const ref = row.manual_fields?.packaging_reference
        return <>
          <div>净重 {numberText(value, 3)}</div>
          {ref && <div title={`包装尺寸共享表 · ${ref.sheet} 第 ${ref.row} 行`}>标配 {numberText(ref.standard_kg)}</div>}
        </>
      },
    },
    {
      title: '内箱箱规 (cm)',
      className: 'sku-size-cell',
      dataIndex: 'bulk_length',
      width: 186,
      render: (_: unknown, row: SkuOverview) => {
        const bulk = boxText(row.bulk_length, row.bulk_width, row.bulk_height)
        const express = boxText(row.express_length, row.express_width, row.express_height)
        if (express === '—') return bulk
        return <>
          {bulk !== '—' && <div>大货 {bulk}</div>}
          <div>快递 {express}</div>
        </>
      },
    },
    {
      title: '外箱箱规 (cm)',
      className: 'sku-size-cell',
      dataIndex: 'carton_length',
      width: 130,
      render: (_: unknown, row: SkuOverview) => boxText(row.carton_length, row.carton_width, row.carton_height),
    },
    {
      title: '装箱数',
      dataIndex: 'carton_qty',
      width: 80,
      className: 'sku-size-cell',
      render: (value: number | null) => (value === null || value === undefined ? '—' : numberText(value, 0)),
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
            aria-label={`编辑 ${row.sku_code} 分类`} title="编辑同款产品分类"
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
    {
      title: '操作',
      width: 96,
      render: (_: unknown, row: SkuOverview) => (
        <button
          type="button"
          className="crm-text-action"
          onClick={(event) => {
            event.stopPropagation()
            openSku(row)
          }}
        >
          {row.sku_type === 'bundle' ? '查看套装' : '查看'}
        </button>
      ),
    },
  ].map(column => {
    const align = ['sku-money-cell','sku-number-cell'].includes(column.className ?? '') ? 'right' as const
      : ['name','sku_code','jst_style_code','product_category_code'].includes(column.dataIndex ?? '') ? 'left' as const : 'center' as const
    const className = [column.className, 'sku-align-' + align].filter(Boolean).join(' ')
    return {...column, align, className, onHeaderCell: () => ({className})}
  })

  return (
    <SectionCard>
      <div className="sku-overview-toolbar">
        <div className="product-search">
          <Input
            className="product-search-input"
            placeholder="搜索产品 / 款号 / 商品编码 / 颜色及规格"
            value={keywordInput}
            onChange={setKeywordInput}
            onEnterPress={() => {
              setKeyword(keywordInput.trim())
              setPage(1)
            }}
            showClear
          />
        </div>
        <Button theme={categoryFilter.includes(PENDING_FILTER) ? 'solid' : 'outline'}
                onClick={() => {
                  setCategoryFilter(categoryFilter.includes(PENDING_FILTER) ? [] : [PENDING_FILTER])
                  setStyleFilter([])
                  setPage(1)
                }}>待分类</Button>
        <Select
          multiple maxTagCount={1} value={categoryFilter.filter(v => v !== PENDING_FILTER)}
          placeholder="全部产品大类"
          optionList={categoryOptions(productCategoryQuery.data).filter(v => v.value !== UNCATEGORIZED_FILTER)}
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
            { value: 'series', label: '按系列排序' },
            { value: 'code', label: '按编码排序' },
            { value: 'newest', label: '最新在前' },
          ]}
          onChange={(value) => {
            setSort((value as 'series' | 'code' | 'newest') || 'series')
            setPage(1)
          }}
          style={{ width: 130 }}
        />
        <Select placeholder="全部资料检查" multiple maxTagCount={1} value={issue} showClear style={{width:145}}
          optionList={Object.entries(issueNames).map(([value,label]) => ({value,label}))}
          onChange={v => {setIssue(Array.isArray(v) ? v.map(String) : []); setPage(1)}} />
        {manage && <Button disabled={!selected.length}
          onClick={() => setEditing(selected)}>批量分类{selected.length ? `（${selected.length}）` : ''}</Button>}
        {manage && selected.length > 0 && <Button theme="borderless" onClick={() => setSelected([])}>清空选择</Button>}
        <SkuSheetActions filters={filters} />
        <span className="sku-overview-total">
          共 <strong>{query.isLoading ? '—' : (query.data?.total ?? 0).toLocaleString('zh-CN')}</strong> 个 SKU
        </span>
      </div>

      {/* 表体限高在视口内滚动：横向滚动条固定贴表格底部，一打开就看得见（2026-12-11） */}
      {manage && editing.length > 0 && <SkuClassification rows={editing}
        categories={productCategoryQuery.data} styles={styleCategoryQuery.data}
        close={saved => {
          setEditing([])
          if (saved) { setSelected([]); setPage(1) }
        }} />}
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
        onRow={(row?: SkuOverview) => ({
          onClick: (event: React.MouseEvent) => {
            if ((event.target as HTMLElement).closest('.semi-checkbox, .semi-table-column-selection, input, label, button')) return
            if (row) openSku(row)
          },
          style: { cursor: 'pointer' },
        })}
        empty={emptyText(query, hasFilter ? '没有符合筛选条件的 SKU' : '暂无 SKU 资料')}
        scroll={{ x: manage ? 1863 : 1803, y: 'calc(100vh - 470px)' }}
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
