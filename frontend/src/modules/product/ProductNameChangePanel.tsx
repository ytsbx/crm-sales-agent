import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Pagination, Popconfirm, Spin, Tag, Toast } from '@douyinfe/semi-ui'

import {
  listProductNameChanges,
  resolveProductNameChange,
} from '../../shared/api/product'
import { formatBeijingTime } from '../../shared/beijing-time'
import SectionCard from '../../shared/components/SectionCard'
import './product-name-change.css'

export default function ProductNameChangePanel() {
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const query = useQuery({
    queryKey: ['product-name-changes', page],
    queryFn: () => listProductNameChanges({ page, page_size: 20, status: 'pending' }),
  })
  const resolve = useMutation({
    mutationFn: ({ id, resolution }: { id: number; resolution: 'use_external' | 'keep_local' }) =>
      resolveProductNameChange(id, { resolution }),
    onSuccess: (_, variables) => {
      Toast.success(variables.resolution === 'use_external' ? '已采用聚水潭名称' : '已保留 CRM 名称')
      // 处理掉当前页最后一条时回到上一页，避免停在空白页。
      if (rows.length === 1 && page > 1) setPage(page - 1)
      void queryClient.invalidateQueries({ queryKey: ['product-name-changes'] })
      void queryClient.invalidateQueries({ queryKey: ['product-name-change-count'] })
      void queryClient.invalidateQueries({ queryKey: ['products'] })
      void queryClient.invalidateQueries({ queryKey: ['product-bundle-catalog'] })
    },
    onError: (error: Error) => Toast.error(error.message || '处理失败'),
  })

  const rows = query.data?.items ?? []
  return (
    <SectionCard
      title="聚水潭改名待确认"
      extra={query.data ? <span className="name-change-total">共 {query.data.total} 条</span> : undefined}
    >
      <p className="name-change-intro">
        聚水潭改名不会直接覆盖 CRM。采用聚水潭后，CRM 名称立即更新；保留 CRM 后，聚水潭再报同一个名字也不会重复提醒。
      </p>
      {query.isError ? (
        <div className="name-change-empty">
          <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
        </div>
      ) : query.isLoading ? (
        <div className="name-change-empty" role="status"><Spin />正在读取名称变更…</div>
      ) : !rows.length ? (
        <div className="name-change-empty">没有待确认的名称变更</div>
      ) : (
        <>
          <div className="name-change-list">
            {rows.map((row) => (
              <article className="name-change-card" key={row.id}>
                <div className="name-change-head">
                  <div className="name-change-object">
                    <Tag color={row.entity_type === 'product' ? 'blue' : 'cyan'} size="small">
                      {row.entity_type === 'product' ? '产品' : 'SKU'}
                    </Tag>
                    <strong>{row.product_name || `产品 编号${row.product_id}`}</strong>
                    {row.entity_code && <span className="name-change-code">{row.entity_code}</span>}
                  </div>
                  <span className="name-change-time">{formatBeijingTime(row.created_at)}</span>
                </div>
                <div className="name-change-diff">
                  <div className="name-change-side">
                    <span>CRM 当前</span>
                    <strong>{row.local_name}</strong>
                  </div>
                  <span className="name-change-arrow" aria-hidden>→</span>
                  <div className="name-change-side is-external">
                    <span>聚水潭新名称</span>
                    <strong>{row.external_name}</strong>
                  </div>
                </div>
                <div className="name-change-actions">
                  <Popconfirm
                    title="采用聚水潭名称？"
                    content={`CRM 名称会改成「${row.external_name}」。`}
                    onConfirm={() => resolve.mutate({ id: row.id, resolution: 'use_external' })}
                  >
                    <Button
                      type="primary"
                      theme="outline"
                      size="small"
                      loading={resolve.isPending && resolve.variables?.id === row.id && resolve.variables?.resolution === 'use_external'}
                    >
                      采用聚水潭
                    </Button>
                  </Popconfirm>
                  <Popconfirm
                    title="保留 CRM 名称？"
                    content={`CRM 继续使用「${row.local_name}」，本次不再提醒。`}
                    onConfirm={() => resolve.mutate({ id: row.id, resolution: 'keep_local' })}
                  >
                    <Button
                      theme="borderless"
                      size="small"
                      loading={resolve.isPending && resolve.variables?.id === row.id && resolve.variables?.resolution === 'keep_local'}
                    >
                      保留 CRM
                    </Button>
                  </Popconfirm>
                </div>
              </article>
            ))}
          </div>
          {(query.data?.total ?? 0) > 20 && (
            <div className="name-change-pagination">
              <Pagination
                currentPage={page}
                pageSize={20}
                total={query.data?.total ?? 0}
                onPageChange={setPage}
              />
            </div>
          )}
        </>
      )}
    </SectionCard>
  )
}
