import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Table, Tag } from '@douyinfe/semi-ui'

import { listOrderShipments, type Shipment } from '../../shared/api/shipment'
import { formatBeijingTime } from '../../shared/beijing-time'

/** 订单详情「出货记录」页签（二期第 1 步）：
 *  本订单接的聚水潭号（jst_o_id）对应的全部出库单；一单多发逐张列。
 *  没接号时给一句指引，不画空表头。 */
export default function OrderJstShipmentsPanel({ orderId, jstOId }: { orderId: number; jstOId?: string | null }) {
  const query = useQuery({
    queryKey: ['order-jst-shipments', orderId],
    queryFn: () => listOrderShipments(orderId),
  })
  const rows = query.data?.items ?? []
  if (!jstOId) {
    return (
      <div style={{ color: 'var(--crm-text-3)', padding: '12px 4px' }}>
        本单还没接聚水潭单号 —— 在订单头部「聚水潭接号」处填上聚水潭内部订单号（o_id），
        这里就会列出它名下的全部出库单。
      </div>
    )
  }
  return (
    <Table<Shipment>
      rowKey="id"
      loading={query.isLoading}
      dataSource={rows}
      pagination={false}
      empty="接的号名下暂时没有出库单（聚水潭还没发货，或号填错了）"
      columns={[
        { title: '出库单号', dataIndex: 'io_id', width: 110 },
        {
          title: '出库日期', dataIndex: 'io_date', width: 150,
          render: (v: string | null) => (v ? formatBeijingTime(v) : '—'),
        },
        { title: '店铺', dataIndex: 'shop_name', width: 150, render: (v: string | null) => v || '—' },
        { title: '聚水潭平台单号', dataIndex: 'so_id', width: 180, render: (v: string | null) => v || '—' },
        {
          title: '业务员', width: 120,
          render: (_: unknown, r: Shipment) => r.sales_name || r.sales_staff_name || '—',
        },
        {
          title: '客户', width: 150,
          render: (_: unknown, r: Shipment) => r.customer_name || '未归属',
        },
        { title: '应付金额', dataIndex: 'pay_amount', width: 110, render: (v: string | null) => v ?? '—' },
        {
          title: '归属', dataIndex: 'attribution_status', width: 100,
          render: (v: string) => (
            <Tag size="small" color={v === 'claimed' ? 'blue' : v === 'auto' ? 'green' : 'orange'}>
              {v === 'claimed' ? '人工认领' : v === 'auto' ? '自动归属' : '未归属'}
            </Tag>
          ),
        },
        {
          title: '台账', width: 90,
          render: () => <Link to="/shipments" style={{ color: 'var(--crm-primary)' }}>去台账</Link>,
        },
      ]}
    />
  )
}