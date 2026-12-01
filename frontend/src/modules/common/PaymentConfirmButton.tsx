import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Banner, Button, Modal, TextArea, Toast } from '@douyinfe/semi-ui'
import { confirmPayment, previewPaymentConfirmation, type Payment } from '../../shared/api/order'
import { formatMoney } from '../../shared/components/money'
import FormLabel from '../../shared/components/FormLabel'
import PaymentVoucherControl from './PaymentVoucherControl'

export default function PaymentConfirmButton({ payment, label, onChanged }: {
  payment: Payment
  label: string
  onChanged: () => void
}) {
  const [open, setOpen] = useState(false)
  const [reason, setReason] = useState('')
  const preview = useQuery({
    queryKey: ['payment-confirm-preview', payment.id],
    queryFn: () => previewPaymentConfirmation(payment.id),
    enabled: open,
  })
  const data = preview.data
  const excess = data && data.overpayment_amount_exact !== '0.00' ? data.overpayment_amount_exact : null
  const mutation = useMutation({
    mutationFn: () => confirmPayment(payment.id, excess ? {
      overpayment_amount: excess, overpayment_reason: reason.trim(),
    } : undefined),
    onSuccess: () => {
      setOpen(false)
      Toast.success('回款已确认，已收金额和各期分配已更新。')
      onChanged()
    },
    onError: () => { void preview.refetch() },
  })

  return <>
    <Button size="small" theme="borderless" onClick={() => {
      setReason('')
      mutation.reset()
      setOpen(true)
    }}>{label}</Button>
    <Modal
      width={500}
      visible={open}
      title={excess ? '核对超额到账' : '确认收到这笔回款？'}
      onCancel={() => { if (!mutation.isPending) setOpen(false) }}
      onOk={() => mutation.mutate()}
      okText={excess ? '确认超额到账' : '确认回款'}
      cancelText="取消"
      confirmLoading={mutation.isPending}
      okButtonProps={{ disabled: !preview.isSuccess || preview.isFetching ||
        Boolean(excess && (!data?.voucher_file_id || reason.trim().length < 2)) }}
    >
      <div className="receivable-picker">
        {preview.isPending && <div role="status">正在核对订单未收金额…</div>}
        {preview.isError && <Banner type="warning" closeIcon={null} description={
          <span>{preview.error.message} <Button size="small" theme="borderless" onClick={() => void preview.refetch()}>重试</Button></span>
        } />}
        {data && <>
          <p className="workflow-guide">
            到账日期 {payment.received_date} · 回款金额 <strong>{formatMoney(data.received_amount_exact, payment.currency)}</strong>
            {' · 整单未收 '}{formatMoney(data.outstanding_amount_exact, payment.currency)}
          </p>
          {excess ? <>
            <Banner type="warning" closeIcon={null}
              description={`本笔超出整单未收 ${formatMoney(excess, payment.currency)}。请核对银行实际到账并上传回款凭证。`} />
            <PaymentVoucherControl payment={{ ...payment, voucher_file_id: data.voucher_file_id }} onChanged={() => {
              void preview.refetch()
            }} />
            <div>
              <FormLabel required>超额到账原因</FormLabel>
              <TextArea aria-label="超额到账原因" value={reason} maxLength={255} rows={2}
                disabled={mutation.isPending} onChange={setReason} />
            </div>
          </> : <p className="workflow-guide">请核对实际到账。确认后计入实收，并按规则分配到应收期。</p>}
        </>}
        {mutation.error && <Banner type="warning" closeIcon={null} description={mutation.error.message} />}
      </div>
    </Modal>
  </>
}
