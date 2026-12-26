import { useNavigate } from 'react-router-dom'
import { OrderNumber } from '../../shared/components/OrderNumber'
import './quote-order.css'
import { deliveryErrors } from './orderValidation'
import { inFlight, startOrder, useOrderTasks, type Receipt } from './orderTasks'
import { IconArrowRight } from '@douyinfe/semi-icons'
import { customerAddressToSave, customerOrderAddress, pastedOrderAddress } from './customerOrderAddress'
import { getCustomer, listContacts, updateCustomer } from '../../shared/api/customer'
import { usePermissions } from '../../shared/hooks/permissions'
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Checkbox, Input, Modal, Select, RadioGroup, Radio } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import type { FreightInfo } from '../../shared/api/quote'
import { formatMoney, formatUnitPrice, toTwoDecimals } from '../../shared/components/money'

const requiredMark = <span className="qo-required" aria-label="必填" role="img">*</span>

const receiverFields = [
  ['receiver_name', '收货人'], ['receiver_phone', '手机'],
  ['province', '省'], ['city', '市'], ['district', '区县'], ['address', '详细地址'],
] as const
type Receiver = Record<typeof receiverFields[number][0], string>
type Preview = {
  customer_id: number
  specs?: (string | null)[]
  cancelled_order_id?: string | null
  items: { name?: string; sku_id: string; qty: number; price: string; amount: string }[]
  tax_in_price?: boolean
  tax_allocated?: boolean
  pay_amount: string
  freight: string
  freight_info?: FreightInfo
  fingerprint: string
  manual_methods?: string[]
  quick_enabled?: boolean
  buyer_account: string
  linked_shop_ids?: string[]
  sales_names?: string[]
  staff_display?: Record<string, string>
  default_staff_name?: string | null
  warehouses?: Record<string, string>
  carriers?: Record<string, string>
  shops: { id: string; name: string | null }[]
  record: Receipt | null
}
const emptyPay = { payment: '', amount: '', pay_date: '', outer_pay_id: '', buyer_account: '', seller_account: '' }
const blankReceiver = { receiver_name: '', receiver_phone: '', province: '', city: '', district: '', address: '' }

export default function QuoteOrderButton({ quoteId, versionId, customerAddress, customerId, customerName, quoteNo, beforeOpen, prominent = false, label = '下单' }: { beforeOpen?: () => Promise<boolean>; prominent?: boolean; label?: string; customerId?: number | null; customerName?: string | null; quoteNo: string; customerAddress?: string | null; quoteId: number; versionId: number }) {
  const path = `/quotes/${quoteId}/versions/${versionId}/jst-order-submission`
  const task = useOrderTasks(state => state.tasks.find(t => t.quoteId === quoteId))
  const pending = !!task && inFlight(task)
  const [open, setOpen] = useState(false)
  const [pay, setPay] = useState(emptyPay)
  const [payment, setPayment] = useState('')
  const [staff, setStaff] = useState('')
  const [monthly, setMonthly] = useState(false)
  const [note, setNote] = useState('')
  const [extra, setExtra] = useState({ landline: '', receiver_zip: '', seller_note: '', buyer_message: '' })
  const errors = deliveryErrors(extra)
  const extraInput = (key: keyof typeof extra, label: string, maxLength: number) => <label>{label}
    <Input aria-label={label} placeholder="选填" disabled={pending} maxLength={maxLength}
      validateStatus={errors[key] ? 'error' : undefined}
      aria-describedby={errors[key] ? `qo-${key}-error` : undefined}
      value={extra[key]} onChange={value => {
        setExtra(prev => ({ ...prev, [key]: value }))
        setConfirmed(false)
      }} />
    {errors[key] && <small className="qo-field-error" id={`qo-${key}-error`}>{errors[key]}</small>}
  </label>
  const [warehouse, setWarehouse] = useState('')
  const [deliveryMethod, setDeliveryMethod] = useState('')
  const [carrier, setCarrier] = useState('')
  const [selectedShop, setShop] = useState('')
  const [pastedAddress, setPastedAddress] = useState('')
  const [addressHint, setAddressHint] = useState('')
  const [edits, setReceiver] = useState<Partial<Receiver>>({})
  const { can } = usePermissions()
  const navigate = useNavigate()
  const canOpenOrder = can('order:view')
  const [confirmed, setConfirmed] = useState(false)
  const queryClient = useQueryClient()
  const preview = useQuery({
    queryKey: ['quote-order-submission', path], queryFn: () => api.get<Preview>(path),
    enabled: open, retry: false, staleTime: 0, gcTime: 0,
  })
  function applyPastedAddress(text: string) {
    setPastedAddress(text)
    setConfirmed(false)
    const parsed = pastedOrderAddress(text)
    if (!parsed) {
      setAddressHint(/^[+0-9（）() -]+$/.test(text.trim())
        ? '请粘贴一个完整的11位手机号，原信息已保留'
        : '请补充省、市后再识别，原信息已保留')
      return
    }
    const changedName = 'receiver_name' in parsed && parsed.receiver_name && parsed.receiver_name !== receiver.receiver_name
    const clearPhone = changedName && !parsed.receiver_phone
    setReceiver(previous => ({ ...previous, ...parsed, ...(clearPhone ? { receiver_phone: '' } : {}) }))
    if (!('province' in parsed)) {
      setAddressHint('receiver_name' in parsed
        ? '已填入收货人和手机号，地址未变，请核对'
        : '已填入手机号，请核对收货人和地址')
      return
    }
    const missing = [!parsed.city && '市', !parsed.district && '区县', !parsed.address && '详细地址', (clearPhone || parsed.receiver_phone === '') && '完整手机号'].filter(Boolean)
    setAddressHint(missing.length
      ? `已识别${[...new Set([parsed.province, parsed.city, parsed.district].filter(Boolean))].join('')}，请补充${missing.join('、')}`
      : '地址已填入，请核对收货人、手机和地址')
  }

  const data = preview.data
  const id = data?.customer_id
  const profile = useQuery({
    queryKey: ['order-prefill', id, path], enabled: open && !!id && !data?.record && can('customer:view'),
    retry: false, gcTime: 0, refetchOnWindowFocus: false, refetchOnReconnect: false,
    queryFn: async () => {
      const customer = await getCustomer(id!)
      if (customer.id !== id) throw new Error('客户信息已变更')
      const people = customer.customer_type === '个人'
        ? [{ name: customer.name, mobile: customer.phone, is_primary: true }]
        : await listContacts(id!).then(rows => rows.filter(c => !c.customer_id || c.customer_id === id)).catch(() => [])
      return { customer, people }
    },
  })
  const people = profile.data?.people ?? []
  const primary = people.filter(p => p.is_primary)
  const person = people.length === 1 ? people[0] : primary.length === 1 ? primary[0] : undefined
  function contactFields(p?: typeof person) {
    const name = p?.name?.trim() ?? ''
    const phone = p?.mobile?.trim() ?? ''
    return { receiver_name: /[*＊]/.test(name) ? '' : name,
      receiver_phone: /^[0-9+() -]{7,24}$/.test(phone) ? phone : '' }
  }
  const address = profile.data ? profile.data.customer.address : id === customerId ? customerAddress : ''
  const receiver: Receiver = { ...blankReceiver, ...customerOrderAddress(/[*＊]/.test(address ?? '') ? '' : address),
    ...contactFields(person), ...edits }
  const draftAddress = customerAddressToSave(receiver)
  const addressChanged = draftAddress !== customerAddressToSave(customerOrderAddress(address))
  const saveAddress = useMutation({
    mutationFn: async ({ customer, next }: { customer: number; next: string }) => {
      if (!next || next.length > 255 || customer !== id || customer !== customerId ||
          customer !== profile.data?.customer.id || !can('customer:update')) {
        throw new Error('请核对客户和完整收货地址')
      }
      return updateCustomer(customer, { address: next })
    },
    retry: false,
    onSuccess: (_, { customer, next }) => {
      queryClient.setQueryData<typeof profile.data>(['order-prefill', customer, path], old =>
        old && { ...old, customer: { ...old.customer, address: next } })
      for (const queryKey of [['customer', customer], ['customers'], ['quotes'], ['order-prefill', customer]]) {
        void queryClient.invalidateQueries({ queryKey })
      }
    },
  })
  const mapped = data?.shops.filter(s => data.linked_shop_ids?.includes(s.id)) ?? []
  const shop = selectedShop || (mapped.length === 1 ? mapped[0].id : data?.shops.length === 1 ? data.shops[0].id : '')
  const account = data?.buyer_account ?? ''
  const names = data?.sales_names ?? []
  const salesperson = staff || data?.default_staff_name || ''
  const quick = payment === '快速支付'
  const manual = payment === '手工添加支付信息'
  const paid = /^\d{1,14}(?:\.\d{1,2})?$/.test(pay.amount) ? Number(pay.amount) : 0
  const manualReady = data?.manual_methods?.includes(pay.payment) && Object.values(pay).every(v => v.trim())
    && paid > 0 && paid <= Number(data.pay_amount)
  const missingFields = receiverFields.filter(([key]) => !receiver[key].trim()).map(([, label]) => label)
  const phone = receiver.receiver_phone.trim()
  const phoneInvalid = Boolean(phone) &&
    (!/^[0-9+() -]{7,24}$/.test(phone) || phone.replace(/\D/g, '').length < 7)
  const paymentHint = !payment ? '请选择付款方式'
    : quick && !data?.quick_enabled ? '请改选其他付款方式'
    : manual && !manualReady ? '请补全并核对付款明细'
    : !confirmed ? '请勾选下方的付款确认' : ''
  const submitHint = saveAddress.isPending ? '正在保存客户地址' : profile.isFetching || preview.isFetching ? '正在核对订单信息，请稍候'
    : [
        !shop && '请选择店铺',
        !account.trim() && '缺少买家账号，请核对客户档案',
        names.length > 0 && !names.includes(salesperson) && '请选择业务员',
        missingFields.length > 0 && '请填写' + missingFields.join('、'),
        phoneInvalid && '请填写完整的收货手机号',
        errors.landline && '请核对固话',
        errors.receiver_zip && '请核对邮编',
        !deliveryMethod && '请选择配送方式',
        paymentHint,
      ].filter(Boolean).join('，')
  const updatePay = (field: keyof typeof pay, value: string) => {
    setPay(current => ({ ...current, [field]: value }))
    setConfirmed(false)
  }
  function submit(recheck: boolean) {
    if (pending || saveAddress.isPending || !data || (!recheck && (submitHint || data.record))) return
    const origin = window.location.href
    const started = startOrder({ quoteId, versionId, quoteNo, path }, recheck ? undefined : {
      ...receiver, ...extra, delivery_method: deliveryMethod, lc_id: carrier || undefined, wms_co_id: warehouse || undefined,
      buyer_account: account || undefined, offline_note: note.trim(),
      shop_id: shop, fingerprint: data?.fingerprint, monthly, staff_name: salesperson || undefined,
      confirm_unpaid: confirmed && !quick && !manual, confirm_quick: confirmed && quick,
      confirm_manual: confirmed && manual,
      manual_payment: manual ? { ...pay, pay_date: pay.pay_date.replace('T', ' ') + (pay.pay_date.length === 16 ? ':00' : '') } : undefined,
    }, orderId => {
      if (canOpenOrder && window.location.href === origin) {
        void navigate(`/orders/jst/${encodeURIComponent(orderId)}`)
      }
    })
    if (started) {
      setOpen(false)
      setConfirmed(false)
      warehouseQuery.reset()
    }
  }
  const warehouseQuery = useMutation({
    mutationFn: () => api.post<Receipt>(path + '/recheck', {}),
    retry: false,
  })
  const receipt = warehouseQuery.data || data?.record
  const warehouseName = (code: string) => data?.warehouses?.[code] ?? `仓库编号 ${code}`

  function close() {
    if (saveAddress.isPending) return
    saveAddress.reset()
    warehouseQuery.reset()
    setOpen(false)
    setNote('')
    setPayment('')
    setPay(emptyPay)
    setStaff('')
    setMonthly(false)
    setWarehouse('')
    setCarrier('')
    setDeliveryMethod('')
    setExtra({ landline: '', receiver_zip: '', seller_note: '', buyer_message: '' })
    setShop('')
    setReceiver({})
    setPastedAddress('')
    setAddressHint('')
    setConfirmed(false)
  }

  const [preparing, setPreparing] = useState(false)
  async function openOrder() {
    if (task?.stage === 'unknown') {
      startOrder(task)
      return
    }
    if (beforeOpen) {
      if (preparing) return
      setPreparing(true)
      try {
        if (!await beforeOpen()) return
      } finally {
        setPreparing(false)
      }
    }
    setOpen(true)
  }
  const actionLabel = preparing ? '核对中' : pending ? (task.stage === 'checking' ? '回查中' : '提交中') : task?.stage === 'unknown' ? '回查原单' : label
  return <>
    {prominent ? (
      <button className="quote-place-order" type="button" disabled={pending || preparing} onClick={openOrder}>
        <span>{actionLabel}</span>
        <IconArrowRight aria-hidden="true" />
      </button>
    ) : (
      <Button size="small" theme="borderless" disabled={pending || preparing} onClick={openOrder}>{actionLabel}</Button>
    )}
    {open && <Modal visible title={receipt ? (receipt.order_id ? '聚水潭已接单' : '核对聚水潭订单') : '聚水潭下单'} onCancel={close} footer={null} width={receipt ? 'min(500px, 94vw)' : 'min(1180px, 96vw)'}
      style={receipt ? undefined : { margin: '16px auto' }} maskClosable={!pending}>
      <div className="quote-order-form">
        {preview.isPending && <p role="status">正在核对报价</p>}
        {preview.error && <p role="alert">{preview.error.message}</p>}
        {receipt && <div className="qo-receipt" role="status">
          {!receipt.order_id && <div className="qo-review">
            <strong>{pending ? '正在查询聚水潭订单' : receipt.review_status || '订单状态待确认'}</strong>
            <div>{receipt.review_status ? '仅回查原单，不会重新提交' : '请按线上订单号查询下单结果'}</div>
          </div>}
          {receipt.so_id && <div className="qo-reference"><span>线上订单号</span>
            <strong><OrderNumber id={receipt.so_id} /></strong>
          </div>}
          {(receipt.order_id || receipt.observed_order_id) && <div className="qo-reference"><span>{receipt.order_id ? '聚水潭单号' : '待核实单号'}</span>
            <strong><OrderNumber id={receipt.order_id || receipt.observed_order_id!} /></strong>
          </div>}
          {receipt.delivery_method && <p>配送方式 · {receipt.delivery_method}</p>}
          {receipt.order_id && receipt.manual_amount && <p>已核对{receipt.manual_method}付款 {formatMoney(receipt.manual_amount, 'CNY')}</p>}
          {receipt.order_id && receipt.quick && <p>已核对聚水潭快速支付记录</p>}
          {receipt.order_id && receipt.monthly && <p>已核对月结标签</p>}
          {receipt.order_id && receipt.staff_verified && <p>聚水潭订单业务员　{receipt.staff_name}</p>}
          {receipt.staff_mismatch && <p role="alert">聚水潭返回的业务员信息不一致，请核对原单</p>}
          {receipt.order_id && receipt.order_name_verified && !receipt.staff_verified && <p>聚水潭创建人　{receipt.staff_name} · 业务员归属待确认</p>}
          {receipt.order_id && receipt.wms_co_id && <>
            {receipt.warehouse_status === 'matched'
              ? <p>发货仓库已核对 · {warehouseName(receipt.wms_co_id)}</p>
              : <div className="qo-review" role="alert">
                  <strong>{receipt.warehouse_status === 'mismatch' ? '发货仓库不一致' : '发货仓库待确认'}</strong>
                  <div>所选仓库 · {warehouseName(receipt.wms_co_id)}</div>
                  <div>{warehouseQuery.data ? '本次回查' : '首次核对'} · {receipt.actual_warehouses?.map(warehouseName).join('、') || '暂未指定'}{receipt.warehouse_status === 'pending' && !!receipt.actual_warehouses?.length && '（部分未返回）'}</div>
                  <p>请在发货前核对原单，无需重新下单</p>
                  <Button size="small" loading={warehouseQuery.isPending}
                    onClick={() => warehouseQuery.mutate()}>重新核对仓库</Button>
                  {warehouseQuery.error && <p>{warehouseQuery.error.message}</p>}
                </div>}
          </>}
          {receipt.crm_label_missing && <p role="alert">聚水潭未返回 CRM 标签，请核对原单，无需重新下单</p>}
          {receipt.carrier_mismatch && <p role="alert">请在聚水潭核对实际快递公司，无需重新下单</p>}
          <div className="qo-receipt-actions">
            {!receipt.order_id && <small>仅查询原单，不会重复下单</small>}
            <Button type="tertiary" disabled={pending} onClick={close}>关闭</Button>
            {!receipt.order_id && <Button theme="outline" loading={pending} disabled={pending}
              onClick={() => submit(true)}>回查原单</Button>}
          </div>
        </div>}
        {data && !receipt && <>
          <div className="qo-layout">
            {!!data.shops.length && (
              <div className="qo-address-paste">
                <label htmlFor="quote-order-address-paste">粘贴收货信息</label>
                <textarea id="quote-order-address-paste" rows={3} maxLength={400} value={pastedAddress}
                  disabled={pending} placeholder="可粘贴完整收货信息、姓名和手机号，或仅手机号"
                  onChange={event => { setPastedAddress(event.target.value); setAddressHint('') }}
                  enterKeyHint="done"
                  onKeyDown={event => {
                    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing || event.keyCode === 229) return
                    event.preventDefault()
                    event.stopPropagation()
                    const text = event.currentTarget.value
                    if (!event.repeat && !pending && text.trim()) applyPastedAddress(text)
                  }}
                  onPaste={event => {
                    const text = event.clipboardData.getData('text/plain')
                    if (!text.trim()) return
                    event.preventDefault()
                    applyPastedAddress(text.slice(0, 400))
                  }} />
                <div>
                  <Button size="small" theme="outline" disabled={pending || !pastedAddress.trim()}
                    onClick={() => applyPastedAddress(pastedAddress)}>识别并填入</Button>
                  {addressHint && <small role="status">{addressHint}</small>}
                </div>
              </div>
            )}
            <section className="qo-fields">
              <div className="qo-customer">
                <strong>{profile.data?.customer.name || (id === customerId && customerName) || '报价客户'}</strong>
                <span>报价单 {quoteNo}</span>
              </div>
          {!data.shops.length ? <p role="status">正式店铺的下单权限尚未启用</p> : <>
            <div className="qo-shop">
              <label><span>聚水潭店铺{requiredMark}</span><Select aria-label="聚水潭店铺" style={{ width: '100%' }} value={shop || undefined}
                placeholder="搜索店铺名称或编号"
                filter={(input, option) => input.trim().toLowerCase().split(/\s+/)
                  .every(part => String(option.label ?? '').toLowerCase().includes(part))}
                optionList={data.shops.map(({ id, name }) => ({ label: name ? `${name} · ${id}` : id, value: id }))}
                disabled={pending} onChange={v => { setShop(String(v ?? '')); setConfirmed(false) }} /></label>
              <label>买家账号（客户编号）<input className="qo-fixed-buyer" aria-label="买家账号" value={account} readOnly /></label>
              <label><span>业务员{names.length > 0 && requiredMark}</span><Select aria-label="聚水潭业务员" style={{ width: '100%' }}
                value={salesperson || undefined} disabled={pending || !names.length}
                placeholder={names.length ? '搜索姓名或聚水潭账号' : '暂无已绑定业务员'}
                filter={(input, option) => [option.value, data.staff_display?.[String(option.value)]]
                  .some(name => String(name ?? '').toLowerCase().includes(input.trim().toLowerCase()))}
                optionList={names.map(value => ({ label: value, value }))}
                onChange={v => { setStaff(String(v ?? '')); setConfirmed(false) }} /></label>
            </div>
            <div className="qo-recipient">
              <strong>收货与配送</strong>
              {people.length > 1 ? <Select aria-label="选择客户联系人" placeholder="选择客户联系人"
                disabled={pending} filter style={{ width: 210 }}
                optionList={people.map((p, i) => ({ value: String(i), label: [p.name, p.mobile].filter(Boolean).join(' · ') }))}
                onChange={v => { setReceiver(x => ({ ...x, ...contactFields(people[Number(v)]) })); setConfirmed(false) }} />
                : <small>{profile.isFetching ? '正在读取客户档案' : person || address ? '请核对档案信息' : '请填写收货信息'}</small>}
            </div>
            <div className="qo-delivery">
              {receiverFields.slice(0, 2).map(([key, label]) => <label key={key}>
                <span>{label}{requiredMark}</span>
                <Input aria-label={label} value={receiver[key]}
                  validateStatus={key === 'receiver_phone' && phoneInvalid ? 'error' : undefined}
                  aria-describedby={key === 'receiver_phone' && phoneInvalid ? 'qo-receiver-phone-error' : undefined}
                  onChange={value => {
                    setConfirmed(false)
                    setReceiver(x => ({ ...x, [key]: value, ...(key === 'receiver_name' && edits.receiver_phone === undefined ? { receiver_phone: '' } : {}) }))
                  }}
                  disabled={pending} />
                {key === 'receiver_phone' && phoneInvalid && (
                  <small className="qo-field-error" id="qo-receiver-phone-error">请填写完整的收货手机号</small>
                )}
              </label>)}
              {data.warehouses && <label>发货仓库
                <Select aria-label="发货仓库" style={{ width: '100%' }} showClear
                  disabled={pending} placeholder="由聚水潭分配" value={warehouse || undefined}
                  optionList={Object.entries(data.warehouses).map(([value, label]) => ({ value, label }))}
                  onChange={v => { setWarehouse(String(v ?? '')); setConfirmed(false) }} />
              </label>}
              {extraInput('landline', '固话', 24)}
              {extraInput('receiver_zip', '邮编', 6)}
              {data.carriers && <label>快递公司
                <Select aria-label="快递公司" style={{ width: '100%' }} showClear
                  disabled={pending} placeholder="未设定快递公司" value={carrier || undefined}
                  filter={(input, option) => input.trim().toLowerCase().split(/\s+/)
                    .every(part => (String(option.label) + ' ' + String(option.value)).toLowerCase().includes(part))}
                  optionList={[{ label: '未设定快递公司', value: '' },
                    ...Object.entries(data.carriers).map(([value, label]) => ({ label, value }))]}
                  onChange={v => { setCarrier(String(v ?? '')); setConfirmed(false) }} />
              </label>}
              {receiverFields.slice(2).map(([key, label]) => <label key={key} className={key === 'address' ? 'qo-address' : undefined}><span>{label}{requiredMark}
                {key === 'address' && address?.trim() && !addressChanged && draftAddress &&
                  <small style={{ marginLeft: 8, color: 'var(--semi-color-text-2)' }}>客户档案</small>}
                </span>
                <Input aria-label={label} value={receiver[key]} onChange={value => {
                    setConfirmed(false)
                    setReceiver(x => ({ ...x, [key]: value, ...(key === 'receiver_name' && edits.receiver_phone === undefined ? { receiver_phone: '' } : {}) }))
                  }}
                  disabled={pending} />
              </label>)}
              {id && id === customerId && profile.data?.customer.id === id && can('customer:update') && (
                <div className="qo-save-address">
                  <small role="status">
                    {saveAddress.isError ? saveAddress.error.message
                      : draftAddress.length > 255 ? '客户档案地址最多 255 个字符'
                      : !draftAddress ? '填完整省市区和详细地址后可保存'
                      : !addressChanged ? '已使用客户档案地址'
                      : '仅本单使用，保存后下次自动填入'}
                  </small>
                  <Button size="small" theme="outline" loading={saveAddress.isPending}
                    disabled={pending || profile.isFetching || saveAddress.isPending || !addressChanged ||
                      !draftAddress || draftAddress.length > 255}
                    onClick={() => saveAddress.mutate({ customer: id, next: draftAddress })}>
                    保存到客户档案
                  </Button>
                </div>
              )}
              <fieldset className="qo-delivery-method" disabled={pending}>
                <legend>配送方式{requiredMark}</legend>
                {['现付+送货上门', '现付自提', '到付送货上门', '到付自提'].map(method =>
                  <label key={method}>
                    <input type="radio" required name="delivery-method" value={method}
                      checked={deliveryMethod === method}
                      onChange={() => { setDeliveryMethod(method); setConfirmed(false) }} />
                    {method}
                  </label>)}
              </fieldset>
              <div className="qo-messages">
              {extraInput('buyer_message', '买家留言', 150)}
              {extraInput('seller_note', '卖家备注（补充）', 150)}
              <label className="qo-note">线下备注<Input aria-label="线下备注" value={note} maxLength={150}
              placeholder="选填" disabled={pending} onChange={v => { setNote(v); setConfirmed(false) }} /></label>
              </div>
              <small style={{ gridColumn: '1 / -1' }}>卖家备注自动带入收件人、地址、电话和配送方式，补充备注放在最后</small>
            </div>
              {manual && <fieldset disabled={pending} className="qo-manual-pay">
                <legend>付款明细</legend>
                <label><span>支付方式{requiredMark}</span><Select aria-label="支付方式" placeholder="请选择" style={{ width: '100%' }}
                  disabled={pending} value={pay.payment || undefined}
                  optionList={data.manual_methods?.map(value => ({ value, label: value }))}
                  onChange={v => updatePay('payment', String(v ?? ''))} /></label>
                <label><span>实付金额（元）{requiredMark}</span><Input aria-label="实付金额" inputMode="decimal" value={pay.amount}
                  placeholder="只收到定金就填定金金额" onChange={v => updatePay('amount', v)} /></label>
                <label><span>付款时间（北京时间）{requiredMark}</span><input type="datetime-local" step="1" value={pay.pay_date}
                  onChange={e => updatePay('pay_date', e.target.value)} /></label>
                <label><span>支付流水号{requiredMark}</span><Input maxLength={50} value={pay.outer_pay_id} onChange={v => updatePay('outer_pay_id', v)} /></label>
                <label><span>付款账号（客户）{requiredMark}</span><Input maxLength={200} value={pay.buyer_account} onChange={v => updatePay('buyer_account', v)} /></label>
                <label><span>收款账号（公司）{requiredMark}</span><Input maxLength={50} value={pay.seller_account} onChange={v => updatePay('seller_account', v)} /></label>
                {pay.amount && (!paid || paid > Number(data.pay_amount)) && <small role="alert">金额须大于零、最多两位小数且不超过应付金额</small>}
              </fieldset>}
          </>}
            </section>
            <aside className="qo-review">
              <h3>订单明细{data.tax_in_price && '（单价含税）'}</h3>
              {data.tax_allocated && <small>含税单价已四舍五入，行金额按报价分摊税额，整单应付不变</small>}
              <div className="qo-items">
                {data.items.map((row, i) => <div className="qo-item" key={i}>
                  <div><strong>{row.name || row.sku_id}</strong>{row.name && row.name !== row.sku_id && <small>{row.sku_id}</small>}{data.specs?.[i] && <small>{data.specs[i]}</small>}</div>
                  <div className="qo-item-price">
                    <span>{formatUnitPrice(row.price, 'CNY')} × {row.qty}</span>
                    <strong>{formatMoney(row.amount, 'CNY')}</strong>
                  </div>
                </div>)}
              </div>
              <div className="qo-freight">
                {data.freight_info && <div className="qo-line">运费承担方<span>{data.freight_info.payer}</span></div>}
                {data.freight_info?.has_company && <div className="qo-line">
                  <span>公司承担运费 <small>不向客户收取</small></span>
                  <span>{data.freight_info.company_estimate == null ? '未填写' : formatMoney(data.freight_info.company_estimate, 'CNY')}</span>
                </div>}
                <div className="qo-line">客户另付运费<span>{formatMoney(toTwoDecimals(data.freight), 'CNY')}</span></div>
              </div>
              <div className="qo-line qo-total">聚水潭应付<strong>{formatMoney(data.pay_amount, 'CNY')}</strong></div>
              {!!data.shops.length && <div className="qo-payment">
              <div style={{ display: 'flex', justifyContent: 'space-between' }}><strong>付款方式{requiredMark}</strong>
                <Checkbox disabled={pending} checked={monthly}
                  onChange={e => { setMonthly(Boolean(e.target.checked)); setConfirmed(false) }}>月结（业务用）</Checkbox>
              </div>
              <RadioGroup direction="vertical" value={payment} disabled={pending}
                onChange={e => { setPayment(String(e.target.value)); setConfirmed(false) }}>
                <Radio value="待付款">待付款</Radio>
                <Radio disabled={!data.quick_enabled} value="快速支付">快速支付（聚水潭登记已付）</Radio>
                {!!data.manual_methods?.length && <Radio value="手工添加支付信息">手工添加支付信息</Radio>}
              </RadioGroup>
              {!data.quick_enabled && <small>快速支付暂未开放，请选择其他付款方式</small>}
              {quick && !manual &&
                <div role="status">聚水潭将登记已付 {formatMoney(data.pay_amount, 'CNY')}，订单进入待审核状态{monthly && '，月结仍以财务收款标签为准'}</div>
              }

            </div>
              }
            </aside>
          </div>
          {!!data.shops.length &&
            <div className="qo-actions">
              <div className="qo-submit-info">
                <div role="status" className="qo-submit-hint">{pending ? '后台处理中' : submitHint}</div>
                <small>{canOpenOrder ? '聚水潭接单后自动打开订单详情' : '接单后可在下单进度中复制单号'}</small>
              </div>
              <>{payment && <Checkbox disabled={pending || (manual && !manualReady)} checked={confirmed}
                  onChange={e => setConfirmed(Boolean(e.target.checked))}>{manual ? '确认已收款并登记 ' + (paid ? formatMoney(pay.amount, 'CNY') : '') : quick ? '确认登记整单已付' : '确认按待付款提交'}{requiredMark}</Checkbox>}
                <Button theme="solid" type="primary"
                  disabled={!!submitHint || pending}
                  loading={pending} onClick={() => submit(false)}>提交到聚水潭</Button></>
            </div>
          }
        </>}
      </div>
    </Modal>}
  </>
}
