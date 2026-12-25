import { skuCodeLabel } from './skuCodeLabel'
import { useState } from 'react'
import { displayName } from '../../shared/display-name'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Dropdown, Spin, Tag } from '@douyinfe/semi-ui'
import { IconApps } from '@douyinfe/semi-icons'
import { api } from '../../shared/api/client'
import { formatUnitPrice } from '../../shared/components/money'
import type { PageResult, Sku } from '../../shared/types'
import { usePermissions } from '../../shared/hooks/permissions'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'
import SkuImageCell from './SkuImageCell'
import { listBusinessFilesBatch } from '../../shared/api/file'
import { bundleQuantityText } from './bundle-shared'

interface Bundle extends Sku {
  sale_price: string | number | null
  factory_cost: string | number | null
  price_issue?: 'conflict' | 'invalid' | null
  components: { code: string; quantity: string; sku_id: number | null; product_id: number | null; name: string | null; unit: string | null }[]
}

export default function ProductBundlesPanel({ productId, bundleId, onImages }: {
  productId: number
  bundleId?: number
  onImages: (sku: Sku) => void
}) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const { can } = usePermissions()
  const currentPage = bundleId ? 1 : page
  const query = useQuery({
    queryKey: ['product-bundles', productId, currentPage, pageSize, bundleId],
    queryFn: () => api.get<PageResult<Bundle>>(`/products/${productId}/bundles`, {
      page: currentPage, page_size: pageSize, bundle_id: bundleId,
    }),
  })
  const skuIds = (query.data?.items ?? []).map((row) => row.id)
  const imagesQuery = useQuery({
    queryKey: ['sku-images', skuIds.join(',')],
    queryFn: () => listBusinessFilesBatch('sku', skuIds),
    enabled: skuIds.length > 0,
  })
  return <SectionCard title={<span className="ds-head"><span className="ds-icon tone-blue"><IconApps size="small" /></span><span className="ds-head-title">关联组合套装</span></span>} className="product-bundles-panel" extra={bundleId
    ? <Link className="crm-text-action" to={`/products/${productId}?tab=bundles`}>查看全部套装</Link>
    : query.data && <span className="bundle-total">共 {query.data.total} 个套装</span>}>
    {query.isError ? <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
      : query.isLoading ? <div className="bundle-empty" role="status"><Spin />正在读取套装…</div>
      : !query.data?.items.length ? <div className="bundle-empty">{bundleId ? '这个套装已下线或不再关联当前产品' : '暂无已同步的关联套装'}</div>
      : <>
        <div className="bundle-list">
          {query.data.items.map((row) => {
            const images = (imagesQuery.data?.[row.id] ?? []).filter((image) => (image.mime_type ?? '').toLowerCase().startsWith('image/'))
            return <article className="bundle-card" key={row.id} aria-label={row.name || skuCodeLabel(row)} data-bundle-code={row.sku_code}>
            <div className="bundle-card-head">
              <div className="bundle-card-heading">
                <div className="bundle-card-title">
                  <span className={`ds-icon tone-${row.status === 'active' ? 'blue' : 'gray'}`}><IconApps size="small" /></span>
                  <h3>{displayName(row.name) || skuCodeLabel(row)}</h3>
                  <Tag color={row.status === 'active' ? 'green' : 'grey'}>{row.status === 'active' ? '可用' : '不可用'}</Tag>
                </div>
                <div className="bundle-card-meta">
                  <span>套装编码 {skuCodeLabel(row)}</span>
                  {row.product_name && <span>所属产品 <Link to={`/products/${row.product_id}`}>{displayName(row.product_name)}</Link></span>}
                </div>
              </div>
              <div className="bundle-card-actions">
                <Dropdown trigger="click" position="bottomRight" render={<Dropdown.Menu>
                  <Dropdown.Item onClick={() => onImages(row)}>图片资料</Dropdown.Item>
                  <Dropdown.Item><Link to={`/prices?tab=${can('price:manage') ? 'costs' : 'business-prices'}&sku_id=${row.id}`}>价格中心</Link></Dropdown.Item>
                </Dropdown.Menu>}><button type="button" className="crm-text-action" aria-label={`更多操作：${row.name || skuCodeLabel(row)}`}>更多</button></Dropdown>
              </div>
            </div>
            <div className="bundle-card-body">
              <div className="bundle-card-summary">
              <div className="bundle-image-list" aria-label="套装全部图片">
                {row.source_image_url && <button type="button" className="bundle-source-image" onClick={() => onImages(row)} aria-label={`查看套装图片：${row.name || skuCodeLabel(row)}`}>
                  <img src={row.source_image_url} alt={row.name || skuCodeLabel(row)} loading="lazy" referrerPolicy="no-referrer" />
                </button>}
                {images.map((image) => <div className="bundle-image-item" key={image.id}>
                  <SkuImageCell images={[image]} onClick={() => onImages(row)} size={144} fit="contain" />
                  <div className="bundle-image-caption" title={image.file_name}>{image.file_name}</div>
                </div>)}
                {!row.source_image_url && !images.length && <div className="bundle-card-image">
                  <SkuImageCell images={[]} onClick={() => onImages(row)} size={60} />
                  <span style={{ fontSize: 12, fontWeight: 600 }}>{imagesQuery.isError ? '图片未读取' : imagesQuery.isLoading ? '读取中…' : '暂无图片'}</span>
                </div>}
              </div>
              <div className="bundle-card-facts">
                <dl className="bundle-card-metrics">
                  <div><dt>基本售价</dt><dd className={row.sale_price == null ? 'is-empty' : undefined}>{row.sale_price == null ? '未维护' : formatUnitPrice(row.sale_price, 'CNY')}</dd></div>
                  {can('price:manage') && <div><dt>出厂价</dt><dd className={row.factory_cost == null ? 'is-empty' : undefined}>{row.factory_cost == null ? '未维护' : formatUnitPrice(row.factory_cost, 'CNY')}</dd></div>}
                  {row.unit_net_weight != null && <div><dt>{row.computed_net ? '组合净重（合计）' : '组合净重'}</dt><dd>{Number(row.unit_net_weight)} kg</dd></div>}
                  {row.weight != null && <div><dt>聚水潭套装重量</dt><dd className={row.weight == null ? 'is-empty' : undefined}>{row.weight == null ? '未维护' : `${row.weight} kg`}</dd></div>}
                  <div><dt>包装体积</dt><dd className={row.unit_package_volume == null ? 'is-empty' : undefined}>{row.unit_package_volume == null ? '未维护' : `${row.unit_package_volume} m³`}</dd></div>
                </dl>
                {row.price_issue && <p className="bundle-card-remark">{row.price_issue === 'conflict' ? '当前价格版本有冲突，请在价格中心核对' : '当前价格币种异常，请在价格中心核对'}</p>}
                {row.jst_remark && <p className="bundle-card-remark"><strong>聚水潭备注</strong> {row.jst_remark}</p>}
              </div>
              </div>
              <div className="bundle-components-heading">套装组成 <span>{row.components.length} 种商品</span></div>
              <ul className="bundle-components">
                {row.components.map((item) => {
                  const href = item.product_id
                    ? `/products/${item.product_id}?sku=${encodeURIComponent(item.code)}`
                    : `/products?keyword=${encodeURIComponent(item.code)}`
                  return <li className="bundle-component" key={item.code}>
                    <Link
                      className="bundle-component-link"
                      to={href}
                      title={`查看 SKU：${item.name || item.code}`}
                    >
                      <div className="bundle-component-copy">
                        <span>{displayName(item.name) || item.code}</span>
                        {item.name && <span className="bundle-component-code">{item.code}</span>}
                        {!item.product_id && <em>资料尚不可用</em>}
                      </div>
                      <span className="bundle-component-quantity">× {bundleQuantityText(item.quantity)}{item.unit ? ` ${item.unit}` : ''}</span>
                    </Link>
                  </li>
                })}
              </ul>
            </div>
          </article>})}
        </div>
        {!bundleId && <div className="bundle-pagination"><AppPagination page={page} pageSize={pageSize} total={query.data.total}
          onPageChange={setPage} onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} /></div>}
      </>}

  </SectionCard>
}
