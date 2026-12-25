import { invoiceTaxRateError, previewInvoiceTax } from './invoice-tax'
import { useId, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Banner, Input, Modal, Select, Toast, Checkbox } from '@douyinfe/semi-ui'
import { setQuoteInvoice, type QuoteVersion } from '../../shared/api/quote'
import { formatMoney } from '../../shared/components/money'

export default function QuoteInvoiceEditor({version,goods,hasManualTax,onClose,onSaved}:{version:QuoteVersion;goods:string;hasManualTax:boolean;onClose:()=>void;onSaved:()=>void}) {
  const [kind,setKind]=useState<'none'|'normal'|'special'>(version.invoice_type??'none')
  const [rate,setRate]=useState(version.invoice_tax_rate??'0')
  const [replace,setReplace]=useState(false)
  const [included,setIncluded]=useState(Boolean(version.price_includes_tax))
  const rateId = useId()
  const rateError = kind === 'none' ? undefined : invoiceTaxRateError(rate)
  const tax = previewInvoiceTax(goods, rate, included)
  const blockedReason = rateError
    ?? (tax === undefined ? '产品货款暂时无法用于计算税费' : undefined)
    ?? (hasManualTax && !replace ? '请确认替换手动填写的税费' : undefined)
  const mutation=useMutation({mutationFn:()=>setQuoteInvoice(version.id,{invoice_type:kind,tax_rate:rate,price_includes_tax:included,replace_manual_tax:replace}),
    onSuccess:()=>{Toast.success('开票设置已保存，税费已自动计算');onSaved()},onError:(e:Error)=>Toast.error(e.message)})
  return <Modal visible title="开票与税费" width={520} onCancel={()=>{if(!mutation.isPending)onClose()}} onOk={()=>{ if (!blockedReason) mutation.mutate() }} confirmLoading={mutation.isPending}
    okButtonProps={{disabled:Boolean(blockedReason), 'aria-describedby': blockedReason ? `${rateId}-error` : undefined}} okText="保存开票设置">
    <div className="form-rows">
      <div className="form-row"><label className="form-row-label">票种</label><Select aria-label="票种" value={kind} style={{width:'100%'}}
        optionList={[{value:'none',label:'不开票'},{value:'normal',label:'普票'},{value:'special',label:'专票'}]}
        onChange={v=>{const next=v as typeof kind;setKind(next);if(next==='none'){setRate('0');setIncluded(false)}}} /></div>
      <div className="form-row">
        <label className="form-row-label" htmlFor={rateId}>税点（%）</label>
        <div className="form-row-control">
          <Input id={rateId} aria-label="税点" value={rate} disabled={kind === 'none'}
            validateStatus={rateError ? 'error' : 'default'} aria-invalid={Boolean(rateError)}
            aria-describedby={rateError ? `${rateId}-error` : undefined}
            onChange={setRate} placeholder="填写实际约定税点，例如 8" inputMode="decimal" />
          {rateError && <p id={`${rateId}-error`} role="status" style={{ margin: '6px 0 0', color: 'var(--crm-error)', fontSize: 12 }}>
            {rateError}
          </p>}
        </div>
      </div>
      {kind !== 'none' && <div className="form-row">
        <span className="form-row-label">商品单价</span>
        <Checkbox checked={included} onChange={e=>setIncluded(Boolean(e.target.checked))}>单价已含税</Checkbox>
      </div>}
      {tax !== undefined && <div className="quote-invoice-summary">
        <div>
          <span>{included ? '含税货款' : '产品不含税货款'}</span>
          <strong>{formatMoney(goods, 'CNY')}</strong>
        </div>
        {!included && <div>
          <span>税点</span>
          <strong>{rate}%</strong>
        </div>}
        <div className="is-tax">
          <span>{included ? '其中税额' : '税费'}</span>
          <strong>{formatMoney(tax, 'CNY')}</strong>
        </div>
      </div>}
      {blockedReason && !rateError && <p id={`${rateId}-error`} role="status" style={{ color: 'var(--crm-error)' }}>{blockedReason}</p>}
      <p className="freight-hint">{included ? '保留已填单价，不再加税' : '税费另计'}，运费、其他费用和优惠不参与计税</p>
      {hasManualTax && <Banner type="warning" description={<><p>保存后将按税率重新计算并替换原税费，不重复计费</p><Checkbox checked={replace} onChange={e=>setReplace(Boolean(e.target.checked))}>确认替换手动填写的税费</Checkbox></>} closeIcon={null}/>}
    </div>
  </Modal>
}
