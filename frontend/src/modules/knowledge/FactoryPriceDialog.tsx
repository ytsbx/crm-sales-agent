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
  row: CustomInquiryRow; onClose: () => void; onSaved: (goToQuote: boolean) => void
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
    mutationFn: async (_goToQuote: boolean) => {
      const specs = new Set<string>()
      const prices = lines.map(({spec, price, note}, i) => {
        const key = spec.trim().toLowerCase()
        if (lines.length > 1 && (!key || specs.has(key))) throw new Error('第 ' + (i+1) + ' 行请填写不同的规格名称')
        specs.add(key)
        if (!/^\d{1,12}(\.\d{1,4})?$/.test(price.trim())) throw new Error('第 ' + (i+1) + ' 行请填写有效单价，最多 12 位整数、4 位小数')
        if (!(Number(price) > 0)) throw new Error('第 ' + (i+1) + ' 行出厂价必须大于 0 元')
        return {spec: spec.trim(), price: price.trim(), note: note.trim()}
      })
      return updateCustomInquiry(row.id, {factory_prices: prices, expected_updated_at: row.updated_at ?? row.created_at})
    },
    onSuccess: (_, goToQuote) => {
      void client.invalidateQueries({ queryKey: ['record-search'] })
      onSaved(goToQuote)
      onClose()
      Toast.success('出厂价已保存')
    },
  })
  function patch(i: number, change: Partial<FactoryPrice>) {
    save.reset()
    setLines(lines.map((line,j) => j === i ? {...line, ...change} : line))
  }
  return <Modal visible width={1020} style={{maxWidth:'96vw'}} title="登记出厂价" maskClosable={false}
    onCancel={() => { if (!save.isPending) onClose() }}
    footer={<div className="factory-actions">
      <div className="factory-tip">{save.error ? <span role="alert">{save.error.message}</span>
        : !row.customer_id ? '请先关联客户，再创建对客报价。'
        : lines.length > 1 ? '报价时选择规格，自动带入对应成本。' : '仅一个价格时，填写出厂单价即可。'}</div>
      <Button theme="borderless" type="tertiary" disabled={save.isPending} onClick={onClose}>取消</Button>
      <Button disabled={save.isPending} loading={save.isPending && !save.variables} onClick={() => save.mutate(false)}>保存</Button>
      <Button theme="solid" disabled={save.isPending || !row.customer_id} loading={save.isPending && save.variables}
        onClick={() => save.mutate(true)}>保存并去报价</Button>
    </div>}>
    <div className="factory-entry">
      <div className="factory-summary">
        <div className="factory-product"><span>产品名称</span> <strong>{row.title}</strong></div>
        <span>{row.inquiry_no} · {row.customer_name || '未关联客户'}</span>
        <span>询价数量　<b>{row.quantity ?? '—'}</b> 件</span>
        <div className="factory-description"><span>需求描述</span> {row.description || '未填写'}</div>
        {can('file:view') && images?.map(f => <Picture key={f.id} file={f} />)}
      </div>
      <div className="factory-editor">
        <strong>出厂价明细</strong>　<span>人民币 / 件，不含税及运费</span>
        {lines.map((line,i) => <div className="factory-line" key={i}>
          <label>规格名称{lines.length > 1 && <em> *</em>}
            <Input disabled={save.isPending} value={line.spec} maxLength={200} placeholder="例如：100号、加厚款" onChange={spec => patch(i,{spec})}/>
          </label>
          <label>出厂单价（元）<em>*</em>
            <Input disabled={save.isPending} prefix="¥" inputMode="decimal" value={line.price} placeholder="0.00" onChange={price => patch(i,{price})}/>
          </label>
          <label>内部备注
            <Input disabled={save.isPending} value={line.note} maxLength={500} placeholder="选填" onChange={note => patch(i,{note})}/>
          </label>
          {lines.length > 1 && <Button icon={<IconDelete/>} type="tertiary" theme="borderless" disabled={save.isPending}
            aria-label={'移除第'+(i+1)+'档'} onClick={() => {save.reset(); setLines(lines.filter((_,j) => j !== i))}}/>}
        </div>)}
        <Button theme="borderless" icon={<IconPlus/>} disabled={save.isPending} onClick={() => {save.reset(); setLines([...lines,empty])}}>添加其他规格</Button>
      </div>
      <aside>{oa?.instance_id ? <InquiryOaDiscussion commentsOnly row={oa} approvalId={oa.instance_id}/> :
        <div className="factory-reference"><strong>OA 报价回复</strong><p>{approvals.isPending ? '正在读取审批记录…' : approvals.isError ? approvals.error.message : '暂无已通过的 OA 报价记录'}</p></div>}</aside>
    </div>
  </Modal>
}
