import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Select, Spin, Table, Tag, Toast } from '@douyinfe/semi-ui'

import { listWritebacks, retryWriteback, type WritebackJob } from '../../shared/api/product'
import { formatBeijingTime } from '../../shared/beijing-time'
import { AppPagination, useRememberedPageSize } from '../../shared/components/AppPagination'
import SectionCard from '../../shared/components/SectionCard'

const FIELD_LABEL: Record<string, string> = {
  name: '名称', short_name: '简称', pic: '产品图片', sku_pic: 'SKU 图片',
  remark: '备注', properties_value: '规格',
}
const STATUS_LABEL: Record<string, { text: string; color: 'blue' | 'green' | 'red' }> = {
  pending: { text: '待回写', color: 'blue' },
  success: { text: '已回写', color: 'green' },
  failed: { text: '失败待重试', color: 'red' },
}

/** 回写队列：人在产品中心改过的名称/简称/图片/备注/规格，在这里看发没发去聚水潭。 */
export default function ProductWritebackPanel() {
  const queryClient = useQueryClient()
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useRememberedPageSize()
  const [status, setStatus] = useState<string | undefined>(undefined)
  const query = useQuery({
    queryKey: ['product-writebacks', page, pageSize, status],
    queryFn: () => listWritebacks({ page, page_size: pageSize, status }),
  })
  const retry = useMutation({
    mutationFn: (id: number) => retryWriteback(id),
    onSuccess: () => {
      Toast.success('已重新排队，下一轮自动发送')
      void queryClient.invalidateQueries({ queryKey: ['product-writebacks'] })
    },
    onError: (e: Error) => Toast.error(e.message || '重试失败'),
  })
  const rows = query.data?.items ?? []
  return (
    <SectionCard
      title="聚水潭回写队列"
      extra={query.data ? <span style={{ fontSize: 12, color: 'var(--crm-text-3)' }}>共 {query.data.total} 条</span> : undefined}
    >
      <p style={{ fontSize: 12, color: 'var(--crm-text-3)', marginTop: 0 }}>
        只回写名称 / 简称 / 图片 / 备注 / 规格五个字段，且只发给已匹配聚水潭身份的单品；价格与启停不碰。只传改过的字段，失败 5 次后停在这里等人工重试。
      </p>
      <div style={{ marginBottom: 12 }}>
        <Select
          placeholder="状态" style={{ width: 150 }} showClear value={status}
          onChange={(v) => { setStatus(v as string | undefined); setPage(1) }}
          optionList={[
            { label: '待回写', value: 'pending' },
            { label: '已回写', value: 'success' },
            { label: '失败待重试', value: 'failed' },
          ]}
        />
      </div>
      {query.isError ? (
        <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button>
      ) : query.isLoading ? (
        <div role="status" style={{ padding: 24, textAlign: 'center' }}><Spin />正在读取回写队列…</div>
      ) : (
        <>
          <Table
            rowKey="id" size="small" pagination={false} dataSource={rows}
            empty="没有回写任务"
            columns={[
              { title: '聚水潭 SKU', dataIndex: 'jst_sku_id', width: 140 },
              { title: '款式 i_id', dataIndex: 'jst_i_id', width: 120 },
              {
                title: '改了什么', dataIndex: 'payload',
                render: (payload: Record<string, string>) => (
                  <span style={{ display: 'inline-flex', gap: 6, flexWrap: 'wrap' }}>
                    {Object.entries(payload).map(([k, v]) => (
                      <Tag key={k} size="small" color="cyan">{FIELD_LABEL[k] ?? k}→{v === '' ? '（清空）' : v}</Tag>
                    ))}
                  </span>
                ),
              },
              {
                title: '状态', dataIndex: 'status', width: 110,
                render: (v: string) => <Tag size="small" color={STATUS_LABEL[v]?.color ?? 'grey'}>{STATUS_LABEL[v]?.text ?? v}</Tag>,
              },
              { title: '尝试', dataIndex: 'attempts', width: 70 },
              {
                title: '失败原因', dataIndex: 'last_error',
                render: (v: string | null) => v ? <span style={{ color: 'var(--crm-danger, #d4380d)', fontSize: 12 }}>{v}</span> : '—',
              },
              { title: '提交时间', dataIndex: 'created_at', width: 160, render: (v: string) => formatBeijingTime(v) },
              {
                title: '操作', width: 90,
                render: (_: unknown, r: WritebackJob) => r.status === 'failed'
                  ? <Button theme="borderless" size="small" loading={retry.isPending} onClick={() => retry.mutate(r.id)}>重试</Button>
                  : null,
              },
            ]}
          />
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 12 }}>
            <AppPagination page={page} pageSize={pageSize} total={query.data?.total ?? 0}
              onPageChange={setPage} onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
          </div>
        </>
      )}
    </SectionCard>
  )
}