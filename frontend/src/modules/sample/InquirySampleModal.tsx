import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Input, Modal, TextArea } from '@douyinfe/semi-ui'
import { getSampleSource } from '../../shared/api/sample'
import { listBusinessFiles } from '../../shared/api/file'
import { hasPendingCreate } from '../../shared/api/create-with-retry'
import { usePermissions } from '../../shared/hooks/permissions'
import { formatQuantityText, optionalInquiryPieces } from '../../shared/number-input'
import FormLabel from '../../shared/components/FormLabel'
import UserSearchSelect from '../../shared/components/UserSearchSelect'
import InquiryPictures from '../knowledge/InquiryPictures'
import SampleDingTalkModal from './SampleDingTalkModal'
import SampleFromSourceModal from './SampleFromSourceModal'

export default function InquirySampleModal({ inquiryId, onClose }: { inquiryId: number; onClose: () => void }) {
  const { can } = usePermissions()
  const [recovering] = useState(() => hasPendingCreate('/samples/from-source', 'inquiry:' + inquiryId))
  const [owner, setOwner] = useState<number>()
  const [quantity, setQuantity] = useState('1')
  const [spec, setSpec] = useState<string>()
  const [photos, setPhotos] = useState<File[]>([])
  const [removed, setRemoved] = useState<number[]>([])
  const source = useQuery({
    queryKey: ['sample-inquiry-form', inquiryId],
    enabled: !recovering,
    gcTime: 0, staleTime: Infinity, retry: false,
    queryFn: async () => {
      const data = await getSampleSource({ inquiry_id: inquiryId })
      const files = can('file:view') ? await listBusinessFiles('inquiry', inquiryId) : []
      return { ...data, images: files.filter(file => file.category !== 'oa_attachment' && file.mime_type?.startsWith('image/')) }
    },
  })
  if (recovering) return <SampleFromSourceModal source={{ inquiry_id: inquiryId }} onClose={onClose} />
  const item = source.data?.items[0]
  if (!source.data || !item) return <Modal visible title="申请打样" onCancel={onClose} footer={null}>
    {source.isPending ? '正在读取询价资料…' : <div role="alert">{source.error?.message || '未找到询价明细'}
      <Button onClick={() => source.refetch()}>重新读取</Button></div>}
  </Modal>
  const { customer_name, source: context, images } = source.data
  const retained = images.filter(file => !removed.includes(file.id))
  const specification = spec ?? item.specification ?? ''
  const count = retained.length + photos.length
  const note = [item.name + ' × ' + quantity + ' 件', specification, item.remark].filter(Boolean).join('\n')
  return <SampleDingTalkModal onClose={onClose} creation={{
    title: '申请打样',
    inquiry: { id: inquiryId, note, retainedIds: retained.map(file => file.id), photos, setPhotos },
    onSaved: onClose,
    buildPayload: () => {
      if (!/^[1-9]\d{0,12}$/.test(quantity.trim())) throw new Error('打样数量须为正整数，最多 13 位')
      if (specification.length > 2000) throw new Error('打样规格最多 2000 字')
      if (count > 9) throw new Error('产品图案最多 9 张')
      if (retained.some(file => !['image/png','image/jpeg'].includes(file.mime_type || ''))) {
        throw new Error('请将原图更换为 JPG 或 PNG 格式')
      }
      return {
        inquiry_id: inquiryId, owner_id: owner, use_dingtalk: true,
        inquiry_image_ids: retained.map(file => file.id),
        items: [{ source_item_id: item.source_item_id, quantity: optionalInquiryPieces(quantity), specification }],
      }
    },
    children: <section className="sample-request-section">
      <div className="sample-inquiry-heading">
        <strong>{item.name}</strong>
        <span>{customer_name} · {context.no} V{context.version}{context.is_historical ? '（历史版本）' : ''}</span>
        {item.original_quantity != null && <span>询价数量 {formatQuantityText(item.original_quantity)} 件</span>}
      </div>
      <div className="sample-inquiry-product">
        <div className="sample-inquiry-inputs">
          <div><FormLabel required>打样数量（件）</FormLabel>
            <Input aria-label="打样数量" inputMode="numeric" value={quantity} onChange={setQuantity} /></div>
          <div><FormLabel>打样负责人</FormLabel>
            <UserSearchSelect enabled queryScope="sample-owner" placeholder="默认当前员工" style={{width:'100%'}}
              value={owner} onChange={setOwner}/></div>
          <div className="sample-request-wide"><FormLabel>打样规格</FormLabel>
            <TextArea aria-label="打样规格" rows={4} value={specification} onChange={setSpec}
              placeholder="填写材质、尺寸、颜色及工艺要求" /></div>
        </div>
        <div><span className="inq-count">{count} / 9</span><FormLabel>产品图案</FormLabel>
          <InquiryPictures files={photos} change={setPhotos} total={count} retained={retained}
            onExclude={id => setRemoved(ids => [...ids, id])} busy={false} allowed={can('file:manage')} limit={9}/>
          {removed.length > 0 && <Button size="small" theme="borderless" onClick={() => setRemoved([])}>恢复原图</Button>}
          <p className="sample-request-hint">{can('file:view') ? '图案随明细表提交，移除不影响原询价' : '暂无文件查看权限，未带入原图'}</p>
        </div>
      </div>
    </section>,
  }}/>
}
