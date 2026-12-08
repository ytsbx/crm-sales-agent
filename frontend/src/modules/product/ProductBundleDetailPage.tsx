import { useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, InputNumber, Modal, Table, Tag, Toast } from '@douyinfe/semi-ui'

import { ApiError } from '../../shared/api/client'
import { getProductBundle, updateSku, type BundleComponent, type ProductBundle } from '../../shared/api/product'
import { usePermissions } from '../../shared/hooks/permissions'
import { useTabLabel } from '../../shared/hooks/useTabLabel'
import DetailHeader from '../../shared/components/DetailHeader'
import EmptyState from '../../shared/components/EmptyState'
import SectionCard from '../../shared/components/SectionCard'
import { bundleQuantityText } from './bundle-shared'
import './product-bundle-catalog.css'

/**
 * 组合套装详情页。
 *
 * 原来它挂在产品中心列表右侧的 SideSheet 里：列表被压到只剩一半，详情又只能
 * 在 560 宽里从上往下堆，看起来像“附属抽屉”。套装本身是一个独立 SKU，
 * 有编码、状态、价格和组成，应该和产品详情一样有自己的页面和页签。
 */
export default function ProductBundleDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { can } = usePermissions()
  const canManage = can('product:manage')
  const canManagePrice = can('price:manage')
  const bundleId = Number(id)
  const validId = Number.isInteger(bundleId) && bundleId > 0
  const [editVisible, setEditVisible] = useState(false)
  const [editWeight, setEditWeight] = useState<number | null>(null)
  const [editVolume, setEditVolume] = useState<number | null>(null)

  const query = useQuery({
    queryKey: ['product-bundle', bundleId],
    queryFn: () => getProductBundle(bundleId),
    enabled: validId,
  })
  const bundle = query.data
  useTabLabel(bundle?.name || bundle?.sku_code)

  const editMutation = useMutation({
    mutationFn: () => {
      if (!bundle) throw new Error('请选择组合套装')
      return updateSku(bundle.id, {
        weight: editWeight,
        unit_package_volume: editVolume,
        expected_fields: {
          weight: bundle.weight == null ? null : String(bundle.weight),
          unit_package_volume: bundle.unit_package_volume == null ? null : String(bundle.unit_package_volume),
        },
      })
    },
    onSuccess: (updated) => {
      Toast.success('套装资料已保存')
      queryClient.setQueryData<ProductBundle>(['product-bundle', bundleId], (current) => (
        current ? { ...current, ...updated } : current
      ))
      setEditVisible(false)
      void queryClient.invalidateQueries({ queryKey: ['product-bundle-catalog'] })
      void queryClient.invalidateQueries({ queryKey: ['product-bundles'] })
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  if (query.isLoading) return <div className="page-container">加载中…</div>

  const missing = query.error instanceof ApiError && query.error.status === 404
  if (query.isError && !missing) {
    return (
      <div className="page-container">
        <EmptyState
          title="组合套装详情加载失败"
          hint={query.error.message}
          action={<Button loading={query.isFetching} onClick={() => void query.refetch()}>重新加载</Button>}
        />
      </div>
    )
  }
  if (missing || !bundle) {
    return (
      <div className="page-container">
        <EmptyState
          title="组合套装不存在或已下线"
          hint="可能是链接里的套装编号有误，或这条套装已从产品库移除；回组合套装列表重新选择即可。"
        />
        <div style={{ display: 'flex', justifyContent: 'center', paddingBottom: 24 }}>
          <Button type="primary" theme="solid" onClick={() => navigate('/products?tab=bundles')}>
            返回组合套装
          </Button>
        </div>
      </div>
    )
  }

  const openEdit = () => {
    setEditWeight(bundle.weight ?? null)
    setEditVolume(bundle.unit_package_volume ?? null)
    setEditVisible(true)
  }

  const openComponent = (component: BundleComponent) => {
    navigate(component.product_id
      ? `/products/${component.product_id}`
      : `/products?keyword=${encodeURIComponent(component.code)}`)
  }

  const componentColumns = [
    {
      title: '组成商品',
      dataIndex: 'name',
      width: '58%',
      align: 'left' as const,
      render: (_: unknown, record: BundleComponent) => (
        <div className="bundle-component-cell">
          <span className="bundle-component-cell-name">
            {record.name || record.code}
            {!record.product_id && <Tag color="orange">未匹配</Tag>}
          </span>
          {record.name && record.name !== record.code && (
            <span className="bundle-component-cell-code">{record.code}</span>
          )}
        </div>
      ),
    },
    {
      title: '数量',
      dataIndex: 'quantity',
      width: '18%',
      align: 'left' as const,
      render: (value: string, record: BundleComponent) => (
        <span className="bundle-quantity-pill">× {bundleQuantityText(value)}{record.unit ? ` ${record.unit}` : ''}</span>
      ),
    },
    {
      title: '',
      width: '24%',
      align: 'right' as const,
      render: (_: unknown, record: BundleComponent) => (
        <span className="bundle-component-action">
          {record.product_id ? '查看产品' : '按编码搜索'} <span aria-hidden>→</span>
        </span>
      ),
    },
  ]

  return (
    <div className="page-container bundle-detail-page">
      <DetailHeader
        title={bundle.name || bundle.sku_code}
        tags={(
          <Tag color={bundle.status === 'active' ? 'green' : 'grey'}>
            {bundle.status === 'active' ? '可用' : '停用'}
          </Tag>
        )}
        meta={(
          <>
            <span>套装编码：{bundle.sku_code}</span>
            <span>
              所属产品：
              {bundle.product_id ? (
                <Link to={`/products/${bundle.product_id}`} className="bundle-detail-parent-link">
                  {bundle.product_name || `产品编号 ${bundle.product_id}`}
                </Link>
              ) : '未关联'}
            </span>
          </>
        )}
        extra={canManage && (
          <Button type="primary" theme="outline" onClick={openEdit}>编辑套装</Button>
        )}
      >
        <Link
          className="bundle-detail-price-link"
          to={`/prices?tab=${canManagePrice ? 'costs' : 'business-prices'}&sku_id=${bundle.id}`}
        >
          {canManagePrice ? '前往价格中心维护成本与售价' : '前往价格中心查看出厂价与建议零售价'}
        </Link>
      </DetailHeader>

      <div className="bundle-page-stats">
        <div className="bundle-page-stat">
          <span>整套重量</span>
          <strong className={bundle.weight == null ? 'is-empty' : ''}>
            {bundle.weight == null ? '未维护' : `${bundle.weight} kg`}
          </strong>
        </div>
        <div className="bundle-page-stat">
          <span>包装体积</span>
          <strong className={bundle.unit_package_volume == null ? 'is-empty' : ''}>
            {bundle.unit_package_volume == null ? '未维护' : `${bundle.unit_package_volume} m³`}
          </strong>
        </div>
        <div className="bundle-page-stat">
          <span>组成商品</span>
          <strong>{bundle.components.length} 种</strong>
        </div>
      </div>

      <SectionCard
        title="套装组成"
        extra={<span className="bundle-section-total">{bundle.components.length} 种商品</span>}
      >
        <Table<BundleComponent>
          className="bundle-component-table"
          columns={componentColumns}
          dataSource={bundle.components}
          rowKey="code"
          pagination={false}
          onRow={(record?: BundleComponent) => ({
            onClick: () => { if (record) openComponent(record) },
            style: { cursor: 'pointer' },
          })}
          empty={(
            <div className="bundle-page-empty">
              聚水潭没有返回这个套装的组成明细
            </div>
          )}
        />
      </SectionCard>

      <Modal
        width={520}
        title="编辑套装"
        visible={editVisible}
        onCancel={() => setEditVisible(false)}
        onOk={() => {
          if (editWeight != null && editWeight < 0.001) {
            Toast.warning('整套重量必须大于 0')
            return
          }
          if (editVolume != null && editVolume < 0) {
            Toast.warning('包装体积不能为负数')
            return
          }
          editMutation.mutate()
        }}
        confirmLoading={editMutation.isPending}
        okText="保存"
      >
        <div className="form-cards">
          <section className="form-card">
            <div className="form-card-title">套装资料</div>
            <div className="form-card-grid">
              <div>
                <div className="form-field-label">整套重量（kg）</div>
                <InputNumber
                  style={{ width: '100%' }}
                  min={0.001}
                  max={999999999.999}
                  step={0.001}
                  precision={3}
                  value={editWeight ?? undefined}
                  placeholder="未维护"
                  onChange={(value) => setEditWeight(value === '' || value == null ? null : Number(value))}
                />
              </div>
              <div>
                <div className="form-field-label">包装体积（m³）</div>
                <InputNumber
                  style={{ width: '100%' }}
                  min={0}
                  max={99999999.9999}
                  step={0.0001}
                  precision={4}
                  value={editVolume ?? undefined}
                  placeholder="未维护"
                  onChange={(value) => setEditVolume(value === '' || value == null ? null : Number(value))}
                />
              </div>
              <div className="form-tip full">
                名称、编码和组成由聚水潭维护；这里只维护整套重量和包装体积。
              </div>
            </div>
          </section>
        </div>
      </Modal>
    </div>
  )
}
