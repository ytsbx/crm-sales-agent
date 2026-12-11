import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Table, Tag, Toast } from '@douyinfe/semi-ui'

import {
  changeShipmentItemPrice, getShipment, listOrderShipments,
  type Shipment, type ShipmentItem,
} from '../../shared/api/shipment'
import { formatBeijingTime } from '../../shared/beijing-time'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

/** 订单详情「出货记录」页签：
 *  本订单接的聚水潭号（jst_o_id）对应的全部出库单；一单多发逐张列，点开看每批明细。
 *  整单货款只算一次，批次明细只供查阅，不重复计钱（2026-12-11 主人「取消独立出货台账」）。
 *  没接号时给一句指引，不画空表头。 */
export default function OrderJstShipmentsPanel({
  orderId, jstOId, orderAmount,
}: { orderId: number; jstOId?: string | null; orderAmount?: string | number | null }) {
  const queryClient = useQueryClient()
  const [detailId, setDetailId] = useState<number | null>(null)
  const [priceEdit, setPriceEdit] = useState<ShipmentItem | null>(null)
  const [newPrice, setNewPrice] = useState('')
  const [priceReason, setPriceReason] = useState('')
  const query = useQuery({
    queryKey: ['order-jst-shipments', orderId],
    queryFn: () => listOrderShipments(orderId),
  })
  const detail = useQuery({
    queryKey: ['shipment-detail', detailId],
    queryFn: () => getShipment(detailId as number),
    enabled: detailId != null,
  })
  const priceMutation = useMutation({
    mutationFn: () => changeShipmentItemPrice(detailId as number, priceEdit!.id, {
      sale_price: newPrice.trim(), reason: priceReason.trim(),
    }),
    onSuccess: () => {
      Toast.success('单价已改，原价、改动人、原因已留痕')
      setPriceEdit(null)
      setNewPrice('')
      setPriceReason('')
      void detail.refetch()
      void queryClient.invalidateQueries({ queryKey: ['order-jst-shipments', orderId] })
    },
    onError: (e: Error) => Toast.error(e.message || '改价失败'),
  })
  const rows = query.data?.items ?? []
  const money = (v: string | number | null | undefined) =>
    v == null ? '—' : formatMoney(toTwoDecimals(v), 'CNY')

  if (!jstOId) {
    return (
      <div style={{ color: 'var(--crm-text-3)', padding: '12px 4px' }}>
        本单还没接聚水潭单号 —— 在订单头部「聚水潭接号」处填上聚水潭内部订单号（o_id），
        这里就会列出它名下的全部出库单。
      </div>
    )
  }
  return (
    <div style={{ display: 'grid', gap: 10 }}>
      <div style={{ fontSize: 13 }}>
        整单货款 <strong>{money(orderAmount)}</strong>
        <span style={{ color: 'var(--crm-text-3)', marginLeft: 8 }}>
          只算一次；下面按出库批次列出，每批明细只供查阅，不重复计钱
        </span>
      </div>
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
          {
            title: '状态', dataIndex: 'status', width: 96,
            render: (v: string) => <Tag size="small" color={v === 'Delete' ? 'red' : 'green'}>{v === 'Delete' ? '已作废' : '已确认'}</Tag>,
          },
          {
            title: '归属', dataIndex: 'attribution_status', width: 100,
            render: (v: string) => (
              <Tag size="small" color={v === 'claimed' ? 'blue' : v === 'auto' ? 'green' : 'orange'}>
                {v === 'claimed' ? '人工认领' : v === 'auto' ? '自动归属' : '未归属'}
              </Tag>
            ),
          },
          {
            title: '操作', width: 80,
            render: (_: unknown, r: Shipment) => <a onClick={() => setDetailId(r.id)}>看明细</a>,
          },
        ]}
      />

      <Modal title={`出库批次明细 ${detail.data?.io_id ?? ''}`} visible={detailId != null}
        footer={null} width={880} onCancel={() => setDetailId(null)}>
        {detail.isLoading ? <div style={{ padding: 12 }}>加载中…</div> : detail.data ? (
          <Table<ShipmentItem>
            rowKey="ioi_id" size="small" pagination={false}
            dataSource={detail.data.items ?? []}
            columns={[
              { title: 'SKU', dataIndex: 'sku_id', width: 130 },
              { title: '名称', dataIndex: 'name' },
              { title: '数量', dataIndex: 'qty', width: 80 },
              { title: '单价', dataIndex: 'sale_price', width: 90, render: (v: string | null) => money(v) },
              { title: '原价', dataIndex: 'original_price', width: 90, render: (v: string | null) => money(v) },
              { title: '当时报价', dataIndex: 'reference_price', width: 100, render: (v: string | null) => money(v) },
              {
                title: '差额', width: 84,
                render: (_: unknown, r: ShipmentItem) => {
                  if (r.reference_price == null || r.sale_price == null) return '—'
                  const diff = Number(r.sale_price) - Number(r.reference_price)
                  return `${diff > 0 ? '+' : ''}${diff.toFixed(2)}`
                },
              },
              { title: '明细金额', dataIndex: 'sale_amount', width: 100, render: (v: string | null) => money(v) },
              {
                title: '操作', width: 70,
                render: (_: unknown, r: ShipmentItem) => (
                  <a onClick={() => { setPriceEdit(r); setNewPrice(r.sale_price ?? ''); setPriceReason('') }}>改价</a>
                ),
              },
            ]}
          />
        ) : <div style={{ padding: 12 }}>读取失败</div>}
      </Modal>

      <Modal title="改单价" visible={priceEdit != null} okText="确认改价"
        okButtonProps={{ disabled: !newPrice.trim() || !priceReason.trim() }}
        confirmLoading={priceMutation.isPending}
        onOk={() => priceMutation.mutate()}
        onCancel={() => { setPriceEdit(null); setNewPrice(''); setPriceReason('') }}>
        <div style={{ display: 'grid', gap: 10 }}>
          <div style={{ fontSize: 13 }}>
            SKU：{priceEdit?.sku_id ?? '—'}　原价：{money(priceEdit?.original_price)}　当前：{money(priceEdit?.sale_price)}
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>新单价</div>
            <Input value={newPrice} onChange={setNewPrice} placeholder="例如 38.00" />
          </div>
          <div>
            <div style={{ marginBottom: 6, fontSize: 13 }}>改价原因（必填，会留痕）</div>
            <Input value={priceReason} onChange={setPriceReason} placeholder="例如：录入时小数点错位，按报价修正" />
          </div>
          {(priceEdit?.price_changes ?? []).length > 0 && (
            <div style={{ fontSize: 12, maxHeight: 110, overflowY: 'auto', color: 'var(--crm-text-3)' }}>
              {priceEdit!.price_changes!.map((c, idx) => (
                <div key={idx}>{c.changed_at?.slice(0, 19) ?? '—'} · {c.changed_by} · {c.old_price ?? '—'} → {c.new_price} · {c.reason}</div>
              ))}
            </div>
          )}
        </div>
      </Modal>
    </div>
  )
}
