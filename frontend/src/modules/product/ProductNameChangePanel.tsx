import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Popconfirm, Spin, Tag, Toast } from '@douyinfe/semi-ui'

import {
  listProductNameChanges,
  resolveProductNameChange,
} from '../../shared/api/product'
import { formatBeijingTime } from '../../shared/beijing-time'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'
import './product-name-change.css'

export default function ProductNameChangePanel() {
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const query = useQuery({
    queryKey: ['product-name-changes', page, pageSize],
    queryFn: () => listProductNameChanges({ page, page_size: pageSize, status: 'pending' }),
  })
  const resolve = useMutation({
    mutationFn: (id: number) => resolveProductNameChange(id, { resolution: 'use_external' }),
    onSuccess: () => {
      Toast.success('已采用聚水潭值')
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
      title="聚水潭资料待确认"
      extra={query.data ? <span className="name-change-total">共 {query.data.total} 条</span> : undefined}
    >
      <p className="name-change-intro">
        采用聚水潭值后，该字段恢复自动同步。
      </p>
      {query.isError ? (
        <div className="name-change-empty">
          <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
        </div>
      ) : query.isLoading ? (
        <div className="name-change-empty" role="status"><Spin />正在读取待确认资料…</div>
      ) : !rows.length ? (
        <div className="name-change-empty">没有待确认的资料</div>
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
                    <Tag color="light-blue" size="small">{row.field_label || '名称'}</Tag>
                    <strong>{row.product_name || `产品编号 ${row.product_id}`}</strong>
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
                    <span>聚水潭新值</span>
                    <strong>{row.external_name}</strong>
                  </div>
                </div>
                <div className="name-change-actions">
                  <Popconfirm
                    title="采用聚水潭值？"
                    content={`CRM 会把该字段改成「${row.external_name}」。`}
                    onConfirm={() => resolve.mutate(row.id)}
                  >
                    <Button
                      type="primary"
                      theme="outline"
                      size="small"
                      loading={resolve.isPending && resolve.variables === row.id}
                    >
                      采用聚水潭
                    </Button>
                  </Popconfirm>
                </div>
              </article>
            ))}
          </div>
          {(query.data?.total ?? 0) > 0 && (
            <div className="name-change-pagination">
              <AppPagination page={page} pageSize={pageSize} total={query.data?.total ?? 0}
                onPageChange={setPage}
                onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
            </div>
          )}
        </>
      )}
    </SectionCard>
  )
}
