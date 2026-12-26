import ProductAssets from './ProductAssets'
import ProductPhotoUpload, { usePhotoAccess, useCover } from './ProductPhotoUpload'
import ProductSourceTip from './ProductSourceTip'
import { api } from '../../shared/api/client'
import { ApplicationRecords } from './ProductCode'
import { formatBeijingTime } from '../../shared/beijing-time'
import { displayName } from '../../shared/display-name'
import { useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Button, Input, Modal, Select, Table, Tabs, Toast } from '@douyinfe/semi-ui'

import {
  listProducts,
  getJstProductSync,
  runJstProductSync,

} from '../../shared/api/product'
import { listDictionaries, type DictionaryItemRow } from '../../shared/api/settings'
import PageHeader from '../../shared/components/PageHeader'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Product } from '../../shared/types'
import SectionCard from '../../shared/components/SectionCard'
import { useBlockedNotify } from '../../shared/components/BlockedHint'
import { getPersistedAuthToken } from '../../shared/auth-token'
import StatusDot from '../../shared/components/StatusDot'
import ProductSkuOverviewPanel from './ProductSkuOverviewPanel'
import './product-list-classification.css'

// 和后端 service.UNCATEGORIZED_FILTER 保持一致：筛出分类字段仍为空的产品。
const UNCATEGORIZED_FILTER = '__uncategorized__'

function CrmProductCover({path}: {path: string}) {
  const src = useCover(path)
  return <span className="product-thumb">{src && src !== 'error'
    ? <img src={src} alt="CRM 产品主图" /> : src ? '读取失败' : '…'}</span>
}

const PRODUCT_MANAGE_PERMISSION_REASON =
  '产品导出需要「产品管理」权限；请联系管理员开通或由产品负责人操作'

const CATEGORY_FIELDS = [
  { field: 'product_category_code', label: '产品大类' },
  { field: 'style_category_code', label: '款式分类' },
] as const

type Categories = Record<typeof CATEGORY_FIELDS[number]['field'], string | null>
type ClassificationEdit = { product: Product; values: Categories }

export default function ProductListPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const tabParam = searchParams.get('tab')
  const activeTab = tabParam === 'assets' && can('file:view') ? 'assets' : tabParam === 'products'
    ? 'products'
    : 'sku-overview'
  const changeTab = (key: string) => {
    const next = new URLSearchParams(searchParams)
    if (key === 'products' || key === 'assets') next.set('tab', key)
    else next.delete('tab')
    setSearchParams(next, { replace: true })
  }
  // 没有「产品管理」权限时，工具栏上的产品导出**不渲染**（判据照旧，没动），
  // 但要有一行灰字说清它们为什么不在、找谁能开；点这行灰字会弹一句同样的话
  // （看得见 + 点得动，见 shared/components/BlockedHint.tsx）。
  const photoAccess = usePhotoAccess()
  const [photoProduct, setPhotoProduct] = useState<Product | null>(null)
  const canManageProduct = can('product:manage')
  const [classification, setClassification] = useState<ClassificationEdit | null>(null)
  const notifyManageBlocked = useBlockedNotify(
    canManageProduct ? [] : [PRODUCT_MANAGE_PERMISSION_REASON],
  )

  // 从报价详情跳过来时 URL 会带 `?keyword=SKU编码`。
  // 直接把首屏搜索词设为该编码，用户落地就能看到对应产品，不必再抄一遍编码。
  const initialKeyword = (searchParams.get('keyword') ?? '').trim()
  const [keywordInput, setKeywordInput] = useState(initialKeyword)
  const [keyword, setKeyword] = useState(initialKeyword)
  const [categoryFilter, setCategoryFilter] = useState<string[]>([])
  const [styleFilter, setStyleFilter] = useState<string[]>([])
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  // 页签被复用时组件不会重新挂载，只靠 useState 初值会停在旧搜索词。
  // 这里只跟随 URL 里的 keyword 变化；用户自己输入时 URL 没变，不会被误重置。
  const urlKeyword = (searchParams.get('keyword') ?? '').trim()
  const lastUrlKeyword = useRef(urlKeyword)
  useEffect(() => {
    if (lastUrlKeyword.current === urlKeyword) return
    lastUrlKeyword.current = urlKeyword
    setKeywordInput(urlKeyword)
    setKeyword(urlKeyword)
    setPage(1)
  }, [urlKeyword])

  // 输入即搜：等用户停手 300ms 再发请求，避免每敲一个字都打一次接口。
  // 回车/「查询」仍然立即搜——如果用户手快，effect 里的旧定时器会在 keyword
  // 变化时被清理，不会再用旧词覆盖新结果。
  useEffect(() => {
    const next = keywordInput.trim()
    if (next === keyword) return
    const timer = window.setTimeout(() => {
      setKeyword(next)
      setPage(1)
    }, 300)
    return () => window.clearTimeout(timer)
  }, [keywordInput, keyword])

  const tokenHeader = () => {
    const token = getPersistedAuthToken()
    return token ? { Authorization: `Bearer ${token}` } : {}
  }

  const downloadCsv = async (url: string, filename: string) => {
    const { default: axios } = await import('axios')
    const response = await axios.get(url, { responseType: 'blob', headers: tokenHeader() })
    const blobUrl = window.URL.createObjectURL(new Blob([response.data]))
    const link = document.createElement('a')
    link.href = blobUrl
    link.download = filename
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.URL.revokeObjectURL(blobUrl)
  }

  const query = useQuery({
    queryKey: ['products', { available_only: true, keyword, categoryFilter, styleFilter, page, pageSize }],
    enabled: activeTab === 'products',
    queryFn: () => listProducts({
      available_only: true,
      keyword,
      product_category: categoryFilter.join(',') || undefined,
      style_category: styleFilter.join(',') || undefined,
      page,
      page_size: pageSize,
    }),
  })
  const hasCategoryFilter = Boolean(categoryFilter.length || styleFilter.length)
  const productCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_category'],
    queryFn: () => listDictionaries('product_category', false),
  })
  const styleCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_style_category'],
    queryFn: () => listDictionaries('product_style_category', false),
    enabled: activeTab === 'products',
  })
  const categoryQueries = [productCategoryQuery, styleCategoryQuery] as const
  const saveClassification = useMutation({
    mutationFn: ({ product, values }: ClassificationEdit) => {
      const patch: Partial<Categories> = {}
      const expected: Record<string, string | null> = {}
      for (const { field } of CATEGORY_FIELDS) {
        const original = product[field] ?? null
        if (values[field] !== original) {
          patch[field] = values[field]
          expected[field] = original
        }
      }
      return api.post('/products/classification/batch', {
        products: [{ id: product.id, product_category_code: product.product_category_code ?? null,
          style_category_code: product.style_category_code ?? null, ...expected }], ...patch,
      }).then(() => product)
    },
    onSuccess: product => {
      setClassification(null)
      void queryClient.invalidateQueries({ queryKey: ['products'] })
      void queryClient.invalidateQueries({ queryKey: ['sku-overview'] })
      void queryClient.invalidateQueries({ queryKey: ['product', product.id] })
      Toast.success('分类已保存')
    },
    onError: error => Toast.error(error instanceof Error ? error.message : '分类保存失败'),
  })

  const syncQuery = useQuery({
    queryKey: ['jst-product-sync'],
    queryFn: getJstProductSync,
    enabled: activeTab === 'products' && can('product:view'),
    refetchInterval: 15000,
  })
  const syncMutation = useMutation({ mutationFn: runJstProductSync,
    onSuccess: () => {
      Toast.success('已安排产品同步')
      void syncQuery.refetch()
      void queryClient.invalidateQueries({ queryKey: ['product-bundle-catalog'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const categoryOptions = (rows?: DictionaryItemRow[]) =>
    (rows ?? []).filter((row) => row.enabled).map((row) => ({ value: row.code, label: row.label }))
  const filterOptions = (rows?: DictionaryItemRow[]) => [
    ...categoryOptions(rows),
    { value: UNCATEGORIZED_FILTER, label: '未分类' },
  ]
  const categoryLabel = (rows: DictionaryItemRow[] | undefined, code?: string | null) =>
    code ? ((rows ?? []).find((row) => row.code === code)?.label ?? code) : ''
  /* 1024 宽内容区约 700px，产品表六列在窄屏也要放得下。
     窄屏切紧凑档：隐藏创建时间，产品、分类列保留可读宽度，操作列始终可见。 */
  const [compact, setCompact] = useState(() => window.innerWidth < 1200)
  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1200)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const columns = [
    {
      title: '产品信息',
      dataIndex: 'name',
      align: 'left' as const,
      // 产品列原先吃掉大半张表，SKU / 状态 / 创建时间被推到最右侧。
      // 图片并进编辑弹窗后，操作列只留一个「编辑」，产品列可以拿回一点宽度。
      width: compact ? '47%' : '40%',
      render: (text: string, record: Product) => (
        <div className="product-cell">
          {record.has_crm_cover && can('file:view') ? <CrmProductCover key={record.id} path={'products/' + record.id}/>
            : record.preview_sku_id && can('file:view') ? <CrmProductCover key={'sku' + record.preview_sku_id} path={'skus/' + record.preview_sku_id}/>
            : record.source_image_url || record.preview_url ? (
            <span className="product-thumb" title={record.preview_origin}>
              <img src={record.source_image_url || record.preview_url || undefined} alt={record.preview_origin || '产品图'} loading="lazy" referrerPolicy="no-referrer"
                onError={event => { event.currentTarget.style.display = 'none' }} />
            </span>
          ) : photoAccess && (record.can_add_style_photo || record.can_add_crm_cover) ? (
            <button type="button" className="style-photo-add" aria-label={`上传产品 ${record.jst_style_code || record.id} 的主图`}
              onClick={event => { event.stopPropagation(); setPhotoProduct(record) }}>
              <span aria-hidden>＋</span>上传主图
            </button>
          ) : <span className="style-photo-empty">暂无图片</span>}
          <span className="product-cell-copy">
            <span className="product-cell-name" title={displayName(record.display_name || text)}>{displayName(record.display_name || text)}</span>
            {record.sku_summary && <span className="product-cell-summary" title={displayName(record.sku_summary)}>{displayName(record.sku_summary)}</span>}
            <span className="product-cell-meta">
              <span>{record.jst_style_code ? `款号 ${record.jst_style_code}` : `产品编号 ${record.id}`}</span>
            </span>
          </span>
          <span className="product-cell-arrow" aria-hidden>›</span>
        </div>
      ),
    },
    {
      title: '分类',
      dataIndex: 'product_category_code',
      width: compact ? '15%' : '16%',
      render: (_: unknown, record: Product) => {
        const main = categoryLabel(productCategoryQuery.data, record.product_category_code)
        const sub = categoryLabel(styleCategoryQuery.data, record.style_category_code)
        return (
          <span className="product-category-cell">
            {main ? (
              <span className="product-category-main" title={main}>{main}</span>
            ) : (
              <span className="product-category-main is-empty">大类待分类</span>
            )}
            {sub ? <span className="product-category-sub" title={sub}>{sub}</span> : <span className="product-category-sub">款式待分类</span>}
            {can('product:view') && (
              <button
                type="button"
                className="crm-text-action product-classification-edit"
                onClick={event => {
                  event.stopPropagation()
                  setClassification({ product: record, values: {
                    product_category_code: record.product_category_code ?? null,
                    style_category_code: record.style_category_code ?? null,
                  } })
                }}
              >编辑分类</button>
            )}
          </span>
        )
      },
    },
    {
      title: 'SKU',
      dataIndex: 'sku_count',
      width: compact ? '13%' : '10%',
      render: (value: number) => (
        <span className="product-sku-badge">{value}<em>个</em></span>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: compact ? '13%' : '10%',
      render: (v: string) => (
        <span className={v === 'active' ? 'product-status is-active' : 'product-status is-off'}>
          <StatusDot label={v === 'active' ? '在售' : '停用'} tone={v === 'active' ? 'green' : 'grey'} />
        </span>
      ),
    },
    ...(compact
      ? []
      : [{
          title: '创建时间',
          dataIndex: 'created_at',
          width: '17%',
          render: (v: string) => (
            <span className="product-created">{formatBeijingTime(v)}</span>
          ),
        }]),
  ]

  const sync = syncQuery.data
  const syncText = !sync
    ? ''
    : sync.status === 'running'
      ? '聚水潭同步中'
      : sync.status === 'failed'
        ? '聚水潭同步未完成'
        : sync.products_imported
          ? `聚水潭已接入 ${sync.products_imported.toLocaleString('zh-CN')} 个商品`
          : sync.checked_until
            ? `聚水潭初始化处理中，已检查至 ${sync.checked_until.slice(0, 10)}`
            : '聚水潭尚未同步'

  return (
    <div className="page-container">
      <PageHeader
        title="产品中心"
        subtitle={<>产品资料来自聚水潭 <ProductSourceTip /></>}
        extra={<>{can('quote:manage') && <ApplicationRecords/>}{activeTab === 'products' ? (
          <div className="product-header-extra">
            <span className="product-total">
              <strong>{query.isLoading ? '—' : (query.data?.total ?? 0).toLocaleString('zh-CN')}</strong>
              <span>{hasCategoryFilter ? '个筛选结果' : '个产品'}</span>
            </span>
          </div>
        ) : null}</>}
      />

      <Tabs type="line" activeKey={activeTab} onChange={changeTab}>
        <Tabs.TabPane tab="SKU 明细" itemKey="sku-overview">
          <ProductSkuOverviewPanel active={activeTab === 'sku-overview'} />
        </Tabs.TabPane>
        <Tabs.TabPane tab="产品" itemKey="products">
      <SectionCard>
        <div className="product-toolbar">
          <div className="product-toolbar-main">
            <div className="product-search">
              <Input
                className="product-search-input"
                // 支持 SKU 编码 / SKU 名称（2026-10-10）。业务员手里拿到的常常是
                // `TP-1210-ST` 这种编码、或者「田字塑料托盘 1200×1000 黑色」这种 SKU 名，
                // 从前只能搜产品名，拿编码搜是空结果。文案一并写出来，能搜什么不写清楚等于没做。
                placeholder="搜索产品 / SKU 编码 / 名称"
                value={keywordInput}
                onChange={setKeywordInput}
                onEnterPress={() => {
                  setKeyword(keywordInput.trim())
                  setPage(1)
                }}
                showClear
              />
              {/* 查询统一空心蓝边（主人 2026-12-08：不要实心、不用图标）；输入即查后它是立即查一次的兜底 */}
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
            </div>

            <div className="product-toolbar-actions">
              {can('product:manage') && (
                <Button
                  theme="borderless"
                  type="tertiary"
                  loading={syncMutation.isPending || syncQuery.data?.status === 'running'}
                  onClick={() => syncMutation.mutate()}
                >
                  同步聚水潭
                </Button>
              )}
              {can('product:manage') && (
                <Button
                  type="tertiary"
                  theme="borderless"
                  onClick={() => void downloadCsv('/api/v1/products/export', '产品导出.csv')}
                >
                  导出全部产品
                </Button>
              )}
            </div>
          </div>

          <div className="product-toolbar-meta">
            <div className="product-filter-group">
              <Select
                className="product-filter-select"
                placeholder="全部产品大类"
                showClear
                multiple maxTagCount={1} value={categoryFilter}
                optionList={filterOptions(productCategoryQuery.data)}
                onChange={(value) => {
                  setCategoryFilter(Array.isArray(value) ? value.map(String) : [])
                  setPage(1)
                }}
              />
              <Select
                className="product-filter-select"
                placeholder="全部款式分类"
                showClear
                multiple maxTagCount={1} value={styleFilter}
                optionList={filterOptions(styleCategoryQuery.data)}
                onChange={(value) => {
                  setStyleFilter(Array.isArray(value) ? value.map(String) : [])
                  setPage(1)
                }}
              />
              {hasCategoryFilter && (
                <button
                  type="button"
                  className="crm-text-action product-filter-reset"
                  onClick={() => {
                    setCategoryFilter([])
                    setStyleFilter([])
                    setPage(1)
                  }}
                >
                  清除筛选
                </button>
              )}
            </div>
            {syncText && (
              <span
                className={`product-sync ${syncQuery.data?.status === 'failed' ? 'is-failed' : syncQuery.data?.status === 'running' ? 'is-running' : ''}`}
                title={syncQuery.data?.last_error || undefined}
              >
                <i aria-hidden />
                {syncText}
                {syncQuery.data?.last_error && <em>· {syncQuery.data.last_error}</em>}
              </span>
            )}
            {!canManageProduct && (
              <div
                data-blocked-click="1"
                className="blocked-hint-click product-manage-hint"
                onClick={notifyManageBlocked}
              >
                {PRODUCT_MANAGE_PERMISSION_REASON}
              </div>
            )}
          </div>
        </div>

        <Table<Product>
          className="products-table"
          columns={columns}
          dataSource={query.data?.items ?? []}
          loading={query.isLoading}
          rowKey="id"
          onRow={(record?: Product) => ({
            onClick: () => {
              if (record) void navigate(`/products/${record.id}`)
            },
            style: { cursor: 'pointer' },
          })}
          empty={emptyText(query, hasCategoryFilter ? '没有符合分类筛选的产品' : '暂无产品资料')}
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
        </Tabs.TabPane>
        {can('file:view') && <Tabs.TabPane tab="数字资产" itemKey="assets">
          {activeTab === 'assets' && <ProductAssets categories={categoryOptions(productCategoryQuery.data)}/>}
        </Tabs.TabPane>}
      </Tabs>

      {photoProduct && (
        <Modal visible title="上传产品主图" footer={null} onCancel={() => setPhotoProduct(null)}>
          <p>{photoProduct.jst_style_code ? '款号 ' + photoProduct.jst_style_code : '产品编号 ' + photoProduct.id} · {photoProduct.display_name || photoProduct.name}</p>
          <ProductPhotoUpload product={photoProduct} close={() => setPhotoProduct(null)} />
        </Modal>
      )}
      {classification && (
        <Modal
          visible
          title="编辑分类"
          okText="保存"
          cancelText="取消"
          onOk={() => saveClassification.mutate(classification)}
          confirmLoading={saveClassification.isPending}
          okButtonProps={{ disabled: CATEGORY_FIELDS.every(({ field }) =>
            classification.values[field] === (classification.product[field] ?? null)) }}
          onCancel={() => { if (!saveClassification.isPending) setClassification(null) }}
        >
          <div className="product-classification-form">
            <p>{displayName(classification.product.display_name || classification.product.name)}</p>
            {CATEGORY_FIELDS.map(({ field, label }, index) => {
              const query = categoryQueries[index]
              const current = classification.values[field]
              const options = (query.data ?? []).filter(item => item.enabled || item.code === current)
                .map(item => ({ value: item.code, label: item.label, disabled: !item.enabled }))
              if (current && !options.some(item => item.value === current)) {
                options.push({ value: current, label: current, disabled: true })
              }
              return (
                <label key={field}>
                  <span>{label}</span>
                  <Select
                    aria-label={label}
                    placeholder={query.isError ? '分类选项读取失败' : `选择${label}`}
                    value={current ?? undefined}
                    loading={query.isLoading}
                    disabled={query.isLoading || query.isError || saveClassification.isPending}
                    optionList={options}
                    showClear
                    onChange={value => setClassification({ ...classification, values: {
                      ...classification.values, [field]: typeof value === 'string' ? value : null,
                    } })}
                  />
                </label>
              )
            })}
          </div>
        </Modal>
      )}

    </div>
  )
}
