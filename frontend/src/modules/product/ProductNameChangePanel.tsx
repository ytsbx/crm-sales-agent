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
    mutationFn: ({ id, resolution }: { id: number; resolution: 'use_external' | 'keep_local' }) =>
      resolveProductNameChange(id, { resolution }),
    onSuccess: (_, variables) => {
      Toast.success(variables.resolution === 'use_external' ? '已采用聚水潭值' : '已保留 CRM 值')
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
        聚水潭同步默认直接覆盖 CRM；只有管理员手工维护过的字段会出现在这里。采用聚水潭后，该字段恢复自动覆盖；保留本地后，聚水潭再报同一个值不会重复提醒。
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
                    title="保留 CRM 值？"
                    content={`CRM 继续使用当前值「${row.local_name}」，本次不再提醒。`}
                    onConfirm={() => resolve.mutate({ id: row.id, resolution: 'keep_local' })}
                  >
                    <Button
                      theme="borderless"
                      size="small"
                      loading={resolve.isPending && resolve.variables?.id === row.id && resolve.variables?.resolution === 'keep_local'}
                    >
                      保留本地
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
