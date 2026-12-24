import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Toast } from '@douyinfe/semi-ui'
import { IconDelete, IconPlus } from '@douyinfe/semi-icons'
import { factoryPrices, updateCustomInquiry, type CustomInquiryRow, type FactoryPrice } from '../../shared/api/inquiry'
import { listInquiryApprovals } from '../../shared/api/dingtalk'
import { listBusinessFiles } from '../../shared/api/file'
import { usePermissions } from '../../shared/hooks/permissions'
import { Picture } from './InquiryPictures'
import InquiryOaDiscussion from './InquiryOaDiscussion'
import './factory-price.css'

const empty = { spec: '', price: '', note: '' }

export default function FactoryPriceDialog({ row, onClose, onSaved }: {
  row: CustomInquiryRow; onClose: () => void; onSaved: () => void
}) {
  const client = useQueryClient()
  const { can } = usePermissions()
  const [lines, setLines] = useState(() => factoryPrices(row).length ? factoryPrices(row) : [empty])
  const files = useQuery({
    queryKey: ['business-files', 'inquiry', row.id],
    queryFn: () => listBusinessFiles('inquiry', row.id),
    enabled: can('file:view'),
  })
  const images = files.data?.filter(f => f.category !== 'oa_attachment' && f.mime_type?.startsWith('image/'))
  const approvals = useQuery({
    queryKey: ['inquiry-approvals', row.id],
    queryFn: () => listInquiryApprovals(row.id),
  })
  const oa = approvals.data?.filter(a => a.provider === 'self_oa' && a.status === 'approved' && a.instance_id)
    .sort((a,b) => (b.submit_round ?? 1) - (a.submit_round ?? 1))[0]
  const save = useMutation({
    mutationFn: async () => {
      const specs = new Set<string>()
      const prices = lines.map(({spec, price, note}, i) => {
        const key = spec.trim().toLowerCase()
        if (lines.length > 1 && (!key || specs.has(key))) throw new Error('第 ' + (i+1) + ' 行请填写不同的规格名称')
        specs.add(key)
        if (!/^\d{1,12}(\.\d{1,4})?$/.test(price.trim())) throw new Error('第 ' + (i+1) + ' 行请填写有效单价，最多 12 位整数、4 位小数')
        return {spec: spec.trim(), price: price.trim(), note: note.trim()}
      })
      return updateCustomInquiry(row.id, {factory_prices: prices, expected_updated_at: row.updated_at ?? row.created_at})
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['record-search'] })
      onSaved()
      onClose()
      Toast.success('工厂报价已保存')
    },
  })
  function patch(i: number, change: Partial<FactoryPrice>) {
    save.reset()
    setLines(lines.map((line,j) => j === i ? {...line, ...change} : line))
  }
  return <Modal visible width={1020} style={{maxWidth:'96vw'}} title="登记工厂报价" maskClosable={false}
    onCancel={() => { if (!save.isPending) onClose() }} okText="保存报价" cancelText="取消"
    confirmLoading={save.isPending} onOk={() => { if (!save.isPending) save.mutate() }}>
    <div className="factory-entry">
      <div className="factory-summary">
        <strong>{row.title}</strong> <span>{row.inquiry_no} · {row.customer_name}</span>
        <span>询价数量　<b>{row.quantity ?? '—'}</b> 件</span>
        {row.description && <div>{row.description}</div>}
        {can('file:view') && images?.map(f => <Picture key={f.id} file={f} />)}
      </div>
      <div className="factory-editor">
        <strong>出厂单价</strong>　<span>人民币 / 件，不含税及运费</span>
        {lines.map((line,i) => <div className="factory-line" key={i}>
          <label>规格名称{lines.length > 1 && <em> *</em>}
            <Input disabled={save.isPending} value={line.spec} maxLength={200} placeholder={lines.length > 1 ? '请输入规格' : '单档可不填'} onChange={spec => patch(i,{spec})}/>
          </label>
          <label>单价（元）<em>*</em>
            <Input disabled={save.isPending} prefix="¥" inputMode="decimal" value={line.price} placeholder="0.00" onChange={price => patch(i,{price})}/>
          </label>
          <label>内部备注
            <Input disabled={save.isPending} value={line.note} maxLength={500} placeholder="选填" onChange={note => patch(i,{note})}/>
          </label>
          {lines.length > 1 && <Button icon={<IconDelete/>} type="tertiary" theme="borderless" disabled={save.isPending}
            aria-label={'移除第'+(i+1)+'档'} onClick={() => {save.reset(); setLines(lines.filter((_,j) => j !== i))}}/>}
        </div>)}
        <Button theme="borderless" icon={<IconPlus/>} disabled={save.isPending} onClick={() => {save.reset(); setLines([...lines,empty])}}>添加报价</Button>
        <p>{lines.length > 1 ? '对客报价时按规格选择，系统自动带入对应成本。' : '对客报价时自动带入此成本。'}内部备注仅供核价参考。</p>
        {save.error && <div role="alert">{save.error.message}</div>}
      </div>
      <aside>{oa?.instance_id ? <InquiryOaDiscussion commentsOnly row={oa} approvalId={oa.instance_id}/> :
        <div className="factory-reference"><strong>OA 原始报价与讨论</strong><p>{approvals.isPending ? '正在读取审批记录…' : approvals.isError ? approvals.error.message : '暂无已通过的 OA 报价记录'}</p></div>}</aside>
    </div>
  </Modal>
}
