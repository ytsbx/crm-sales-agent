import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Pagination, Select, SideSheet, Spin, Table, Tag } from '@douyinfe/semi-ui'

import { listProductBundles, type ProductBundle } from '../../shared/api/product'
import { emptyText } from '../../shared/hooks/emptyText'
import SectionCard from '../../shared/components/SectionCard'
import StatusDot from '../../shared/components/StatusDot'
import './product-bundle-catalog.css'

const quantityText = (value: string) =>
  value.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')

function BundleCover({ bundle, size = 44 }: { bundle: ProductBundle; size?: number }) {
  return (
    <span className="product-thumb" style={{ width: size, height: size }} aria-hidden>
      <svg className="product-thumb-placeholder" viewBox="0 0 24 24" fill="none"
        stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 8l-9-5-9 5 9 5 9-5z" />
        <path d="M3 8v8l9 5 9-5V8" />
        <path d="M12 13v8" />
      </svg>
      {bundle.source_image_url && (
        <img
          src={bundle.source_image_url}
          alt=""
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={(event) => { event.currentTarget.style.display = 'none' }}
        />
      )}
    </span>
  )
}

/**
 * 产品中心的「组合套装」清单。
 *
 * 套装不是某个产品的规格：一个套装可能由多个产品组成，挂在任意一个产品详情里
 * 都会让其他参与产品找不到它。所以这里按套装 SKU 独立列出，产品详情只保留
 * “这个产品关联了哪些套装”的入口。
 */
export default function ProductBundleCatalogPanel() {
  const [keywordInput, setKeywordInput] = useState('')
  const [keyword, setKeyword] = useState('')
  const [status, setStatus] = useState<string | undefined>(undefined)
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(20)
  const [selected, setSelected] = useState<ProductBundle | null>(null)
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
            <span className="product-cell-name" title={record.name || text}>{record.name || record.sku_code}</span>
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
        const preview = record.components.slice(0, 2).map((item) => item.name || item.code).join('、')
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
        <button type="button" className="crm-text-action" onClick={() => setSelected(record)}>
          查看
        </button>
      ),
    },
  ]

  return (
    <>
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
                theme="borderless"
                type="tertiary"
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
                  const preview = record.components.slice(0, 2).map((item) => item.name || item.code).join('、')
                  return (
                    <button
                      type="button"
                      className="bundle-catalog-card"
                      key={record.id}
                      onClick={() => setSelected(record)}
                    >
                      <BundleCover bundle={record} size={56} />
                      <span className="bundle-catalog-card-body">
                        <span className="bundle-catalog-card-head">
                          <span className="bundle-catalog-card-title">{record.name || record.sku_code}</span>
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
                <Pagination
                  total={total}
                  currentPage={page}
                  pageSize={pageSize}
                  showSizeChanger={false}
                  onPageChange={(next: number) => setPage(next)}
                />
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
              onClick: () => { if (record) setSelected(record) },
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

      <SideSheet
        className="bundle-detail-sheet"
        placement="right"
        width={560}
        style={{ maxWidth: '100vw' }}
        visible={selected !== null}
        onCancel={() => setSelected(null)}
        title={selected ? (selected.name || selected.sku_code) : '组合套装'}
        footer={selected?.product_id ? (
          <Link className="bundle-detail-maintain" to={`/products/${selected.product_id}`}>
            去所属产品维护<span aria-hidden>→</span>
          </Link>
        ) : null}
      >
        {selected && (
          <div className="bundle-detail">
            <div className="bundle-detail-hero">
              <BundleCover bundle={selected} size={128} />
              <div className="bundle-detail-summary">
                <Tag color={selected.status === 'active' ? 'green' : 'grey'}>
                  {selected.status === 'active' ? '可用' : '停用'}
                </Tag>
                <div className="bundle-detail-code">套装编码 {selected.sku_code}</div>
                <div className="bundle-detail-parent">
                  所属产品：
                  {selected.product_id
                    ? <Link to={`/products/${selected.product_id}`}>{selected.product_name || `产品编号 ${selected.product_id}`}</Link>
                    : '未关联'}
                </div>
              </div>
            </div>

            <div className="bundle-detail-metrics">
              <div>
                <span>整套重量</span>
                <strong className={selected.weight == null ? 'is-empty' : ''}>
                  {selected.weight == null ? '未维护' : `${selected.weight} kg`}
                </strong>
              </div>
              <div>
                <span>包装体积</span>
                <strong className={selected.unit_package_volume == null ? 'is-empty' : ''}>
                  {selected.unit_package_volume == null ? '未维护' : `${selected.unit_package_volume} m³`}
                </strong>
              </div>
              <div>
                <span>组成商品</span>
                <strong>{selected.components.length} 种</strong>
              </div>
            </div>

            <section className="bundle-detail-section">
              <div className="bundle-detail-section-head">
                <h3>套装组成</h3>
                <span>整套重量、包装体积独立维护</span>
              </div>
              {selected.components.length === 0 ? (
                <div className="bundle-detail-empty">聚水潭没有返回这个套装的组成明细</div>
              ) : (
                <ul className="bundle-detail-components">
                  {selected.components.map((item) => (
                    <li className="bundle-detail-component" key={item.code}>
                      <div className="bundle-detail-component-copy">
                        {item.product_id
                          ? <Link to={`/products/${item.product_id}`}>{item.name || item.code}</Link>
                          : <span>{item.name || item.code}</span>}
                        {item.name && item.name !== item.code && <span>{item.code}</span>}
                      </div>
                      <span className="bundle-detail-quantity">
                        × {quantityText(item.quantity)}{item.unit ? ` ${item.unit}` : ''}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        )}
      </SideSheet>
    </>
  )
}
