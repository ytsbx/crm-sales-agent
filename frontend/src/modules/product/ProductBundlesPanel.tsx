import { useState } from 'react'
import { displayName } from '../../shared/display-name'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Dropdown, Popconfirm, Spin, Tag, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { PageResult, Sku } from '../../shared/types'
import { usePermissions } from '../../shared/hooks/permissions'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'
import SkuImageCell from './SkuImageCell'
import { deleteFile, listBusinessFilesBatch } from '../../shared/api/file'

interface Bundle extends Sku {
  components: { code: string; quantity: string; sku_id: number | null; product_id: number | null; name: string | null; unit: string | null }[]
}

export default function ProductBundlesPanel({ productId, onEdit, onImages, onToggle }: {
  productId: number; onEdit: (sku: Sku) => void; onImages: (sku: Sku) => void
  onToggle: (sku: Sku) => void
}) {
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const canManageImages = can('product:manage') && can('file:manage')
  const removeImage = useMutation({
    mutationFn: ({ fileId }: { fileId: number; skuId: number }) => deleteFile(fileId),
    onSuccess: (_, target) => {
      Toast.success('图片已删除')
      void queryClient.invalidateQueries({ queryKey: ['sku-images'] })
      void queryClient.invalidateQueries({ queryKey: ['business-files', 'sku', target.skuId] })
    },
    onError: (error: Error) => Toast.error(error.message || '删除失败'),
  })
  const query = useQuery({
    queryKey: ['product-bundles', productId, page, pageSize],
    queryFn: () => api.get<PageResult<Bundle>>(`/products/${productId}/bundles`, { page, page_size: pageSize }),
  })
  const skuIds = (query.data?.items ?? []).map((row) => row.id)
  const imagesQuery = useQuery({
    queryKey: ['sku-images', skuIds.join(',')],
    queryFn: () => listBusinessFilesBatch('sku', skuIds),
    enabled: skuIds.length > 0,
  })
  return <SectionCard title="关联组合套装" className="product-bundles-panel" extra={query.data && <span className="bundle-total">共 {query.data.total} 个套装</span>}>
    <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginBottom: 16 }}>
      包含本产品的套装及本产品名下的套装。整套重量、包装体积独立维护。
    </div>
    {query.isError ? <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
      : query.isLoading ? <div className="bundle-empty" role="status"><Spin />正在读取套装…</div>
      : !query.data?.items.length ? <div className="bundle-empty">还没有已同步的相关套装</div>
      : <>
        <div className="bundle-list">
          {query.data.items.map((row) => {
            const images = (imagesQuery.data?.[row.id] ?? []).filter((image) => (image.mime_type ?? '').toLowerCase().startsWith('image/'))
            return <article className="bundle-card" key={row.id} aria-label={row.name || row.sku_code} data-bundle-code={row.sku_code}>
            <div className="bundle-card-head">
              <div className="bundle-card-heading">
                <div className="bundle-card-title">
                  <h3>{displayName(row.name) || row.sku_code}</h3>
                  <Tag color={row.status === 'active' ? 'green' : 'grey'}>{row.status === 'active' ? '可用' : '不可用'}</Tag>
                </div>
                <div className="bundle-card-meta">
                  <span>套装编码 {row.sku_code}</span>
                  <span>整套重量 {row.weight == null ? '未维护' : `${row.weight} kg`}</span>
                  <span>包装体积 {row.unit_package_volume == null ? '未维护' : `${row.unit_package_volume} m³`}</span>
                </div>
              </div>
              <div className="bundle-card-actions">
                {can('product:manage') && <button type="button" className="crm-text-action" onClick={() => onEdit(row)}>维护资料</button>}
                <Dropdown trigger="click" position="bottomRight" render={<Dropdown.Menu>
                  <Dropdown.Item onClick={() => onImages(row)}>图片资料</Dropdown.Item>
                  {can('price:manage') && <Dropdown.Item><Link to={`/prices?tab=costs&sku_id=${row.id}`}>价格中心</Link></Dropdown.Item>}
                </Dropdown.Menu>}><button type="button" className="crm-text-action" aria-label={`更多操作：${row.name || row.sku_code}`}>更多</button></Dropdown>
                {can('product:manage') && !(row.jst_id || row.jst_bundle_code) && <Popconfirm title={`确认${row.status === 'active' ? '停用' : '启用'}套装「${row.name || row.sku_code}」？`} onConfirm={() => onToggle(row)}>
                  <button type="button" className="crm-text-action">{row.status === 'active' ? '停用' : '启用'}</button>
                </Popconfirm>}
              </div>
            </div>
            <div className="bundle-card-body">
              <div className="bundle-image-list" aria-label="套装全部图片">
                {row.source_image_url && <button type="button" className="bundle-source-image" onClick={() => onImages(row)} aria-label={`查看套装图片：${row.name || row.sku_code}`}>
                  <img src={row.source_image_url} alt={row.name || row.sku_code} loading="lazy" referrerPolicy="no-referrer" />
                </button>}
                {images.map((image) => <div className="bundle-image-item" key={image.id}>
                  <SkuImageCell images={[image]} onClick={() => onImages(row)} size={144} fit="contain" />
                  <div className="bundle-image-caption" title={image.file_name}>{image.file_name}</div>
                  {canManageImages && <Popconfirm title="删除这张图片？" content="删除后不可恢复" onConfirm={() => removeImage.mutate({ fileId: image.id, skuId: row.id })}>
                    <button type="button" className="crm-text-action bundle-image-delete" disabled={removeImage.isPending}>删除</button>
                  </Popconfirm>}
                </div>)}
                {!row.source_image_url && !images.length && <div className="bundle-card-image">
                  <SkuImageCell images={[]} canWrite={canManageImages} onClick={() => onImages(row)} size={60} />
                  <span style={{ fontSize: 12, fontWeight: 600 }}>{imagesQuery.isError ? '图片未读取' : imagesQuery.isLoading ? '读取中…' : '暂无图片'}</span>
                </div>}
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
                      <span className="bundle-component-quantity">× {item.quantity.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')}{item.unit ? ` ${item.unit}` : ''}</span>
                    </Link>
                  </li>
                })}
              </ul>
            </div>
          </article>})}
        </div>
        <div className="bundle-pagination"><AppPagination page={page} pageSize={pageSize} total={query.data.total}
          onPageChange={setPage} onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} /></div>
      </>}

  </SectionCard>
}
