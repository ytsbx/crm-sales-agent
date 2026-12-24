import FactoryPriceSelect from './FactoryPriceSelect'
import { factoryPrices, type FactoryPrice } from '../../shared/api/inquiry'
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { Button, Input, Modal } from '@douyinfe/semi-ui'
import { createQuoteFromInquiry, listCustomInquiries } from '../../shared/api/inquiry'
import { requiredDecimalOrThrow, optionalQuantityText } from '../../shared/number-input'

export default function InquiryQuoteDialog({ id, close }: { id: number; close: () => void }) {
  const navigate = useNavigate()
  const client = useQueryClient()
  const [validUntil, setValidUntil] = useState('')
  const [price, setPrice] = useState('')
  const [quantity, setQuantity] = useState<string>()
  const query = useQuery({
    queryKey: ['custom-inquiries', 'quote', id],
    queryFn: () => listCustomInquiries({ inquiry_id: id }),
    staleTime: 0,
    refetchOnWindowFocus: false,
  })
  const row = query.data?.items.find(item => item.id === id)
  const linked = row?.linked_quotes?.[0]
  const [selection, setSelection] = useState<FactoryPrice>()
  const prices = factoryPrices(row)
  const selected = prices.length === 1 ? prices[0] : prices.find(p => p.spec === selection?.spec && p.price === selection.price)
  const cost = selected?.price
  const qty = quantity ?? String(row?.quantity_exact ?? row?.quantity ?? '').replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '')
  const ready = !query.isFetching && !query.isError && row?.oa_price_approved && row.customer_id && prices.length > 0 &&
    !row.is_superseded && !row.is_deleted && row.status !== 'archived'
  const create = useMutation({
    mutationFn: () => createQuoteFromInquiry(id, {
      unit_cost: cost!, spec_snapshot: selected?.spec || undefined,
      valid_until: validUntil || undefined,
      quoted_price: requiredDecimalOrThrow(price, '对客单价'),
      quantity: optionalQuantityText(qty),
    }),
    onSuccess: data => {
      void client.invalidateQueries({ queryKey: ['custom-inquiries'] })
      void client.invalidateQueries({ queryKey: ['quotes'] })
      navigate(`/quotes/${data.quote_id}`, { replace: true })
    },
  })
  return (
    <Modal visible width={480} title="定制报价" cancelText="取消" onCancel={close}
      okText={linked ? '查看原报价' : '新建报价'} confirmLoading={create.isPending}
      okButtonProps={{ disabled: !linked && (!ready || !cost || !qty.trim() || !price.trim()) }}
      onOk={() => {
        if (linked) navigate(`/quotes/${linked.id}`, { replace: true })
        else if (ready && cost && !create.isPending) create.mutate()
      }}>
      {query.isFetching ? '正在读取定制需求' : query.isError ? query.error.message :
        linked ? `已关联报价 ${linked.quote_no}` : !ready ?
          <Button theme="borderless" onClick={() => navigate('/inquiries')}>返回定制需求核对客户、版本与出厂价</Button> :
          <div style={{ display: 'grid', gap: 16 }}>
            <div style={{ padding: 16, background: 'var(--semi-color-fill-0)', borderRadius: 8 }}>
              <strong>{row.title}</strong>
              <div style={{ marginTop: 8 }}>{row.customer_name || row.inquiry_no}</div>
            </div>
            <div>工厂报价（元/件，不含税运）
              <FactoryPriceSelect prices={prices} cost={cost ?? ''} spec={selected?.spec} onChange={setSelection}/>
              {selected?.note && <p style={{overflowWrap:'anywhere'}}>内部备注　{selected.note}</p>}
            </div>
            <div><label htmlFor="custom-qty">数量</label><Input id="custom-qty" value={qty} inputMode="decimal" onChange={setQuantity} /></div>
            <div><label htmlFor="custom-price">对客单价（元/件）</label><Input id="custom-price" value={price} inputMode="decimal" onChange={setPrice} /></div>
            <label>有效期至（选填）<Input type="date" value={validUntil} onChange={setValidUntil} /></label>
            {create.error && <span role="alert">{create.error.message}</span>}
          </div>}
    </Modal>
  )
}
