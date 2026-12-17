import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Checkbox, Input, Modal, Select } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatMoney, formatUnitPrice } from '../../shared/components/money'

const receiverFields = [
  ['receiver_name', '收货人'], ['receiver_phone', '联系电话'],
  ['province', '省'], ['city', '市'], ['district', '区县'], ['address', '详细地址'],
] as const
type Receiver = Record<typeof receiverFields[number][0], string>
type Receipt = { so_id: string; order_id?: string }
type Preview = {
  items: { sku_id: string; qty: number; price: string; amount: string }[]
  tax_note?: string
  tax_amount?: string
  gross_total?: string
  pay_amount: string
  freight: string
  fingerprint: string
  shops: { id: string; name: string | null }[]
  record: Receipt | null
}
const blankReceiver = { receiver_name: '', receiver_phone: '', province: '', city: '', district: '', address: '' }

export default function QuoteOrderButton({ quoteId, versionId }: { quoteId: number; versionId: number }) {
  const path = `/quotes/${quoteId}/versions/${versionId}/jst-order-submission`
  const [open, setOpen] = useState(false)
  const [kind, setKind] = useState('')
  const [shop, setShop] = useState('')
  const [receiver, setReceiver] = useState<Receiver>(blankReceiver)
  const [unpaid, setUnpaid] = useState(false)
  const preview = useQuery({
    queryKey: ['quote-order-submission', path], queryFn: () => api.get<Preview>(path),
    enabled: open, retry: false, staleTime: 0, gcTime: 0,
  })
  const data = preview.data
  const mutation = useMutation({
    mutationFn: () => data?.record
      ? api.post<Receipt>(path + '/recheck', {})
      : api.post<Receipt>(path, {
        ...receiver, kind, shop_id: shop, fingerprint: data?.fingerprint, confirm_unpaid: unpaid,
      }),
    retry: false,
    onSettled: () => { void preview.refetch() },
  })
  const receipt = mutation.data || data?.record
  function close() {
    if (mutation.isPending) return
    setOpen(false)
    setKind('')
    setShop('')
    setReceiver(blankReceiver)
    setUnpaid(false)
    mutation.reset()
  }

  return <>
    <Button size="small" theme="outline" onClick={() => setOpen(true)}>下单</Button>
    {open && <Modal visible title="聚水潭下单" onCancel={close} footer={null} width="min(640px, 95vw)"
      maskClosable={!mutation.isPending}>
      <div style={{ display: 'grid', gap: 16 }}>
        {preview.isPending && <p role="status">正在核对报价</p>}
        {preview.error && <p role="alert">{preview.error.message}</p>}
        {mutation.error && <p role="alert">{mutation.error.message}</p>}
        {receipt && <div role="status">
          {receipt.order_id ? <>已确认聚水潭订单 <strong>{receipt.order_id}</strong></> : <>待回查提交编号 <strong>{receipt.so_id}</strong></>}
          {!receipt.order_id && <Button loading={mutation.isPending} onClick={() => mutation.mutate()}>回查原单</Button>}
        </div>}
        {data && !receipt && <>
          <div style={{ display: 'grid', gap: 6, maxHeight: '22vh', overflow: 'auto' }}>
            {data.items.map((row, i) => <div key={i} style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
              <strong>{row.sku_id}</strong> <span>{formatUnitPrice(row.price, 'CNY')} × {row.qty}</span>
              <span>{formatMoney(row.amount, 'CNY')}</span>
            </div>)}
          </div>
          <div>运费 {formatMoney(data.freight, 'CNY')}　<strong>聚水潭应付 {formatMoney(data.pay_amount, 'CNY')}</strong></div>
          {data.tax_note && data.tax_amount && data.gross_total && (
            <div style={{ padding: '12px 16px', borderRadius: 8, background: 'var(--semi-color-fill-0)' }}>
              税额 {formatMoney(data.tax_amount, 'CNY')}　<strong>客户含税应收 {formatMoney(data.gross_total, 'CNY')}</strong>
              <div style={{ marginTop: 6, color: 'var(--semi-color-text-2)', fontSize: 12 }}>税额和含税应收将写入聚水潭便签</div>
            </div>
          )}
          {!data.shops.length ? <p role="status">正式店铺的下单权限尚未启用</p> : <>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 220px),1fr))', gap: 12 }}>
              <label>订单类型<Select aria-label="订单类型" style={{ width: '100%' }} value={kind || undefined}
                optionList={[{ label: '线下大货', value: 'offline_bulk' }, { label: '定制单', value: 'custom' }]}
                onChange={v => setKind(String(v ?? ''))} /></label>
              <label>聚水潭店铺<Select aria-label="聚水潭店铺" style={{ width: '100%' }} value={shop || undefined}
                placeholder="搜索店铺名称或编号"
                filter={(input, option) => input.trim().toLowerCase().split(/\s+/)
                  .every(part => String(option.label ?? '').toLowerCase().includes(part))}
                optionList={data.shops.map(({ id, name }) => ({ label: name ? `${name} · ${id}` : id, value: id }))}
                onChange={v => setShop(String(v ?? ''))} /></label>
              {receiverFields.map(([key, label]) => <label key={key}>{label}
                <Input aria-label={label} value={receiver[key]} onChange={value => setReceiver(x => ({ ...x, [key]: value }))}
                  disabled={mutation.isPending} />
              </label>)}
            </div>
            <Checkbox checked={unpaid} onChange={e => setUnpaid(Boolean(e.target.checked))}>确认按待付款订单提交</Checkbox>
            <div style={{ textAlign: 'right' }}><Button theme="solid" type="primary"
              disabled={preview.isFetching || !kind || !shop || !unpaid || Object.values(receiver).some(v => !v.trim())}
              loading={mutation.isPending} onClick={() => mutation.mutate()}>提交到聚水潭</Button></div>
          </>}
        </>}
      </div>
    </Modal>}
  </>
}
