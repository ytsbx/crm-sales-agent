import { customerOrderAddress } from './customerOrderAddress'
import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Checkbox, Input, Modal, Select, RadioGroup, Radio, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import { formatMoney, formatUnitPrice } from '../../shared/components/money'

const receiverFields = [
  ['receiver_name', '收货人'], ['receiver_phone', '联系电话'],
  ['province', '省'], ['city', '市'], ['district', '区县'], ['address', '详细地址'],
] as const
type Receiver = Record<typeof receiverFields[number][0], string>
type Receipt = { so_id: string; order_id?: string; carrier_mismatch?: boolean; staff_verified?: boolean; quick?: boolean; monthly?: boolean }
type Preview = {
  items: { sku_id: string; qty: number; price: string; amount: string }[]
  tax_note?: string
  tax_amount?: string
  gross_total?: string
  pay_amount: string
  freight: string
  fingerprint: string
  quick_enabled?: boolean
  buyer_accounts?: Record<string, string[]>
  sales_names?: string[]
  carriers?: Record<string, string>
  shops: { id: string; name: string | null }[]
  record: Receipt | null
}
const blankReceiver = { receiver_name: '', receiver_phone: '', province: '', city: '', district: '', address: '' }

export default function QuoteOrderButton({ quoteId, versionId, customerAddress }: { customerAddress?: string | null; quoteId: number; versionId: number }) {
  const path = `/quotes/${quoteId}/versions/${versionId}/jst-order-submission`
  const [open, setOpen] = useState(false)
  const [payment, setPayment] = useState('')
  const [buyer, setBuyer] = useState('')
  const [staff, setStaff] = useState('')
  const [monthly, setMonthly] = useState(false)
  const [note, setNote] = useState('')
  const [carrier, setCarrier] = useState('')
  const [shop, setShop] = useState('')
  const [edits, setReceiver] = useState<Partial<Receiver>>({})
  const receiver: Receiver = { ...blankReceiver, ...customerOrderAddress(customerAddress), ...edits }
  const [confirmed, setConfirmed] = useState(false)
  const preview = useQuery({
    queryKey: ['quote-order-submission', path], queryFn: () => api.get<Preview>(path),
    enabled: open, retry: false, staleTime: 0, gcTime: 0,
  })
  const data = preview.data
  const accounts = data?.buyer_accounts?.[shop] ?? []
  const account = buyer || (accounts.length === 1 ? accounts[0] : '')
  const names = data?.sales_names ?? []
  const salesperson = staff || (names.length === 1 ? names[0] : '')
  const quick = payment === '快速支付'
  const manual = payment === '手工添加支付信息' || (quick && !data?.quick_enabled)
  async function copyInfo() {
    if (!data) return
    const lines = [
      '店铺 ' + (data.shops.find(x => x.id === shop)?.name || shop),
      account && '买家账号 ' + account, salesperson && '业务员 ' + salesperson,
      [receiver.receiver_name, receiver.receiver_phone].join(' '),
      [receiver.province, receiver.city, receiver.district, receiver.address].join(' '),
      ...data.items.map(i => i.sku_id + '　数量 ' + i.qty + '　单价 ' + i.price),
      '运费 ' + data.freight, '应付 ' + data.pay_amount,
      data.carriers?.[carrier], monthly && '月结（业务用）', payment, data.tax_note, note,
    ]
    try {
      await navigator.clipboard.writeText(lines.filter(Boolean).join('\n'))
      Toast.success('已复制下单资料，尚未提交订单')
    } catch { Toast.error('复制失败，请检查浏览器剪贴板权限') }
  }
  const mutation = useMutation({
    mutationFn: () => data?.record
      ? api.post<Receipt>(path + '/recheck', {})
      : api.post<Receipt>(path, {
        ...receiver, lc_id: carrier || undefined, buyer_account: account || undefined, offline_note: note.trim(),
        shop_id: shop, fingerprint: data?.fingerprint, monthly, staff_name: salesperson || undefined,
        confirm_unpaid: confirmed && !quick, confirm_quick: confirmed && quick,
      }),
    retry: false,
    onSettled: () => { void preview.refetch() },
  })
  const receipt = mutation.data || data?.record
  function close() {
    if (mutation.isPending) return
    setOpen(false)
    setBuyer('')
    setNote('')
    setPayment('')
    setStaff('')
    setMonthly(false)
    setCarrier('')
    setShop('')
    setReceiver({})
    setConfirmed(false)
    mutation.reset()
  }

  return <>
    <Button size="small" theme="outline" onClick={() => setOpen(true)}>下单</Button>
    {open && <Modal visible title="聚水潭下单" onCancel={close} footer={null} width="min(740px, 95vw)"
      maskClosable={!mutation.isPending}>
      <div style={{ display: 'grid', gap: 16 }}>
        {preview.isPending && <p role="status">正在核对报价</p>}
        {preview.error && <p role="alert">{preview.error.message}</p>}
        {mutation.error && <p role="alert">{mutation.error.message}</p>}
        {receipt && <div role="status">
          {receipt.order_id ? <>已确认聚水潭订单 <strong>{receipt.order_id}</strong></> : <>待回查提交编号 <strong>{receipt.so_id}</strong></>}
          {receipt.order_id && receipt.quick && <p>已核对聚水潭快速支付记录</p>}
          {receipt.order_id && receipt.monthly && <p>已核对月结标签</p>}
          {receipt.order_id && receipt.staff_verified === false && <p role="status">已核对创建人，业务员归属请在聚水潭确认</p>}
          {receipt.carrier_mismatch && <p role="alert">请在聚水潭核对实际快递公司，无需重新下单</p>}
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
              <label>聚水潭店铺<Select aria-label="聚水潭店铺" style={{ width: '100%' }} value={shop || undefined}
                placeholder="搜索店铺名称或编号"
                filter={(input, option) => input.trim().toLowerCase().split(/\s+/)
                  .every(part => String(option.label ?? '').toLowerCase().includes(part))}
                optionList={data.shops.map(({ id, name }) => ({ label: name ? `${name} · ${id}` : id, value: id }))}
                disabled={mutation.isPending} onChange={v => { setShop(String(v ?? '')); setBuyer(''); setConfirmed(false) }} /></label>
              <label>买家账号{shop && !accounts.length ? <Input aria-label="买家账号" value={buyer} maxLength={50}
                placeholder="填写聚水潭买家账号" disabled={mutation.isPending} onChange={v => { setBuyer(v); setConfirmed(false) }} /> : <Select aria-label="买家账号" style={{ width: '100%' }}
                disabled={!accounts.length || mutation.isPending} value={account || undefined}
                placeholder={!shop ? '请先选择店铺' : accounts.length ? '选择买家账号' : '暂无已关联账号'}
                optionList={accounts.map(value => ({ label: value, value }))}
                onChange={v => { setBuyer(String(v ?? '')); setConfirmed(false) }} />}</label>
              <label>聚水潭创建人<Select aria-label="聚水潭创建人" style={{ width: '100%' }}
                value={salesperson || undefined} disabled={mutation.isPending || names.length < 2}
                placeholder={names.length ? '请在聚水潭核对' : '暂无对应业务员'}
                optionList={names.map(value => ({ label: value, value }))}
                onChange={v => setStaff(String(v ?? ''))} /></label>
              {data.carriers && <label>快递公司
                <Select aria-label="快递公司" style={{ width: '100%' }} showClear
                  disabled={mutation.isPending} placeholder="未设定快递公司" value={carrier || undefined}
                  filter={(input, option) => input.trim().toLowerCase().split(/\s+/)
                    .every(part => (String(option.label) + ' ' + String(option.value)).toLowerCase().includes(part))}
                  optionList={[{ label: '未设定快递公司', value: '' },
                    ...Object.entries(data.carriers).map(([value, label]) => ({ label, value }))]}
                  onChange={v => setCarrier(String(v ?? ''))} />
              </label>}
              {receiverFields.map(([key, label]) => <label key={key} style={key === 'address' ? { gridColumn: '1 / -1' } : undefined}>{label}
                {key === 'address' && customerAddress?.trim() && edits.address === undefined &&
                  <small style={{ marginLeft: 8, color: 'var(--semi-color-text-2)' }}>来自客户档案，请核对收货地址</small>}
                <Input aria-label={label} value={receiver[key]} onChange={value => setReceiver(x => ({ ...x, [key]: value }))}
                  disabled={mutation.isPending} />
              </label>)}
            </div>
            <label>线下备注<Input aria-label="线下备注" value={note} maxLength={150}
              placeholder="选填，与报价税费说明分行显示" disabled={mutation.isPending} onChange={setNote} /></label>
            <div style={{ display: 'grid', gap: 12, padding: 16, borderRadius: 8, background: 'var(--semi-color-fill-0)' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between' }}><strong>付款方式</strong>
                <Checkbox disabled={mutation.isPending} checked={monthly}
                  onChange={e => { setMonthly(Boolean(e.target.checked)); setConfirmed(false) }}>月结（业务用）</Checkbox>
              </div>
              <RadioGroup value={payment} disabled={mutation.isPending}
                onChange={e => { setPayment(String(e.target.value)); setConfirmed(false) }}>
                <Radio value="待付款">待付款</Radio>
                <Radio value="快速支付">快速支付（聚水潭登记已付）</Radio>
                <Radio value="手工添加支付信息">手工添加支付信息</Radio>
              </RadioGroup>
              {quick && !manual &&
                <div role="status">聚水潭将登记已付 {formatMoney(data.pay_amount, 'CNY')}，订单进入待审核状态{monthly && '，月结仍以财务收款标签为准'}</div>
              }
              {manual && <div role="status">该付款方式需在聚水潭手工下单时设置，复制资料不会创建订单</div>}
            </div>
            <div style={{ textAlign: 'right' }}>{manual ?
              <Button theme="solid" disabled={!shop || !payment || (accounts.length > 0 && !accounts.includes(account))} onClick={() => void copyInfo()}>复制下单资料</Button>
              : <>{payment && <Checkbox disabled={mutation.isPending} checked={confirmed}
                  onChange={e => setConfirmed(Boolean(e.target.checked))}>{quick ? '确认登记整单已付' : '确认按待付款提交'}</Checkbox>}
                <Button theme="solid" style={{ marginLeft: 16 }} type="primary"
                  disabled={preview.isFetching || !shop || !confirmed || !payment || !account.trim() ||
                    (names.length > 0 && !names.includes(salesperson)) ||
                    (accounts.length > 0 && !accounts.includes(account)) || Object.values(receiver).some(v => !v.trim())}
                  loading={mutation.isPending} onClick={() => mutation.mutate()}>提交到聚水潭</Button></>}
            </div>
          </>}
        </>}
      </div>
    </Modal>}
  </>
}
