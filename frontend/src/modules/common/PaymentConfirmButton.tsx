import { useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Banner, Button, Modal, TextArea, Toast } from '@douyinfe/semi-ui'
import { ApiError } from '../../shared/api/client'
import { confirmPayment, getPayment, previewPaymentConfirmation, type Payment } from '../../shared/api/order'
import { formatMoney } from '../../shared/components/money'
import { paymentCents, paymentMoney } from '../../shared/payment-allocation'
import { currentAuthEpoch } from '../../shared/store/auth'
import FormLabel from '../../shared/components/FormLabel'
import GuardedButton from '../../shared/components/GuardedButton'
import PaymentVoucherControl from './PaymentVoucherControl'
import './payment-confirm.css'

export default function PaymentConfirmButton({ payment, label, onChanged }: {
  payment: Payment
  label: string
  onChanged: () => void
}) {
  const [open, setOpen] = useState(false)
  const [reason, setReason] = useState('')
  const [needsStatusCheck, setNeedsStatusCheck] = useState(false)
  const [stillPending, setStillPending] = useState(false)
  const preview = useQuery({
    queryKey: ['payment-confirm-preview', payment.id],
    queryFn: () => previewPaymentConfirmation(payment.id),
    enabled: open,
  })
  const data = preview.data
  const excess = data && data.overpayment_amount_exact !== '0.00' ? data.overpayment_amount_exact : null
  const remainingCents = data
    ? paymentCents(data.outstanding_amount_exact) - paymentCents(data.received_amount_exact)
    : 0n
  const remainingAfterConfirmation = paymentMoney(remainingCents > 0n ? remainingCents : 0n)
  const mutation = useMutation({
    mutationFn: async () => {
      const epoch = currentAuthEpoch()
      if (!needsStatusCheck) {
        try {
          return await confirmPayment(payment.id, excess ? {
            overpayment_amount: excess, overpayment_reason: reason.trim(),
          } : undefined)
        } catch (error) {
          if (error instanceof ApiError && error.status && error.status < 500 && error.status !== 408) {
            throw error
          }
          setNeedsStatusCheck(true)
        }
      }
      if (currentAuthEpoch() !== epoch) return null
      const record = await getPayment(payment.id).catch(() => null)
      return currentAuthEpoch() === epoch ? record : null
    },
    onSuccess: async (record) => {
      if (!record) return
      if (record.status === 'pending') {
        const updated = await preview.refetch()
        if (!updated.isSuccess) return
        setNeedsStatusCheck(false)
        setStillPending(true)
        return
      }
      setNeedsStatusCheck(false)
      setOpen(false)
      if (record.status === 'confirmed') {
        Toast.success('回款已确认，已收金额和各期分配已更新。')
      } else {
        Toast.info('这笔回款状态已更新，请查看回款记录。')
      }
      onChanged()
    },
    onError: () => { void preview.refetch() },
  })

  const confirmBlocked = !needsStatusCheck && (
    !preview.isSuccess || preview.isFetching ||
    Boolean(excess && (!data?.voucher_file_id || reason.trim().length < 2))
  )
  const confirmBlockReasons = !needsStatusCheck
    ? preview.isFetching ? ['正在核对订单未收金额']
      : preview.isError ? ['请先重试加载回款预览']
      : excess ? [
          ...(!data?.voucher_file_id ? ['请上传回款凭证'] : []),
          ...(reason.trim().length < 2 ? ['请填写超额到账原因（至少 2 个字）'] : []),
        ] : []
    : []

  return <>
    <Button size="small" theme="borderless" onClick={() => {
      setReason('')
      setStillPending(false)
      mutation.reset()
      setOpen(true)
    }}>{label}</Button>
    <Modal
      width={520}
      style={{ maxWidth: 'calc(100vw - 24px)' }}
      visible={open}
      title={needsStatusCheck ? '核对回款状态' : excess ? '核对超额到账' : '确认收到这笔回款？'}
      onCancel={() => { if (!mutation.isPending) setOpen(false) }}
      footer={
        <div className="workflow-modal-actions">
          <Button onClick={() => { if (!mutation.isPending) setOpen(false) }}>取消</Button>
          <GuardedButton type="primary" theme="solid" loading={mutation.isPending}
            disabled={mutation.isPending || confirmBlocked} blockedReasons={confirmBlockReasons}
            onClick={() => {
              if (mutation.isPending) return
              setStillPending(false)
              mutation.mutate()
            }}
          >{needsStatusCheck ? '核对回款状态' : excess ? '确认超额到账' : '确认回款'}</GuardedButton>
        </div>
      }
    >
      <div className="payment-confirm">
        {needsStatusCheck && (
          mutation.isPending
            ? <div role="status">正在核对这笔回款的状态…</div>
            : <Banner type="warning" closeIcon={null} description="暂时无法确认处理结果，请重新核对回款状态。" />
        )}
        {stillPending && (
          <Banner type="info" closeIcon={null} description="这笔回款仍待确认，请核对金额后重试。" />
        )}
        {!needsStatusCheck && preview.isPending && <div role="status">正在核对订单未收金额…</div>}
        {!needsStatusCheck && preview.isError && <Banner type="warning" closeIcon={null} description={
          <span>{preview.error.message} <Button size="small" theme="borderless" onClick={() => void preview.refetch()}>重试</Button></span>
        } />}
        {!needsStatusCheck && data && <>
          <section className="payment-confirm__receipt" aria-label="回款确认摘要">
            <p className="payment-confirm__date">到账日期 <time dateTime={payment.received_date}>{payment.received_date}</time></p>
            <dl className="payment-confirm__amounts">
              <div>
                <dt>本次到账</dt>
                <dd>{formatMoney(data.received_amount_exact, payment.currency)}</dd>
              </div>
              <div>
                <dt>确认前订单未收</dt>
                <dd>{formatMoney(data.outstanding_amount_exact, payment.currency)}</dd>
              </div>
              <div className="payment-confirm__remaining">
                <dt>确认后预计未收</dt>
                <dd>{formatMoney(remainingAfterConfirmation, payment.currency)}</dd>
              </div>
            </dl>
          </section>
          {excess ? <>
            <Banner type="warning" closeIcon={null}
              description={`本笔超出确认前订单未收 ${formatMoney(excess, payment.currency)}。请核对银行实际到账并上传回款凭证。`} />
            <PaymentVoucherControl payment={{ ...payment, voucher_file_id: data.voucher_file_id }} onChanged={() => {
              void preview.refetch()
            }} />
            <div>
              <FormLabel required>超额到账原因</FormLabel>
              <TextArea aria-label="超额到账原因" value={reason} maxLength={255} rows={2}
                disabled={mutation.isPending} onChange={setReason} />
            </div>
          </> : <p className="payment-confirm__note">请核对实际到账。确认后计入实收，并按规则分配到应收期。</p>}
        </>}
        {mutation.error && <Banner type="warning" closeIcon={null} description={mutation.error.message} />}
      </div>
    </Modal>
  </>
}
