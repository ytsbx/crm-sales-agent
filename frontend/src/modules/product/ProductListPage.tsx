import { formatBeijingTime } from '../../shared/beijing-time'
import { useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { emptyText } from '../../shared/hooks/emptyText'
import { Button, Dropdown, Input, Modal, Select, Table, Tabs, TextArea, Toast } from '@douyinfe/semi-ui'

import {
  createProduct,
  getPendingProductNameChangeCount,
  listProducts,
  getJstProductSync,
  runJstProductSync,
  updateProduct,
  type ProductPayload,
} from '../../shared/api/product'
import { listDictionaries, type DictionaryItemRow } from '../../shared/api/settings'
import PageHeader from '../../shared/components/PageHeader'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Product } from '../../shared/types'
import SectionCard from '../../shared/components/SectionCard'
import FormLabel from '../../shared/components/FormLabel'
import { useBlockedNotify } from '../../shared/components/BlockedHint'
import { getPersistedAuthToken } from '../../shared/auth-token'
import StatusDot from '../../shared/components/StatusDot'
import CsvImportButtons from '../../shared/components/CsvImportButtons'
import ProductBundleCatalogPanel from './ProductBundleCatalogPanel'
import ProductNameChangePanel from './ProductNameChangePanel'
import './product-list-classification.css'

const EMPTY_FORM: ProductPayload = {
  name: '',
  description: '',
  product_category_code: null,
  style_category_code: null,
}

/**
 * 业务员（SALES，没有 `product:manage`）在产品中心看到的那句话。
 *
 * 为什么要有这句：模板下载 / 导入 / 导出整组都挂在 `product:manage` 上，
 * 从前的写法是**整组不渲染** —— 业务员看到工具栏右侧一片空白，界面上一个字都不说，
 * 只会以为"产品模板、导入导出这些功能还没做"（主人 2026-10-12：「点又点不了，
 * 又不给提示为什么点不了，类似的情况都要修」）。
 *
 * 同一权限也把着「新建产品」，所以一并写进来：只说一半，用户还得再猜一次。
 * ⚠️ 权限判据没有动，仍然只有 `can('product:manage')` 才渲染那组控件。
 */
const PRODUCT_MANAGE_PERMISSION_REASON =
  '产品与 SKU 的模板下载、导入、导出需要「产品管理」权限；请联系管理员开通或由产品负责人操作。「新建产品」同样需要这个权限。'

export default function ProductListPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  // 产品与组合套装是两种信息架构：产品是资料，套装是多产品组合。
  // 用 URL 保留页签，刷新/分享后还能回到同一页。
  const tabParam = searchParams.get('tab')
  const activeTab = tabParam === 'bundles' ? 'bundles' : tabParam === 'name-changes' ? 'name-changes' : 'products'
  const changeTab = (key: string) => {
    const next = new URLSearchParams(searchParams)
    if (key === 'bundles') next.set('tab', 'bundles')
    else if (key === 'name-changes') next.set('tab', 'name-changes')
    else next.delete('tab')
    setSearchParams(next, { replace: true })
  }
  // 没有「产品管理」权限时，工具栏上那组模板/导入导出**不渲染**（判据照旧，没动），
  // 但要有一行灰字说清它们为什么不在、找谁能开；点这行灰字会弹一句同样的话
  // （看得见 + 点得动，见 shared/components/BlockedHint.tsx）。
  const canManageProduct = can('product:manage')
  const notifyManageBlocked = useBlockedNotify(
    canManageProduct ? [] : [PRODUCT_MANAGE_PERMISSION_REASON],
  )

  // 从报价详情跳过来时 URL 会带 `?keyword=SKU编码`。
  // 直接把首屏搜索词设为该编码，用户落地就能看到对应产品，不必再抄一遍编码。
  const initialKeyword = (searchParams.get('keyword') ?? '').trim()
  const [keywordInput, setKeywordInput] = useState(initialKeyword)
  const [keyword, setKeyword] = useState(initialKeyword)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [modalVisible, setModalVisible] = useState(false)
  const [importMenuOpen, setImportMenuOpen] = useState(false)
  const [form, setForm] = useState<ProductPayload>(EMPTY_FORM)
  const [categoryTarget, setCategoryTarget] = useState<Product | null>(null)
  const [categoryForm, setCategoryForm] = useState<{ product_category_code: string; style_category_code: string }>({
    product_category_code: '',
    style_category_code: '',
  })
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
    queryKey: ['products', { keyword, page, pageSize }],
    queryFn: () => listProducts({ keyword, page, page_size: pageSize, exclude_bundles: true }),
  })
  const productCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_category'],
    queryFn: () => listDictionaries('product_category', false),
  })
  const styleCategoryQuery = useQuery({
    queryKey: ['dictionaries', 'product_style_category'],
    queryFn: () => listDictionaries('product_style_category', false),
  })
  const nameChangeCountQuery = useQuery({
    queryKey: ['product-name-change-count'],
    queryFn: getPendingProductNameChangeCount,
    enabled: canManageProduct,
    refetchInterval: 60_000,
  })

  const syncQuery = useQuery({ queryKey: ['jst-product-sync'], queryFn: getJstProductSync, enabled: can('product:view'), refetchInterval: 15000 })
  const syncMutation = useMutation({ mutationFn: runJstProductSync,
    onSuccess: () => {
      Toast.success('已安排产品同步')
      void syncQuery.refetch()
      void queryClient.invalidateQueries({ queryKey: ['product-bundle-catalog'] })
      void queryClient.invalidateQueries({ queryKey: ['product-name-changes'] })
      void queryClient.invalidateQueries({ queryKey: ['product-name-change-count'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const createMutation = useMutation({
    mutationFn: (payload: ProductPayload) => createProduct(payload),
    onSuccess: (product) => {
      Toast.success(`产品「${product.name}」已创建`)
      setModalVisible(false)
      setForm(EMPTY_FORM)
      void queryClient.invalidateQueries({ queryKey: ['products'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const categoryMutation = useMutation({
    mutationFn: () => {
      if (!categoryTarget) throw new Error('请选择产品')
      return updateProduct(categoryTarget.id, {
        product_category_code: categoryForm.product_category_code || null,
        style_category_code: categoryForm.style_category_code || null,
        expected_fields: {
          product_category_code: categoryTarget.product_category_code ?? null,
          style_category_code: categoryTarget.style_category_code ?? null,
        },
      })
    },
    onSuccess: () => {
      Toast.success('产品分类已保存')
      setCategoryTarget(null)
      void queryClient.invalidateQueries({ queryKey: ['products'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })
  const categoryOptions = (rows?: DictionaryItemRow[]) =>
    (rows ?? []).filter((row) => row.enabled).map((row) => ({ value: row.code, label: row.label }))
  const categoryLabel = (rows: DictionaryItemRow[] | undefined, code?: string | null) =>
    code ? ((rows ?? []).find((row) => row.code === code)?.label ?? code) : ''

  /* 1024 宽内容区约 700px，产品表七列合计 730px+，「状态 / 创建时间」
     被裁到卡片外。窄屏切紧凑档：列宽收紧，创建时间在详情里能看，列表先不占位。 */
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
      // 收到 52%，右侧三列按固定比例分剩下的空间，视线不用横跨整屏。
      width: compact ? '60%' : '52%',
      render: (text: string, record: Product) => (
        <div className="product-cell">
          <span className="product-thumb" aria-hidden>
            <svg className="product-thumb-placeholder" viewBox="0 0 24 24" fill="none"
              stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
              <path d="M21 8l-9-5-9 5 9 5 9-5z" />
              <path d="M3 8v8l9 5 9-5V8" />
              <path d="M12 13v8" />
            </svg>
            {record.source_image_url && (
              <img
                src={record.source_image_url}
                alt=""
                loading="lazy"
                referrerPolicy="no-referrer"
                onError={(event) => { event.currentTarget.style.display = 'none' }}
              />
            )}
          </span>
          <span className="product-cell-copy">
            <span className="product-cell-name" title={record.display_name || text}>{record.display_name || text}</span>
            {record.sku_summary && <span className="product-cell-summary" title={record.sku_summary}>{record.sku_summary}</span>}
            <span className="product-cell-meta">
              <span>{record.jst_style_code ? `款号 ${record.jst_style_code}` : `产品 #${record.id}`}</span>
              {record.product_category_code && (
                <span className="product-category-chip">
                  {categoryLabel(productCategoryQuery.data, record.product_category_code)}
                </span>
              )}
              {record.style_category_code && (
                <span className="product-category-chip is-style">
                  {categoryLabel(styleCategoryQuery.data, record.style_category_code)}
                </span>
              )}
              {canManageProduct && (
                <button
                  type="button"
                  className="crm-text-action product-category-edit"
                  onClick={(event) => {
                    event.stopPropagation()
                    setCategoryTarget(record)
                    setCategoryForm({
                      product_category_code: record.product_category_code ?? '',
                      style_category_code: record.style_category_code ?? '',
                    })
                  }}
                >
                  分类
                </button>
              )}
            </span>
          </span>
          <span className="product-cell-arrow" aria-hidden>›</span>
        </div>
      ),
    },
    {
      title: 'SKU',
      dataIndex: 'sku_count',
      width: compact ? '20%' : '14%',
      render: (value: number) => (
        <span className="product-sku-badge">{value}<em>个</em></span>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: compact ? '20%' : '14%',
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
          width: '20%',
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
        subtitle="产品与 SKU 分开维护：产品是资料，SKU 才是可报价的最小单位"
        extra={activeTab === 'products' ? (
          <span className="product-total">
            <strong>{query.isLoading ? '—' : (query.data?.total ?? 0).toLocaleString('zh-CN')}</strong>
            <span>个产品</span>
          </span>
        ) : activeTab === 'name-changes' ? (
          <span className="product-total">
            <strong>{(nameChangeCountQuery.data?.count ?? 0).toLocaleString('zh-CN')}</strong>
            <span>条待确认</span>
          </span>
        ) : undefined}
      />

      <Tabs type="line" activeKey={activeTab} onChange={changeTab}>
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
                placeholder="搜索产品名称 / SKU 编码 / SKU 名称"
                value={keywordInput}
                onChange={setKeywordInput}
                onEnterPress={() => {
                  setKeyword(keywordInput.trim())
                  setPage(1)
                }}
                showClear
              />
              {/* 查询是"再筛一次"，不是主操作，降成文字按钮，把实心蓝留给「新建产品」。 */}
              <Button
                type="tertiary"
                theme="borderless"
                onClick={() => {
                  setKeyword(keywordInput.trim())
                  setPage(1)
                }}
              >
                查询
              </Button>
            </div>

            <div className="product-toolbar-actions">
              <Button theme="borderless" type="tertiary" onClick={() => navigate('/product-inventory')}>
                产品库存
              </Button>
              {can('product:manage') && (
                <Button
                  theme="light"
                  type="primary"
                  loading={syncMutation.isPending || syncQuery.data?.status === 'running'}
                  onClick={() => syncMutation.mutate()}
                >
                  同步聚水潭
                </Button>
              )}
              {can('product:manage') && (
                <CsvImportButtons
                  invalidateQueryKeys={['products', 'skus']}
                  renderControls={(openImport, importing) => (
                    <Dropdown
                      trigger="click"
                      visible={importMenuOpen}
                      onVisibleChange={setImportMenuOpen}
                      position="bottomRight"
                      render={
                        <Dropdown.Menu>
                          <Dropdown.Item onClick={() => void downloadCsv('/api/v1/products/import-template', '产品导入模板.csv')}>
                            下载产品导入模板
                          </Dropdown.Item>
                          <Dropdown.Item onClick={() => void downloadCsv('/api/v1/skus/import-template', 'SKU导入模板.csv')}>
                            下载 SKU 导入模板
                          </Dropdown.Item>
                          <Dropdown.Item onClick={() => void downloadCsv('/api/v1/products/export', '产品导出.csv')}>
                            导出全部产品
                          </Dropdown.Item>
                          <Dropdown.Item onClick={() => {
                            setImportMenuOpen(false)
                            openImport({ url: '/api/v1/products/import', label: '产品' })
                          }}>
                            导入产品
                          </Dropdown.Item>
                          <Dropdown.Item onClick={() => {
                            setImportMenuOpen(false)
                            openImport({
                              url: '/api/v1/skus/import',
                              label: 'SKU',
                              hint: 'SKU 编码可留空，系统会自动生成；重复行按产品和规格跳过。',
                            })
                          }}>
                            导入 SKU
                          </Dropdown.Item>
                        </Dropdown.Menu>
                      }
                    >
                      <Button loading={importing} type="tertiary" theme="borderless" className="product-io-button">
                        导入 / 导出 ▾
                      </Button>
                    </Dropdown>
                  )}
                />
              )}
              {can('product:manage') && (
                <Button type="primary" onClick={() => setModalVisible(true)}>
                  新建产品
                </Button>
              )}
            </div>
          </div>

          {(syncText || !can('product:manage')) && (
            <div className="product-toolbar-meta">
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
              {!can('product:manage') && (
                <div
                  data-blocked-click="1"
                  className="blocked-hint-click product-manage-hint"
                  onClick={notifyManageBlocked}
                >
                  {PRODUCT_MANAGE_PERMISSION_REASON}
                </div>
              )}
            </div>
          )}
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
          empty={emptyText(query, '还没有产品资料')}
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
        <Tabs.TabPane tab="组合套装" itemKey="bundles">
          <ProductBundleCatalogPanel />
        </Tabs.TabPane>
        {canManageProduct && (
          <Tabs.TabPane
            itemKey="name-changes"
            tab={(
              <span>
                名称待确认
                {(nameChangeCountQuery.data?.count ?? 0) > 0 && (
                  <span className="product-tab-count">{nameChangeCountQuery.data?.count}</span>
                )}
              </span>
            )}
          >
            <ProductNameChangePanel />
          </Tabs.TabPane>
        )}
      </Tabs>

      <Modal
        width={560}
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M21 8l-9-5-9 5 9 5 9-5z" />
                <path d="M3 8v8l9 5 9-5V8" />
                <path d="M12 13v8" />
              </svg>
            </span>
            <div>
              新建产品
              <div className="modal-subtitle">先把产品资料建起来，SKU 在详情里单独维护</div>
            </div>
          </div>
        }
        visible={modalVisible}
        onCancel={() => setModalVisible(false)}
        onOk={() => {
          if (!form.name.trim()) {
            Toast.warning('产品名称必填')
            return
          }
          createMutation.mutate(form)
        }}
        confirmLoading={createMutation.isPending}
        okText="创建"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">产品资料</div>
            <div className="form-card-grid">
              <div className="full">
                <FormLabel required>产品名称</FormLabel>
                <Input value={form.name} onChange={(v) => setForm({ ...form, name: v })} />
              </div>
              <div>
                <div className="form-field-label">产品大类</div>
                <Select
                  style={{ width: '100%' }}
                  placeholder="选择产品大类"
                  showClear
                  value={form.product_category_code ?? undefined}
                  optionList={categoryOptions(productCategoryQuery.data)}
                  onChange={(value) => setForm({
                    ...form,
                    product_category_code: value ? String(value) : null,
                  })}
                />
              </div>
              <div>
                <div className="form-field-label">款式分类</div>
                <Select
                  style={{ width: '100%' }}
                  placeholder="选择款式分类"
                  showClear
                  value={form.style_category_code ?? undefined}
                  optionList={categoryOptions(styleCategoryQuery.data)}
                  onChange={(value) => setForm({
                    ...form,
                    style_category_code: value ? String(value) : null,
                  })}
                />
              </div>
              <div className="full">
                <div className="form-field-label">销售说明</div>
                <TextArea
                  rows={2}
                  value={form.description ?? ''}
                  onChange={(v) => setForm({ ...form, description: v })}
                />
              </div>
            </div>
          </section>
        </div>
      </Modal>

      <Modal
        width={520}
        title={
          <div className="modal-head">
            <span className="modal-head-icon" aria-hidden>
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
                <path d="M4 7h16M4 12h10M4 17h7" />
              </svg>
            </span>
            <div>
              编辑产品分类
              <div className="modal-subtitle">{categoryTarget?.name}</div>
            </div>
          </div>
        }
        visible={categoryTarget !== null}
        onCancel={() => setCategoryTarget(null)}
        onOk={() => categoryMutation.mutate()}
        confirmLoading={categoryMutation.isPending}
        okText="保存分类"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">产品归类</div>
            <div className="form-card-grid">
              <div>
                <div className="form-field-label">产品大类</div>
                <Select
                  style={{ width: '100%' }}
                  placeholder="选择产品大类"
                  showClear
                  value={categoryForm.product_category_code || undefined}
                  optionList={categoryOptions(productCategoryQuery.data)}
                  onChange={(value) => setCategoryForm({
                    ...categoryForm,
                    product_category_code: value ? String(value) : '',
                  })}
                />
              </div>
              <div>
                <div className="form-field-label">款式分类</div>
                <Select
                  style={{ width: '100%' }}
                  placeholder="选择款式分类"
                  showClear
                  value={categoryForm.style_category_code || undefined}
                  optionList={categoryOptions(styleCategoryQuery.data)}
                  onChange={(value) => setCategoryForm({
                    ...categoryForm,
                    style_category_code: value ? String(value) : '',
                  })}
                />
              </div>
            </div>
          </section>
        </div>
      </Modal>

    </div>
  )
}
