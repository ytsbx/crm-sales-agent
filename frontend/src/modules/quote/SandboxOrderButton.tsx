import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Modal, Tag } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { Quote } from '../../shared/api/quote'
import { formatMoney, formatUnitPrice } from '../../shared/components/money'

type PaymentMode = 'unpaid' | 'paid_in_full'

type Preview = {
  fingerprint: string
  shop_id: number
  so_id: string | null
  payment_mode: PaymentMode | null
  items: { sku_id: string; qty: number; price: number; amount: number }[]
  freight: number
  pay_amount: number
}
type Receipt = { o_id: number; so_id: string; pay_amount: number; paid_amount: number; status: 'WaitPay' | 'WaitConfirm' }

export default function SandboxOrderButton({ rows }: { rows: Quote[] }) {
  const [quote, open] = useState<Quote>()
  const [paymentMode, setPaymentMode] = useState<PaymentMode>('unpaid')
  const candidate = rows.length === 1 ? rows[0] : undefined
  const path = `/quotes/${quote?.id}/versions/${quote?.current_version_id}/sandbox-order`
  const preview = useQuery({
    queryKey: ['quotes', 'sandbox-order', path],
    queryFn: () => api.get<Preview>(path),
    enabled: Boolean(quote), staleTime: 0, gcTime: 0, retry: false,
  })
  const submit = useMutation({
    mutationFn: (input: {fingerprint: string; payment_mode: PaymentMode}) =>
      api.post<Receipt>(path, {...input, confirm: true}),
    retry: false,
    onError: () => { void preview.refetch() },
  })
  const data = preview.data
  const result = submit.data
  const close = () => {
    if (submit.isPending) return
    open(undefined)
    setPaymentMode('unpaid')
    submit.reset()
  }
  const ready = candidate?.sandbox_order_enabled && candidate.status === 'accepted' && candidate.current_version_id
  return <>
    <Button theme="solid" disabled={!ready} onClick={() => open(candidate)}
      title="请选择一份客户已接受的沙箱测试报价">快速生成聚水潭订单 · 沙箱</Button>
    {quote && <Modal visible title={result ? '沙箱订单已核对' : '生成聚水潭订单 · 沙箱'} onCancel={close}
      width="min(620px, 95vw)" footer={null} maskClosable={!submit.isPending}>
      <div style={{display:'grid', gap:16}}>
        <div><Tag color="orange">沙箱</Tag>　{quote.quote_no} · 第 {quote.current_version_no} 版</div>
        {result ? <>
          <strong>聚水潭内部单号　{result.o_id}</strong>
          <div>外部单号　{result.so_id}</div>
          <div>{result.status === 'WaitConfirm' ? '已付款待审核' : '待付款'}</div>
          <div>应付 {formatMoney(result.pay_amount, 'CNY')}　实付 {formatMoney(result.paid_amount, 'CNY')}</div>
        </> : <>
          {preview.isFetching && <div role="status">正在核对报价…</div>}
          {preview.error && <div role="alert">{preview.error.message}</div>}
          {data && <>
            <div>测试线下店铺 {data.shop_id} · 使用虚构买家、收货地址和付款信息</div>
            <div style={{maxHeight:'35vh',overflow:'auto'}}>
              {data.items.map((line,i) => <div key={i} style={{display:'flex', gap:12, paddingBlock:10, borderBottom:'1px solid var(--crm-card-border)'}}>
                <strong style={{flex:1,overflowWrap:'anywhere'}}>{line.sku_id}</strong>
                <span>{formatUnitPrice(line.price,'CNY')} × {line.qty}</span>
                <span>{formatMoney(line.amount,'CNY')}</span>
              </div>)}
            </div>
            <div>运费 {formatMoney(data.freight,'CNY')}　<strong>应付合计 {formatMoney(data.pay_amount,'CNY')}</strong></div>
            <div role="group" aria-label="沙箱付款状态" style={{display: 'flex', gap: 12, alignItems: 'center'}}>
              <strong>付款状态</strong>
              <label>
                <input type="radio" name="sandbox-payment" checked={(data.payment_mode ?? paymentMode) === 'unpaid'}
                  disabled={Boolean(data.so_id) || submit.isPending} onChange={() => setPaymentMode('unpaid')} /> 待付款
              </label>
              <label>
                <input type="radio" name="sandbox-payment" checked={(data.payment_mode ?? paymentMode) === 'paid_in_full'}
                  disabled={Boolean(data.so_id) || submit.isPending} onChange={() => setPaymentMode('paid_in_full')} /> 模拟已收全款
              </label>
            </div>
            {data.so_id && <div>外部单号 {data.so_id}，再次确认只回查原单。</div>}
          </>}
          {submit.error && <div role="alert">{submit.error.message}</div>}
        </>}
        <div style={{display:'flex', justifyContent:'flex-end',gap:10}}>
          <Button onClick={close} disabled={submit.isPending}>{result ? '完成' : '关闭'}</Button>
          {!result && data && <Button theme="solid" loading={submit.isPending} disabled={preview.isFetching || preview.isError}
            onClick={() => submit.mutate({fingerprint: data.fingerprint, payment_mode: data.payment_mode ?? paymentMode})}>{data.so_id ? '核对原单' : '确认生成沙箱订单'}</Button>}
        </div>
      </div>
    </Modal>}
  </>
}
