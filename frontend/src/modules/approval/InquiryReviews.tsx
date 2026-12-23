import { useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { Button, Modal, Table, Toast, Tag } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'
import AttachmentPanel from '../common/AttachmentPanel'

type Review = {
  id:number; inquiry_id:number; version:number; customer:string; status:'pending'|'approved'|'rejected'
  can_review:boolean; details: Record<string,string> & {photo_ids:number[]}; result:{reviewer?:string; comment?:string}
}
const labels = { pending:'待审批', approved:'已通过', rejected:'已拒绝' }

export default function InquiryReviews({view,only}:{view:string;only:boolean}) {
  const client = useQueryClient()
  const [row,setRow] = useState<Review|null>(null)
  const [comment,setComment] = useState('')
  const list = useQuery({
    queryKey:['inquiry-review-list',view],
    queryFn:()=>api.get<Review[]>('/inquiry-review/list',{view}),
    refetchInterval:60000,
  })
  const decide = useMutation({
    mutationFn:(action:'approved'|'rejected')=>api.post('/custom-inquiries/'+row!.inquiry_id+'/decision',{
      action, review_id:row!.id, comment:comment.trim(),
    }),
    onSuccess:()=>{ setRow(null);Toast.success('已记录审批结果') },
    onError:(e:Error)=>Toast.error(e.message),
    onSettled:()=>{for(const key of ['inquiry-review-list','custom-inquiries','inquiry-approvals','inquiry-history'])
      void client.invalidateQueries({queryKey:[key]})},
  })
  if(list.isError) return <Button onClick={()=>list.refetch()}>定制询价加载失败，点击重试</Button>
  if(!only && !list.data?.length) return null
  const d=row?.details
  return <section style={{marginBlock:16}}>
    <h3 style={{marginBottom:12,fontSize:15}}>定制询价 · {list.data?.length ?? '…'}</h3>
    <Table<Review> rowKey="id" dataSource={list.data} loading={list.isLoading} empty="暂无定制询价审批"
      pagination={(list.data?.length || 0)>10 ? {pageSize:10}:false}
      columns={[
        {title:'产品名称',render:(_,r)=><strong>{r.details.title}</strong>},
        {title:'客户',dataIndex:'customer'},
        {title:'提报人',render:(_,r)=>r.details.applicant},
        {title:'期望回复日期',render:(_,r)=>r.details.reply_date},
        {title:'状态',render:(_,r)=><Tag color={r.status==='approved'?'green':r.status==='pending'?'blue':'red'}>{labels[r.status]}</Tag>},
        {title:'操作',render:(_,r)=><Button size="small" onClick={()=>{setComment('');setRow(r)}}>{r.can_review?'审批':'查看'}</Button>},
      ]}/>
    <Modal title="定制询价审批" visible={!!row} width="min(680px, 94vw)" onCancel={()=>{if(!decide.isPending)setRow(null)}}
      bodyStyle={{maxHeight:'65vh',overflowY:'auto'}} footer={row?.can_review ? <div style={{display:'flex',gap:10,justifyContent:'flex-end'}}>
        <Button type="danger" disabled={decide.isPending} onClick={()=>comment.trim()?decide.mutate('rejected'):Toast.warning('请填写拒绝原因')}>拒绝</Button>
        <Button theme="solid" disabled={decide.isPending} onClick={()=>decide.mutate('approved')}>同意</Button>
      </div>:null}>
      {row && d && <div style={{display:'grid',gap:12,overflowWrap:'anywhere'}}>
        <div style={{background:'var(--semi-color-fill-0)',padding:16,borderRadius:10,lineHeight:1.9}}>
          <strong>{d.title} × {d.quantity}</strong> · 第 {row.version} 版
          <div>{row.customer} · {d.department} {d.applicant}</div>
          <div>期望回复日期　{d.reply_date}</div>
          <div>对接报价员　{d.quoter} · {d.quote_scope}</div>
          <div>提供样品　{d.provide_sample}</div>
        </div>
        <strong>材质与规格描述</strong><div style={{whiteSpace:'pre-wrap'}}>{d.description}</div>
        <strong>产品图案</strong>
        <AttachmentPanel businessType="inquiry" businessId={row.inquiry_id} fileIds={d.photo_ids} compact readOnly />
        {row.can_review ? <textarea aria-label="审批意见" placeholder="审批意见（拒绝时必填）" maxLength={500} rows={3}
          style={{padding:12,borderRadius:8,border:'1px solid var(--semi-color-border)'}} value={comment} onChange={e=>setComment(e.target.value)}/>
          : <div>{labels[row.status]}　{row.result.reviewer}　{row.result.comment}</div>}
      </div>}
    </Modal>
  </section>
}
