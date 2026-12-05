import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Button, Dropdown, Popconfirm, Table, Tag } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { PageResult, Sku } from '../../shared/types'
import { usePermissions } from '../../shared/hooks/permissions'
import SectionCard from '../../shared/components/SectionCard'

interface Bundle extends Sku {
  components: { code: string; quantity: string; sku_id: number | null; product_id: number | null; name: string | null; unit: string | null }[]
}

export default function ProductBundlesPanel({ productId, onEdit, onImages, onMaster, onToggle }: {
  productId: number; onEdit: (sku: Sku) => void; onImages: (sku: Sku) => void
  onMaster: (sku: Sku) => void; onToggle: (sku: Sku) => void
}) {
  const [page, setPage] = useState(1)
  const { can } = usePermissions()
  const query = useQuery({
    queryKey: ['product-bundles', productId, page],
    queryFn: () => api.get<PageResult<Bundle>>(`/products/${productId}/bundles`, { page, page_size: 20 }),
  })
  return <SectionCard title="关联组合套装" extra={<span style={{ color: 'var(--crm-text-3)', fontSize: 12 }}>展开查看组成商品与数量</span>}>
    <div style={{ color: 'var(--crm-text-3)', fontSize: 12, marginBottom: 16 }}>
      包含本产品的套装及本产品名下的套装。整套重量、包装体积独立维护。
    </div>
    {query.isError ? <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button> : <Table<Bundle>
      rowKey="id" loading={query.isLoading} dataSource={query.data?.items ?? []}
      empty="还没有已同步的相关套装"
      columns={[
        { title: '套装名称 / 编码', width: 300, align: 'left', render: (_: unknown, row: Bundle) => <div>
          <div style={{ fontWeight: 500 }}>{row.name || row.sku_code}</div>
          <div style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 4 }}>{row.sku_code}</div>
        </div> },
        { title: '组成', width: 100, render: (_: unknown, row: Bundle) => `${row.components.length} 种商品` },
        { title: '整套重量', width: 120, render: (_: unknown, row: Bundle) => row.weight == null ? '未维护' : `${row.weight} kg` },
        { title: '包装体积', width: 140, render: (_: unknown, row: Bundle) => row.unit_package_volume == null ? '未维护' : `${row.unit_package_volume} m³` },
        { title: '状态', width: 80, render: (_: unknown, row: Bundle) => <Tag color={row.status === 'active' ? 'green' : 'grey'}>{row.status === 'active' ? '可用' : '不可用'}</Tag> },
        { title: '操作', width: 200, render: (_: unknown, row: Bundle) => <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
          {can('product:manage') && <button type="button" className="crm-text-action" onClick={() => onEdit(row)}>维护资料</button>}
          <Dropdown trigger="click" position="bottomRight" render={<Dropdown.Menu>
            <Dropdown.Item onClick={() => onMaster(row)}>来源与确认</Dropdown.Item>
            <Dropdown.Item onClick={() => onImages(row)}>图片资料</Dropdown.Item>
            {can('price:manage') && <Dropdown.Item><Link to={`/prices?tab=costs&sku_id=${row.id}`}>价格中心</Link></Dropdown.Item>}
          </Dropdown.Menu>}><button type="button" className="crm-text-action">更多</button></Dropdown>
          {can('product:manage') && !(row.jst_id || row.jst_bundle_code) && <Popconfirm title={`确认${row.status === 'active' ? '停用' : '启用'}套装「${row.name || row.sku_code}」？`} onConfirm={() => onToggle(row)}>
            <button type="button" className="crm-text-action">{row.status === 'active' ? '停用' : '启用'}</button>
          </Popconfirm>}
        </div> },
      ]}
      expandedRowRender={(row?: Bundle) => row && <div style={{ padding: '8px 24px', textAlign: 'left' }}>
        {row.components.map((item) => <div key={item.code} style={{ display: 'flex', gap: 16, padding: '10px 0', borderBottom: '1px solid var(--crm-border)', flexWrap: 'wrap' }}>
          <span style={{ flex: '1 1 240px' }}>{item.product_id
            ? <Link to={`/products/${item.product_id}`}>{item.name || item.code}</Link>
            : <span>{item.code} <span style={{ color: 'var(--crm-text-3)' }}>（资料尚不可用）</span></span>}
            {item.name && <span style={{ marginLeft: 12, color: 'var(--crm-text-3)', fontSize: 12 }}>{item.code}</span>}
          </span>
          <span>× {item.quantity.replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')}{item.unit ? ` ${item.unit}` : ''}</span>
        </div>)}
      </div>}
      scroll={{ x: 1000 }}
      pagination={{ currentPage: page, pageSize: 20, total: query.data?.total ?? 0, onPageChange: setPage }}
    />}
  </SectionCard>
}
