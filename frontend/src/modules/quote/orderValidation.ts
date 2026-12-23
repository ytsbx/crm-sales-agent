const landlineHint = '请填写完整固话（至少7位数字），没有可留空'
const zipHint = '邮编应为6位数字，不清楚可留空'

export function deliveryErrors({ landline, receiver_zip }: { landline: string; receiver_zip: string }) {
  const phone = landline.trim()
  const zip = receiver_zip.trim()
  const errors: Partial<Record<'landline' | 'receiver_zip' | 'seller_note' | 'buyer_message', string>> = {}
  if (phone && (!/^[0-9() +-]{7,24}$/.test(phone) || phone.replace(/\D/g, '').length < 7)) {
    errors.landline = landlineHint
  }
  if (zip && !/^[0-9]{6}$/.test(zip)) errors.receiver_zip = zipHint
  return errors
}

const fieldHints = new Map(Object.entries({
  delivery_method: '请选择配送方式', landline: landlineHint, receiver_zip: zipHint, receiver_phone: '请填写完整的收货手机号',
  receiver_name: '请核对收货人姓名', province: '请核对省份', city: '请核对城市',
  district: '请核对区县', address: '请核对详细地址', shop_id: '请重新选择店铺',
  wms_co_id: '请重新选择发货仓库', lc_id: '请核对快递公司', staff_name: '请核对业务员',
  buyer_account: '请核对买家账号', seller_note: '请核对卖家备注', offline_note: '请核对线下备注',
  buyer_message: '请核对买家留言', fingerprint: '请刷新报价后重新核对订单',
  manual_payment: '请核对手工支付信息', confirm_quick: '请核对快速支付确认',
  confirm_manual: '请核对手工支付确认', confirm_unpaid: '请核对待付款确认', monthly: '请核对月结选项',
}))

export function orderErrorMessage(message: string) {
  const prefix = '参数校验失败：'
  if (!message.startsWith(prefix)) return '提交未确认，' + message
  const hints = message.slice(prefix.length).split('、').map(field =>
    fieldHints.get(field.split('.')[0]) ?? '请核对订单信息或联系管理员')
  return '未提交，' + [...new Set(hints)].join('；')
}
