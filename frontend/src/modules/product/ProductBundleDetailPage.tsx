import { Navigate, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button } from '@douyinfe/semi-ui'

import { ApiError } from '../../shared/api/client'
import { getProductBundle } from '../../shared/api/product'
import EmptyState from '../../shared/components/EmptyState'

export default function ProductBundleDetailPage() {
  const { id } = useParams()
  const bundleId = Number(id)
  const validId = Number.isSafeInteger(bundleId) && bundleId > 0
  const query = useQuery({
    queryKey: ['product-bundle', bundleId],
    queryFn: () => getProductBundle(bundleId),
    enabled: validId,
  })
  if (query.data) {
    return <Navigate replace to={`/products/${query.data.product_id}?bundle=${bundleId}`} />
  }
  if (query.isLoading) return <div className="page-container" role="status">正在打开组合套装…</div>
  const missing = !validId || (query.error instanceof ApiError && query.error.status === 404)
  return <div className="page-container">
    <EmptyState
      title={missing ? '组合套装不存在或已下线' : '读取组合套装失败'}
      hint={missing ? '可返回产品中心重新查询。' : query.error?.message}
      action={query.isError && !missing ? <Button onClick={() => void query.refetch()}>重新加载</Button> : undefined}
    />
  </div>
}
