import { useMemo, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Banner, Modal, Select, Tag, Toast } from '@douyinfe/semi-ui'

import { enqueueOrderWriteback, listJstShops, type Order } from '../../shared/api/order'
import { formatMoney, toTwoDecimals } from '../../shared/components/money'

/** 二期第 2 步「写回聚水潭」弹窗（2026-12-09 主人拍板：人工触发、写时选店记住上次）。
 *  视觉口径：单层卡片、四块信息（店铺／预览／规则／开关状态）留白均匀、
 *  标签左值右对齐、状态用 Tag、主按钮浅底描边不用实心蓝。 */
export default function OrderJstWritebackModal({
  order, visible, onClose, onDone,
}: {
  order: Order
  visible: boolean
  onClose: () => void
  onDone: () => void
}) {
  const [shopId, setShopId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const shopsQuery = useQuery({
    queryKey: ['jst-shops'],
    queryFn: listJstShops,
    enabled: visible,
    staleTime: 10 * 60 * 1000,
  })
  const shops = shopsQuery.data?.items ?? []
  const lastShop = shopsQuery.data?.last_shop ?? null
  const effectiveShop = shopId ?? lastShop?.shop_id ?? null
  const paid = (order.received_amount ?? 0) >= (order.total_amount ?? 0)
  const freight = order.freight_payer === 'customer' ? (order.logistics_amount ?? 0) : 0

  const mutation = useMutation({
    mutationFn: () => enqueueOrderWriteback(order.id, {
      shop_id: effectiveShop as string,
      shop_name: shops.find(s => s.shop_id === effectiveShop)?.shop_name,
    }),
    onSuccess: () => {
      Toast.success('已入写回队列')
      setError(null)
      onDone()
    },
    onError: (e: Error) => setError(e.message),
  })

  const rows = useMemo(() => [
    { label: '付款状态', value: paid
        ? <Tag color="green" size="small">已付款待审核</Tag>
        : <Tag color="orange" size="small">待付款</Tag> },
    { label: '应付总额', value: formatMoney(toTwoDecimals(order.total_amount_exact ?? order.total_amount), order.currency ?? 'CNY') },
    { label: '其中代收运费', value: formatMoney(toTwoDecimals(freight), order.currency ?? 'CNY') },
    { label: '商品明细', value: `${order.item_count ?? 0} 种` },
  ], [order, paid, freight])

  return (
    <Modal
      title="写回聚水潭"
      visible={visible}
      width={620}
      okText="确认写回"
      cancelText="取消"
      confirmLoading={mutation.isPending}
      okButtonProps={{ disabled: !effectiveShop, theme: 'light', type: 'primary' }}
      onOk={() => { setError(null); mutation.mutate() }}
      onCancel={onClose}
    >
      <div style={{ display: 'flex', flexDirection: 'column', gap: 18 }}>
        <div>
          <div style={{ marginBottom: 6, fontWeight: 600 }}>目标店铺</div>
          <Select
            aria-label="目标店铺"
            style={{ width: '100%' }}
            filter
            placeholder={shopsQuery.isLoading ? '店铺列表加载中…' : '选择聚水潭店铺（默认带出您上次用的）'}
            value={effectiveShop}
            onChange={(v) => setShopId((v as string | null) ?? null)}
            optionList={shops.map(s => ({ label: `${s.shop_name}（${s.shop_id}）`, value: s.shop_id }))}
          />
          <div style={{ marginTop: 6, color: 'var(--crm-text-3)', fontSize: 12, lineHeight: '20px' }}>
            店铺决定出货单进不进台账范围：选线下批发／供销／月结柜台，发货后才会抄回台账挂到本单。
          </div>
        </div>

        <div style={{
          border: '1px solid var(--crm-border, #e6ebf2)', borderRadius: 10,
          background: 'var(--crm-surface, #fff)', padding: '14px 16px',
        }}>
          <div style={{ marginBottom: 10, fontWeight: 600 }}>写回预览</div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {rows.map(r => (
              <div key={r.label} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                <span style={{ color: 'var(--crm-text-3)' }}>{r.label}</span>
                <span>{r.value}</span>
              </div>
            ))}
          </div>
        </div>

        <div style={{ color: 'var(--crm-text-3)', fontSize: 12, lineHeight: '22px' }}>
          写回后聚水潭按本单建单并返回内部号，自动填进「聚水潭接号」。改单不自动同步（对面接口不支持）；
          本单取消时仅聚水潭未发货才同步作废，已发货会提示走退货。
        </div>

        {error && <Banner type="danger" description={error} closeIcon={null} />}
      </div>
    </Modal>
  )
}