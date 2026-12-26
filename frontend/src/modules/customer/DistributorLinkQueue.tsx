import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Modal, Pagination, Select, Table, Toast } from '@douyinfe/semi-ui'
import { confirmPendingDistributorLink, listPendingDistributorLinks, type PendingDistributorLink } from '../../shared/api/shipment'

export default function DistributorLinkQueue() {
  const client = useQueryClient()
  const [open, setOpen] = useState(false)
  const [page, setPage] = useState(1)
  const [selected, setSelected] = useState<Record<string, number | undefined>>({})
  const [confirm, setConfirm] = useState<{ row: PendingDistributorLink; customer: PendingDistributorLink['candidates'][number] }>()
  const queue = useQuery({
    queryKey: ['pending-distributor-links', page],
    queryFn: () => listPendingDistributorLinks(page),
    refetchInterval: 60_000,
  })
  const link = useMutation({
    mutationFn: ({ row, customer }: NonNullable<typeof confirm>) => confirmPendingDistributorLink(row.drp_co_id, customer.id),
    onSuccess: ({ linked_shipments }) => {
      Toast.success(linked_shipments ? `已关联客户并归档 ${linked_shipments} 条出库记录` : '已关联到原客户档案')
      setConfirm(undefined)
      setPage(1)
      for (const key of [
        'pending-distributor-links', 'customers', 'customer', 'shipment-claim-queue',
        'customer-product-sales', 'customer-transaction-prices',
      ]) {
        void client.invalidateQueries({ queryKey: [key] })
      }
    },
    onError: (error: Error) => Toast.error(error.message),
  })

  return <>
    <Button theme="borderless" onClick={() => setOpen(true)}>
      待关联分销商{queue.data?.total ? `（${queue.data.total}）` : ''}
    </Button>
    <Modal title="待关联分销商" visible={open} width="min(880px, 94vw)" footer={null}
      onCancel={() => { if (!link.isPending) setOpen(false) }}>
      <p>核对公司全称及业务资料，确认是同一家后，将聚水潭分销商关联到原档案。</p>
      {queue.isError && <p role="alert">
        暂时无法读取待关联分销商 <Button size="small" onClick={() => void queue.refetch()}>重试</Button>
      </p>}
      <Table<PendingDistributorLink> rowKey="drp_co_id" size="small" pagination={false}
        dataSource={queue.data?.items ?? []} loading={queue.isLoading} empty="暂无待关联分销商"
        columns={[
          { title: '聚水潭分销商', render: (_, row) => <><strong>{row.name}</strong><div>{row.drp_co_id}</div></> },
          { title: '待关联出库', width: 106, dataIndex: 'pending_shipments' },
          { title: '已有客户档案', render: (_, row) => {
            const candidate = row.candidates.find(item => item.id === selected[row.drp_co_id])
            return <>
              <Select aria-label={`选择${row.name}的客户档案`} placeholder="选择原客户档案"
                value={candidate?.id} style={{ width: '100%' }}
                optionList={row.candidates.map(item => ({
                  value: item.id, label: [item.name, item.region, `编号 ${item.id}`].filter(Boolean).join(' · '),
                }))}
                onChange={value => setSelected(previous => ({ ...previous, [row.drp_co_id]: Number(value) }))} />
              {candidate && <div>
                <Link to={`/customers/${candidate.id}`}>查看档案</Link>
                {candidate.conflicting_shipments > 0 && <span> · 有 {candidate.conflicting_shipments} 条出库已挂其他档案</span>}
              </div>}
            </>
          } },
          { title: '操作', width: 115, render: (_, row) => {
            const candidate = row.candidates.find(item => item.id === selected[row.drp_co_id])
            return <Button size="small" disabled={!candidate || candidate.conflicting_shipments > 0 || link.isPending}
              onClick={() => { if (candidate) setConfirm({ row, customer: candidate }) }}>确认关联</Button>
          } },
        ]} />
      {(queue.data?.total ?? 0) > 20 && <Pagination currentPage={page} pageSize={20}
        total={queue.data?.total ?? 0} onChange={setPage} />}
    </Modal>
    <Modal title="确认是同一家企业" visible={!!confirm} onCancel={() => { if (!link.isPending) setConfirm(undefined) }}
      confirmLoading={link.isPending} okText="关联到原档案" onOk={() => { if (confirm) link.mutate(confirm) }}>
      {confirm && <p>将聚水潭分销商「{confirm.row.name}」关联到 CRM 档案「{confirm.customer.name}」
        （编号 {confirm.customer.id}），并归档 {confirm.row.pending_shipments} 条未归属的出库记录。</p>}
    </Modal>
  </>
}
