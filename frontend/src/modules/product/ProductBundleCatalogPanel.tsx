import { useEffect, useState } from 'react'
import { displayName } from '../../shared/display-name'
import { useDebouncedValue } from '../../shared/use-debounced-value'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Select, Spin, Table } from '@douyinfe/semi-ui'

import { listProductBundles, type ProductBundle } from '../../shared/api/product'
import { emptyText } from '../../shared/hooks/emptyText'
import { AppPagination } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import { BundleCover } from './bundle-shared'
import './product-bundle-catalog.css'

/**
 * 产品中心的「组合套装」清单。
 *
 * 套装不是某个产品的规格：一个套装可能由多个产品组成，挂在任意一个产品详情里
 * 都会让其他参与产品找不到它。所以这里按套装 SKU 独立列出，产品详情只保留
 * “这个产品关联了哪些套装”的入口。
 *
 * 2026-12-08：详情从右侧抽屉改成独立详情页（和产品详情一样），列表只负责
 * 找到套装并跳转，不再在列表页里塞一层 SideSheet。
 */
export default function ProductBundleCatalogPanel() {
  const navigate = useNavigate()
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  /* 输入即查（2026-12-08 主人）：输入停 300ms 自动提交，不用回车或点查询 */
  const debouncedKeyword = useDebouncedValue(keywordInput)
  useEffect(() => {
    setKeyword(debouncedKeyword.trim())
    setPage(1)
  }, [debouncedKeyword])
  const [status, setStatus] = useState<string | undefined>(undefined)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [compact, setCompact] = useState(() => (typeof window === 'undefined' ? false : window.innerWidth < 1100))

  useEffect(() => {
    const onResize = () => setCompact(window.innerWidth < 1100)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const query = useQuery({
    queryKey: ['product-bundle-catalog', { keyword, status, page, pageSize }],
    queryFn: () => listProductBundles({ keyword, status, page, page_size: pageSize }),
  })
  const items = query.data?.items ?? []
  const total = query.data?.total ?? 0

  const bundlePath = (record: ProductBundle) => `/products/bundles/${record.id}`

  const columns = [
    {
      title: '套装信息',
      dataIndex: 'name',
      align: 'left' as const,
      width: '46%',
      render: (text: string, record: ProductBundle) => (
        <div className="product-cell">
          <BundleCover bundle={record} />
          <span className="product-cell-copy">
            <span className="product-cell-name" title={displayName(record.name) || text}>{displayName(record.name) || record.sku_code}</span>
            <span className="product-cell-meta">套装编码 {record.sku_code}</span>
            {record.product_name && (
              <span className="product-cell-meta" title={record.product_name}>所属产品 {record.product_name}</span>
            )}
          </span>
          <span className="product-cell-arrow" aria-hidden>›</span>
        </div>
      ),
    },
    {
      title: '套装组成',
      dataIndex: 'components',
      width: '20%',
      render: (_: unknown, record: ProductBundle) => {
        const count = record.component_count ?? record.components.length
        const preview = record.components.slice(0, 2).map((item) => displayName(item.name) || item.code).join('、')
        return (
          <div className="bundle-catalog-composition">
            <span>{count} 种商品</span>
            <span className="bundle-catalog-preview" title={preview || undefined}>
              {preview || '暂无组成明细'}{record.components.length > 2 ? ' 等' : ''}
            </span>
          </div>
        )
      },
    },
    {
      title: '整套重量 / 体积',
      width: '18%',
      render: (_: unknown, record: ProductBundle) => (
        <div className="bundle-catalog-metrics">
          <span className={record.weight == null ? 'is-empty' : ''}>
            {record.weight == null ? '重量未维护' : `${record.weight} kg`}
          </span>
          <span className={record.unit_package_volume == null ? 'is-empty' : ''}>
            {record.unit_package_volume == null ? '体积未维护' : `${record.unit_package_volume} m³`}
          </span>
        </div>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 88,
      render: (value: string) => (
        <span className={value === 'active' ? 'product-status is-active' : 'product-status is-off'}>
          <StatusDot label={value === 'active' ? '可用' : '停用'} tone={value === 'active' ? 'green' : 'grey'} />
        </span>
      ),
    },
    {
      title: '操作',
      width: 72,
      render: (_: unknown, record: ProductBundle) => (
        <Link
          className="crm-text-action"
          to={bundlePath(record)}
          onClick={(event) => event.stopPropagation()}
        >
          查看
        </Link>
      ),
    },
  ]

  return (
    <SectionCard
      title="组合套装"
      extra={<span className="bundle-total">共 {query.isLoading ? '—' : (query.data?.total ?? 0).toLocaleString('zh-CN')} 个套装</span>}
    >
      <div className="product-toolbar">
        <div className="product-toolbar-main">
          <div className="product-search">
            <Input
              className="product-search-input"
              placeholder="搜索套装名称 / 套装编码 / 组成商品编码"
              value={keywordInput}
              onChange={setKeywordInput}
              onEnterPress={() => {
                setKeyword(keywordInput.trim())
                setPage(1)
              }}
              showClear
            />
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
            <Select
              value={status}
              onChange={(value) => {
                setStatus(value as string | undefined)
                setPage(1)
              }}
              showClear
              placeholder="全部状态"
              optionList={[
                { value: 'active', label: '可用' },
                { value: 'disabled', label: '停用' },
              ]}
              style={{ width: 120 }}
            />
          </div>
        </div>
      </div>

      {compact ? (
        query.isLoading ? (
          <div className="bundle-catalog-state"><Spin size="large" /></div>
        ) : items.length === 0 ? (
          <div className="bundle-catalog-state">{emptyText(query, '还没有已同步的组合套装')}</div>
        ) : (
          <>
            <div className="bundle-catalog-cards">
              {items.map((record) => {
                const count = record.component_count ?? record.components.length
                const preview = record.components.slice(0, 2).map((item) => displayName(item.name) || item.code).join('、')
                return (
                  <button
                    type="button"
                    className="bundle-catalog-card"
                    key={record.id}
                    onClick={() => navigate(bundlePath(record))}
                  >
                    <BundleCover bundle={record} size={56} />
                    <span className="bundle-catalog-card-body">
                      <span className="bundle-catalog-card-head">
                        <span className="bundle-catalog-card-title">{displayName(record.name) || record.sku_code}</span>
                        <span className={record.status === 'active' ? 'product-status is-active' : 'product-status is-off'}>
                          <StatusDot label={record.status === 'active' ? '可用' : '停用'} tone={record.status === 'active' ? 'green' : 'grey'} />
                        </span>
                      </span>
                      <span className="bundle-catalog-card-code">套装编码 {record.sku_code}</span>
                      <span className="bundle-catalog-card-meta">
                        {count} 种商品{preview ? ` · ${preview}${record.components.length > 2 ? ' 等' : ''}` : ''}
                      </span>
                      <span className="bundle-catalog-card-metrics">
                        {record.weight == null ? '重量未维护' : `${record.weight} kg`}
                        <span aria-hidden>·</span>
                        {record.unit_package_volume == null ? '体积未维护' : `${record.unit_package_volume} m³`}
                      </span>
                    </span>
                    <span className="bundle-catalog-card-arrow" aria-hidden>›</span>
                  </button>
                )
              })}
            </div>
            <div className="bundle-catalog-pagination">
              <AppPagination page={page} pageSize={pageSize} total={total}
                onPageChange={(next) => setPage(next)}
                onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
              <span className="bundle-catalog-total">共 {total.toLocaleString('zh-CN')} 个套装</span>
            </div>
          </>
        )
      ) : (
        <Table<ProductBundle>
          className="products-table bundle-catalog-table"
          columns={columns}
          dataSource={items}
          loading={query.isLoading}
          rowKey="id"
          onRow={(record?: ProductBundle) => ({
            onClick: () => { if (record) navigate(bundlePath(record)) },
            style: { cursor: 'pointer' },
          })}
          empty={emptyText(query, '还没有已同步的组合套装')}
          pagination={{
            currentPage: page,
            pageSize,
            total,
            showSizeChanger: true,
            onPageChange: (next: number) => setPage(next),
            onPageSizeChange: (size: number) => {
              setPageSize(size)
              setPage(1)
            },
          }}
        />
      )}
    </SectionCard>
  )
}
