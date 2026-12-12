import { previewInvoiceTax } from './invoice-tax'
import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Banner, Input, Modal, Select, Toast, Checkbox } from '@douyinfe/semi-ui'
import { setQuoteInvoice, type QuoteVersion } from '../../shared/api/quote'
import { formatMoney } from '../../shared/components/money'

export default function QuoteInvoiceEditor({version,goods,hasManualTax,onClose,onSaved}:{version:QuoteVersion;goods:string;hasManualTax:boolean;onClose:()=>void;onSaved:()=>void}) {
  const [kind,setKind]=useState<'none'|'normal'|'special'>(version.invoice_type??'none')
  const [rate,setRate]=useState(version.invoice_tax_rate??'0')
  const [replace,setReplace]=useState(false)
  const tax=previewInvoiceTax(goods,rate)
  const mutation=useMutation({mutationFn:()=>setQuoteInvoice(version.id,{invoice_type:kind,tax_rate:rate,replace_manual_tax:replace}),
    onSuccess:()=>{Toast.success('开票设置已保存，税费已自动计算');onSaved()},onError:(e:Error)=>Toast.error(e.message)})
  return <Modal visible title="开票与税费" width={520} onCancel={()=>{if(!mutation.isPending)onClose()}} onOk={()=>mutation.mutate()} confirmLoading={mutation.isPending}
    okButtonProps={{disabled:tax===undefined || (hasManualTax&&!replace)}} okText="保存开票设置">
    <div className="form-rows">
      <div className="form-row"><label className="form-row-label">票种</label><Select aria-label="票种" value={kind} style={{width:'100%'}}
        optionList={[{value:'none',label:'不开票'},{value:'normal',label:'普票'},{value:'special',label:'专票'}]}
        onChange={v=>{const next=v as typeof kind;setKind(next);if(next==='none')setRate('0')}} /></div>
      <div className="form-row"><label className="form-row-label">税点（%）</label><Input aria-label="税点" value={rate} disabled={kind==='none'} onChange={setRate} placeholder="填写实际约定税点，例如 8" inputMode="decimal" /></div>
      <p>产品不含税货款 {formatMoney(goods,'CNY')} × 税点 {rate||'—'}%<br/>税费：<strong>{tax===undefined?'请输入0至100的税点，最多两位小数':formatMoney(tax,'CNY')}</strong></p>
      <p className="freight-hint">税费自动计算并计入应付合计。运费、其他费用和优惠不参与计税；产品数量或单价变化后税额自动更新。票种不预设税点，请按实际约定填写。</p>
      {hasManualTax && <Banner type="warning" description={<><p>已有手填税费。保存后会替换为本次按税点计算的税费，不会叠加。</p><Checkbox checked={replace} onChange={e=>setReplace(Boolean(e.target.checked))}>确认替换已有手填税费</Checkbox></>} closeIcon={null}/>}
    </div>
  </Modal>
}
