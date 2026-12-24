import { SampleSituation } from './SampleSituation'
import './sample-request.css'
import OaFormSnapshot from '../../shared/components/OaFormSnapshot'
import AutoOaSync from '../../shared/components/AutoOaSync'
import SyncOaButton from '../../shared/components/SyncOaButton'
import type { ReactNode } from 'react'
import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, DatePicker, Input, Modal, Select, Table, TextArea, Toast, Upload } from '@douyinfe/semi-ui'
import type { FileItem } from '@douyinfe/semi-ui/lib/es/upload/interface'
import { ApiError, api } from '../../shared/api/client'
import { createSample, exportSampleApplicationForm, exportSampleApplicationTemplate } from '../../shared/api/sample'
import { uploadFile } from '../../shared/api/file'
import { type OaApprovalInstance, withdrawOaInstance } from '../../shared/api/dingtalk'
import { createWithRetry, hasPendingCreate } from '../../shared/api/create-with-retry'
import { newRequestKey } from '../../shared/api/requestKey'
import { AdoptOaInstanceModal, ResolveOaActions } from '../../shared/components/ResolveOaActions'
import { approvalProgress, formatApprovalTime, formatApprovalEventTime } from '../knowledge/approval-progress'
import AttachmentPanel from '../common/AttachmentPanel'
import FormLabel from '../../shared/components/FormLabel'

interface Draft { mode: 'standalone' | 'inquiry'; source_oa_id?: number | null; fields: Record<string,string>; sample_detail_file_ids?: number[]; submitted?: boolean; resubmit?: boolean }
interface Options {
  configured: boolean; enabled: boolean
  item_count: number
  native_form?: boolean
  template_version?: number
  expected_template_version?: number
  template_error?: string
  prefill?: { applicant_name: string; department: string }
  fields: Array<{id:string;label:string;type:string;required:boolean;system:boolean;options:string[];format?:string;hint?:string;help_text?:string}>
  detail_files?: Array<{ id: number; file_name: string; reference?: boolean }>
  draft: Partial<Draft> & { requires_self_oa?: boolean }; candidates: Array<{id:number;label:string}>; records: OaApprovalInstance[]
}
const time = formatApprovalTime

function SampleApprovalHistory({result, label, synced}: {result: unknown; label: string; synced?: string | null}) {
  const events = approvalProgress(result)
  if (events.length) return <Table dataSource={events.map((r,index)=>({...r,key:index}))} rowKey="key" pagination={false} scroll={{x:700}}
    columns={[{title:'处理人',dataIndex:'person',width:180},{title:'节点/操作',dataIndex:'node',width:150},{title:'状态',dataIndex:'status',width:130},
      {title:'时间',dataIndex:'time',width:180,render:formatApprovalEventTime},{title:'处理意见',dataIndex:'remark'}]}/>
  const summary = (result ?? {}) as Record<string, unknown>
  const read = (key: string) => typeof summary[key] === 'string' ? summary[key] : ''
  const pending = Array.isArray(summary.pending_assignees) && read('status') === 'pending'
    ? summary.pending_assignees.map(item => typeof item?.name === 'string' ? item.name : '').filter(Boolean) : []
  return <div className="sample-oa-history">
    {read('submitted_at') && <div><strong>提交申请</strong><span>{read('owner_name')}</span><time>{time(read('submitted_at'))}</time></div>}
    <div><strong>{label}</strong><span>{pending.length ? '待处理人 ' + pending.join('、') : ''}</span>
      <time>{read('updated_at') ? 'OA 更新 ' + time(read('updated_at')) : '同步 ' + time(synced)}</time></div>
    <small>仅收到审批摘要，逐级处理人和意见请在天初 OA 查看。</small>
  </div>
}

/** 表单里一格：**字段名在上、控件在下**，宽度由外层网格决定。
 *
 * 为什么要有这个件（主人 2026-10-16：「排版太丑了」）：这个弹窗原先是
 * "一行行加出来"的 —— 每行的控件宽度各写各的（190 / 150 / 100%），
 * 于是一屏里三种宽度、左边缘参差、下面还散着没有标签的裸输入框。
 * 统一走这个件之后：标签与控件成对、两列等宽、纵向间距一致。
 */
function Field({label,children,span,required,hint}:{label:string;children:ReactNode;span?:boolean;required?:boolean;hint?:string}) {
  return <div style={{...span?{gridColumn:'1 / -1'}:{}, display:'flex', flexDirection:'column'}}>
    {/* 说明放在控件下面：天初的长说明（如样品制作单位）原来塞在标签行里，
        会把右列的控件往下顶，和左列的控件对不齐。 */}
    <FormLabel required={required} style={{fontSize:13,color:'var(--crm-text-2)'}}>{label}</FormLabel>
    {children}
    {hint && <div style={{marginTop:5,fontSize:12,lineHeight:1.65,color:'var(--crm-text-3)'}}>{hint}</div>}
  </div>
}
interface NewSampleForm {
  inquiry?: {
    id: number
    note: string
    retainedIds: number[]
    photos: File[]
    setPhotos: (update: (files: File[]) => File[]) => void
  }
  title: ReactNode
  children: ReactNode
  buildPayload: () => Record<string, unknown>
  onSaved: () => void
}

export default function SampleDingTalkModal({sampleId: existingId, creation, customerName, onClose, onMade}:{
  sampleId?: number
  creation?: NewSampleForm
  customerName?: string
  onClose: () => void
  onMade?: () => void
}) {
  const client=useQueryClient()
  const [createdId, setCreatedId] = useState<number>()
  const sampleId = existingId ?? createdId
  const [createUnconfirmed, setCreateUnconfirmed] = useState(false)
  const createPayload = useRef<Record<string, unknown> | null>(null)
  const requestKey = useRef<string | null>(null)
  const busy = useRef(false)
  const [formError, setFormError] = useState('')
  const preview = useQuery({
    queryKey: ['new-sample-oa-form'],
    queryFn: () => api.get<Options>('/sample-oa/new-form'),
    enabled: Boolean(creation && !sampleId),
  })
  const detail = useQuery({
    queryKey: ['sample-dingtalk', sampleId],
    queryFn: () => api.get<Options>(`/samples/${sampleId}/dingtalk`),
    enabled: sampleId !== undefined,
    refetchInterval: 5000,
    refetchOnWindowFocus: true,
  })
  const query = sampleId ? detail : preview
  const viewedTemplate = useRef<{ version?: number } | null>(null)
  useEffect(() => {
    if (!query.isFetching && query.data?.enabled && viewedTemplate.current === null) {
      viewedTemplate.current = { version: query.data.expected_template_version }
    }
  }, [query.data, query.isFetching])
  const [edited,setEdited]=useState<Draft | null>(null)
  // 认领弹窗的目标与"同一次核定"的请求键（键由打开弹窗时生成，弹窗里的重试复用它）
  const [adoptTarget,setAdoptTarget]=useState<OaApprovalInstance | null>(null)
  // 工时没填时给出"能照着做"的提示，并把光标定位到工时框（2026-11-18）。
  // 原来直接提交，后端按模板必填校验报「请填写本次打样积分」——
  // 页面上根本没有积分输入框（积分是工时算出来的），用户照着提示找不到东西。
  const [hoursMissing,setHoursMissing]=useState(false)
  const [adoptKey,setAdoptKey]=useState<string | null>(null)
  // 天初的「样品明细明细表」是附件：经办人自己填好上传，不再从 CRM 明细生成。
  const [detailFiles,setDetailFiles]=useState<FileItem[]>([])
  const [selectedDetailFileIds,setSelectedDetailFileIds]=useState<number[]>([])
  const inquiry = creation?.inquiry
  const [noteEdited, setNoteEdited] = useState(false)
  const [addedImageIds, setAddedImageIds] = useState<number[]>([])
  const baseDraft = edited ?? {mode:'standalone' as const,fields:query.data?.draft.fields ?? {}, sample_detail_file_ids:query.data?.draft.sample_detail_file_ids ?? [], resubmit:query.data?.draft.resubmit ?? false}
  const draft = inquiry && !sampleId && !noteEdited
    ? { ...baseDraft, fields: { ...baseDraft.fields, sample_note: inquiry.note } }
    : baseDraft
  const referenceIds = inquiry ? [...inquiry.retainedIds, ...addedImageIds] : []
  const references = query.data?.detail_files?.filter(file => file.reference) ?? []
  const detailOptions = query.data?.detail_files?.filter(file => !file.reference) ?? []
  const initializedFiles = useRef<number | undefined>(undefined)
  useEffect(() => {
    if (creation || !query.data || initializedFiles.current === sampleId) return
    initializedFiles.current = sampleId
    const saved = query.data?.draft?.sample_detail_file_ids
    const existing = query.data?.detail_files ?? []
    const available = new Set(existing.map((file) => file.id))
    if (saved?.length) setSelectedDetailFileIds(saved.filter((id) => available.has(id)))
    else if (existing.length) setSelectedDetailFileIds(existing.map((file) => file.id))
  }, [creation, sampleId, query.data])
  const submitted=Boolean(query.data?.draft.submitted) && !edited?.resubmit
  const requiresSelfOa = query.data?.draft.requires_self_oa
  const hasForm = Boolean(query.data?.configured && (!creation || query.data.native_form))
  const canSubmitToOa = hasForm && Boolean(query.data?.enabled) && !query.isError
  const legacyInquiry = query.data?.draft.mode === 'inquiry'
  const records = query.data?.records.filter(row => row.oa_type !== 'inquiry') ?? []
  const approval = records[0]
  // 失败/未发出 = 外部确定没建单：允许改字段后重试（B11-10，主人 2026-11-25 拍板）。
  // 结果未知（needs_review）不在此列——那边可能已经建了单，字段保持只读，先到 OA 核对。
  const retryable = Boolean(submitted && approval?.allowed_actions?.includes('retry'))
  const locked = legacyInquiry || (submitted && !retryable)
  let nextStep = '填好这版打样资料后提交天初 OA。暂时没填完，可以先保存草稿'
  if (submitted) {
    if (approval?.status === 'approved') nextStep = '审批已通过。返回样品详情，在车间实际做完后登记制作完成'
    else if (approval?.status === 'pending') nextStep = '正在等天初 OA 审批。可以关闭弹窗，之后从样品详情回来查看进度'
    else if (approval?.status === 'rejected') nextStep = '先查看驳回意见。处理后，如有「修改后重新提交」按钮，可从这里继续办理'
    else if (retryable) nextStep = '上次没有发出去或被天初 OA 拒收（确定没建单）。改好上面的内容后，点「重新提交」即可'
    else if (approval?.status === 'needs_review' || approval?.status === 'submitting') {
      nextStep = '请先在天初 OA 核对审批是否已收到，确认结果后再继续操作'
    } else nextStep = '请先查看下方审批记录，再按当前可用的按钮处理'
  }

  // ---- 预计工时 → 本次打样积分：**自动同步**（2026-10-16 主人）----
  //
  // 主人原话：「打样积分＝工时 × 10 = — 分（与上面「本次打样积分」同一个口径，
  // 两边填一样就行）。**既然是一样的，你不会同步吗**」—— 对，让用户把同一个数
  // 填两遍是设计错了。
  //
  // 口径本来就是 ×10（申请单原件写着「用时 1 小时 = 10 积分」）：
  //   · 「本次打样积分」是**天初 OA 模板的必填控件**（真正提交给天初 OA 的是它）；
  //   · 「预计工时」是 CRM 这边的输入（顺带让附件那份 Excel 拿到工时）；
  //   · 所以填了工时 → **自动写进那个积分框**，用户不用管积分。
  //
  // 只有当积分框仍是那一版（或本来就是空的）时才覆盖 —— 用户自己填过的判断不抹掉。
  const pointsFieldId = query.data?.native_form ? undefined : query.data?.fields.find((f) => f.label === '本次打样积分')?.id
  const hoursInput = draft.fields['_estimated_hours'] ?? ''
  useEffect(() => {
    if (!pointsFieldId || locked) return
    const raw = hoursInput.trim()
    const n = Number(raw)
    const next = raw && Number.isFinite(n) && n > 0 ? String(n * 10) : ''
    const current = draft.fields[pointsFieldId] ?? ''
    // 不再"保护手改过的值"：这两个本来就是**一个数**，永远跟着工时算
    if (current === next) return
    setEdited({ ...draft, fields: { ...draft.fields, [pointsFieldId]: next } })
    // `draft` 每次渲染都是新对象，放进依赖会无限循环；这里只跟这三个输入走。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hoursInput, pointsFieldId, submitted])

  const mutate=useMutation({
    mutationFn:async(send:boolean)=>{
      const expectedTemplateVersion = viewedTemplate.current
        ? viewedTemplate.current.version : query.data?.expected_template_version
      const sourcePayload = inquiry && !sampleId && !createPayload.current ? creation.buildPayload() : null
      if (send) {
        if (!canSubmitToOa || !query.data) throw new Error(query.data?.template_error || '暂不能发起天初 OA 打样，可先保存草稿')
        // 通用必填先按顺序挡（**排除积分那一格**：页面上没有它的输入框）。
        const missing=query.data.fields.find(f=>!f.system&&f.required&&f.id!==pointsFieldId&&!draft.fields[f.id]?.trim())
        if(missing)throw new Error(`请填写${missing.id === 'score' ? '打样积分' : missing.label}`)
        // 积分是派生的（工时 × 10），页面上只有工时框：轮到积分时要点名**工时**，
        // 别让后端那句「请填写本次打样积分」指着一个界面上不存在的格子。
        if(pointsFieldId && !hoursInput.trim()) {
          setHoursMissing(true)
          requestAnimationFrame(()=>{
            const el=document.querySelector<HTMLInputElement>('.sample-hours-input input')
            el?.scrollIntoView({behavior:'smooth',block:'center'})
            el?.focus()
          })
          throw new Error('请填写预计工时，系统会自动换算打样积分')
        }
        setHoursMissing(false)
      }
      // 天初的样品明细表是附件：先把手选的文件传到 CRM，再把文件 id 交给提交接口。
      const fileCount = selectedDetailFileIds.length + detailFiles.length + referenceIds.length + (inquiry?.photos.length ?? 0)
      if (fileCount > 10) throw new Error('样品明细表和产品图案合计最多 10 个文件')
      if (inquiry && detailFiles.some(file => !/\.xlsx?$/i.test(file.name || ''))) throw new Error('样品明细表须为 XLS 或 XLSX 文件')
      if (send && !detailFiles.length && !selectedDetailFileIds.some(id => detailOptions.some(file => file.id === id))) {
        throw new Error('请上传 Excel 样品明细表，产品图案不能替代明细表')
      }

      let targetId = sampleId
      if (!targetId && creation) {
        if (!createPayload.current) {
          requestKey.current ??= newRequestKey()
          createPayload.current = sourcePayload ?? { ...creation.buildPayload(), request_key: requestKey.current }
        }
        try {
          const created = inquiry
            ? await createWithRetry<{id: number}>('/samples/from-source', createPayload.current, 'inquiry:' + inquiry.id)
            : await createSample(createPayload.current)
          targetId = created.id
          setCreatedId(targetId)
          setEdited(draft)
          createPayload.current = null
          setCreateUnconfirmed(false)
          void client.invalidateQueries({ queryKey: ['samples'] })
        } catch (error) {
          if (inquiry ? !hasPendingCreate('/samples/from-source', 'inquiry:' + inquiry.id)
            : error instanceof ApiError && error.status && error.status < 500 && error.status !== 408) {
            createPayload.current = null
            setCreateUnconfirmed(false)
            throw error
          }
          setCreateUnconfirmed(true)
          throw new Error('打样草稿保存结果尚未确认，请在当前窗口重试原提交')
        }
      }
      if (!targetId) throw new Error('请先创建打样草稿')
      const detailIds=[...selectedDetailFileIds]
      const imageIds = [...referenceIds]
      if (inquiry) {
        for (const photo of inquiry.photos) {
          const uploaded = await uploadFile(photo, {businessType:'sample', businessId:targetId, category:'sample_reference'})
          imageIds.push(uploaded.id)
          setAddedImageIds(ids => [...ids, uploaded.id])
          inquiry.setPhotos(files => files.slice(1))
        }
      }
      for(const file of detailFiles){
        if(!file.fileInstance)throw new Error(`文件「${file.name}」内容已失效，请重新选择`)
        const uploaded=await uploadFile(file.fileInstance,{businessType:'sample',businessId:targetId,category:'sample_details'})
        detailIds.push(uploaded.id)
        setSelectedDetailFileIds([...detailIds])
        setDetailFiles(current => current.filter(item => item.uid !== file.uid))
      }
      const payload={...draft, sample_detail_file_ids: [...detailIds, ...imageIds]}
      if (send) return api.post<OaApprovalInstance | null>(`/samples/${targetId}/dingtalk-submit`, {
        ...payload, expected_template_version: expectedTemplateVersion,
      })
      return api.put<null>(`/samples/${targetId}/dingtalk-draft`,payload)
    },
    onSuccess:(result,send)=>{
      if(!send)Toast.success('草稿已保存。填齐资料后，可从样品详情回来提交')
      else if(result?.status==='pending'&&result.instance_id)Toast.success('已提交天初 OA 审批，可回样品详情查看进度')
      else if(result?.status==='approved')Toast.success('审批已通过，可回样品详情登记制作完成')
      else Toast.warning('请查看审批状态；结果不明时先核对天初 OA，不要重复发起')
      if (creation && (!send || result?.status === 'approved' || (result?.status === 'pending' && result.instance_id))) {
        creation.onSaved()
      } else {
        setEdited(null)
        if (sampleId) void detail.refetch()
      }
      void client.invalidateQueries({ queryKey: ['samples'] })
      void client.invalidateQueries({ queryKey: ['sample-dingtalk'] })
      void client.invalidateQueries({ queryKey: ['sample-detail', sampleId] })
    },onError:(error:Error)=>{
      if (creation) {
        setFormError(error.message)
        void client.invalidateQueries({ queryKey: ['sample-dingtalk'] })
      } else Toast.error(error.message)
    },onSettled:()=>{busy.current=false},
  })
  const save = (send: boolean) => {
    if (busy.current) return
    busy.current = true
    setFormError('')
    mutate.mutate(send)
  }
  const canClose = !mutate.isPending && !createUnconfirmed
  const withdraw=useMutation({
    mutationFn:(oaId:number)=>withdrawOaInstance(oaId),
    onSuccess:()=>{Toast.success('已撤回天初 OA 打样审批');void query.refetch()},
    onError:(error:Error)=>Toast.error(error.message),
  })
  const oaFields = hasForm ? (query.data?.fields.filter(field => query.data?.native_form || (!field.system && field.label !== '本次打样积分')) ?? []) : []
  return <Modal
    visible title={creation?.title ?? "天初 OA 打样流程"} width={inquiry ? 920 : 720} className={inquiry ? 'oa-form-modal sample-inquiry-modal' : 'oa-form-modal'} centered
    onCancel={()=>{if(canClose)onClose()}} maskClosable={canClose && !creation}
    footer={<>
      {creation && formError && <p className="oa-form-error" role="alert">{formError}</p>}
      <div className="oa-form-actions">
      <Button className="oa-form-cancel" type={creation ? 'tertiary' : undefined} theme={creation ? 'borderless' : undefined} disabled={!canClose} onClick={onClose}>{creation ? '取消' : '关闭'}</Button>
      {approval?.status === 'approved' && onMade && <Button type="primary" theme="outline" onClick={onMade}>登记制作完成</Button>}
      {submitted && approval?.allowed_actions?.includes('resubmit') && <Button disabled={mutate.isPending} onClick={()=>setEdited({...draft,resubmit:true})}>修改后重新提交</Button>}
      {submitted && draft.mode==='standalone' && approval?.provider==='self_oa' && approval.status==='pending' && approval.instance_id &&
        <Button type="danger" disabled={mutate.isPending||withdraw.isPending} onClick={()=>Modal.confirm({title:'撤回天初 OA 打样审批？',content:'只对仍在审批中的天初 OA 流程生效',onOk:()=>withdraw.mutate(approval.id)})}>撤回天初 OA 审批</Button>}
      {!legacyInquiry && !submitted&&<Button theme={creation ? 'outline' : undefined} disabled={mutate.isPending || (!query.data && !creation) || (Boolean(sampleId) && query.isPending)} loading={mutate.isPending} onClick={()=>save(false)}>保存草稿</Button>}
      {!legacyInquiry && (!submitted||approval?.allowed_actions?.includes('retry'))&&<Button theme="solid" className="oa-form-primary"
        disabled={!canSubmitToOa || mutate.isPending}
        loading={mutate.isPending} onClick={()=>save(true)}>
        {submitted?(retryable?'重新提交':'重试原申请'):creation?'提交天初 OA 审批':'提交打样到天初 OA'}
      </Button>}
    </div></>}>
    {creation && <fieldset inert={Boolean(sampleId) || mutate.isPending || createUnconfirmed} className="sample-request-fields" disabled={Boolean(sampleId) || mutate.isPending || createUnconfirmed}>
      {creation.children}
    </fieldset>}
    {!creation && formError && <p role="alert" style={{color:'var(--crm-error)'}}>{formError}</p>}
    {creation && sampleId && !submitted && <p role="status">打样草稿已保存，可以在这里继续处理审批资料</p>}
    {query.isLoading && <p className="workflow-guide">正在读取打样资料…</p>}
    {query.isError&&<div role="alert" style={{color:'var(--crm-error)'}}>
      <p className="workflow-guide">{query.data ? '暂时读不到最新审批状态' : '审批资料未能加载，请重新读取后再操作'}</p>
      <Button size="small" onClick={()=>void query.refetch()}>重新读取审批资料</Button>
    </div>}
    <div className={creation ? 'sample-request-approval sample-request-section' : undefined} style={{display:'grid',gridTemplateColumns:'minmax(0,1fr)',gap:12}}>
      {creation && <h3 className="oa-form-section-title">天初 OA 审批资料</h3>}
      {!creation && <div className="inline-note" style={{margin:0,overflowWrap:'anywhere'}}>
        CRM 关联客户 <strong>{customerName}</strong>
      </div>}
      {query.data && !legacyInquiry && (!creation || submitted) && <p className="workflow-guide">{nextStep}</p>}
      {query.data && draft.mode==='standalone' && query.data.item_count===0 && !query.data.native_form && !creation && (
        <div style={{display:'flex',alignItems:'center',justifyContent:'space-between',gap:12,
          padding:'10px 12px',border:'1px solid var(--crm-warning-border)',
          background:'var(--crm-warning-bg)',color:'var(--crm-text-2)'}}>
          <span>暂无打样明细，仍可提交天初 OA 审批，导出的 Excel 将缺少产品名称和数量。请在样品详情的「样品明细」中添加产品，本页填写的产品名称不会生成明细</span>
          <Button size="small" onClick={onClose}>关闭并添加明细</Button>
        </div>
      )}
      {/* 后端 template() 对"未配置/推送关闭"给出 `configured=false` 或 `enabled=false`；
          它的 message（「独立打样模板未配置…」「天初 OA 推送未开启」）就在下面的红字里。
          这里补一句原因，免得那句业务话被当成又一条技术错误。 */}
      {query.data?.template_error && <div role="alert">{query.data.template_error}</div>}
      {!query.isError && query.data && !query.data.template_error && (!query.data.configured || !query.data.enabled) &&
        <div style={{color:'var(--crm-hint, var(--crm-text-3))'}}>
          {requiresSelfOa
            ? '此修订版须单独提交天初 OA。打样模板尚未配置，可以先保存草稿'
            : query.data.configured
            ? '天初 OA 推送当前是关闭的，独立发起会失败；可以保存草稿'
            : '尚未配置天初 OA 打样模板，可以先保存草稿'}
        </div>}
      {requiresSelfOa && query.data?.configured && <div>此修订版将单独提交天初 OA 审批</div>}
      {legacyInquiry ? <p role="status" className="workflow-guide">这张历史单关联的是询价审批。新的打样请单独申请天初 OA 审批</p> : <>
        {creation && query.data?.configured && !query.data.native_form &&
          <div role="status">请配置正式的天初 OA 打样模板。当前可以保存草稿</div>}
        {!creation && <h3 className="oa-form-section-title">天初 OA 审批资料</h3>}
        <div className={query.data?.native_form ? 'sample-request-grid sample-request-grid-native' : 'sample-request-grid'}>
          {oaFields.map(field =>
            <Field key={field.id} span={!['DDSelectField','DDDateField','NumberField'].includes(field.type) && !(inquiry && field.system && ['applicant_name','department','serial'].includes(field.id))}
              label={field.id === 'sample_items' ? '样品明细表' : field.label} required={field.required} hint={field.help_text}>
              {field.type==='description' ? <p className="sample-request-hint" style={{whiteSpace:'pre-line'}}>{field.hint}</p>
              :field.type==='serial' ? <Input readOnly placeholder={submitted ? "编号可在天初 OA 查看" : "由天初 OA 自动编号"}/>
              :field.id==='applicant_name' || field.id==='department' ? <Input readOnly aria-label={field.label}
                placeholder="暂未读取到天初 OA 资料" value={query.data?.prefill?.[field.id] ?? ''}/>
              :field.id==='sample_items' ? <div style={{display:'grid',gap:8}}>
                {!inquiry && references.length > 0 && <div className="sample-request-hint">
                  产品图案 · {references.filter(file => selectedDetailFileIds.includes(file.id)).map(file => file.file_name).join('、') || '未选择'}
                </div>}
                {(inquiry ? detailOptions : query.data?.detail_files ?? []).length > 0 && <Select multiple style={{width:'100%'}}
                  placeholder="选择已上传的样品明细表"
                  value={selectedDetailFileIds} disabled={locked||mutate.isPending||createUnconfirmed}
                  optionList={(inquiry ? detailOptions : query.data?.detail_files ?? []).map(file=>({value:file.id,label:file.file_name}))}
                  onChange={value=>setSelectedDetailFileIds(value as number[])}/>}
                {!locked && <div className="oa-form-upload">
                  <p className="sample-request-hint">请填写并上传 Excel 明细表，提交审批时将一并发送所选资料</p>
                  <div className="sample-request-file-actions">
                  <Upload action="" uploadTrigger="custom" accept={inquiry ? ".xlsx,.xls" : undefined} multiple fileList={detailFiles}
                    disabled={mutate.isPending||createUnconfirmed}
                    onChange={({fileList})=>setDetailFiles(fileList)}>
                    <Button disabled={mutate.isPending||createUnconfirmed}>选择 Excel 文件</Button>
                  </Upload>
                  <Button type="tertiary" theme="borderless" onClick={()=>exportSampleApplicationTemplate()}>下载 Excel 模板</Button>
                  </div>
                </div>}
                {locked && <div>已提交的资料已冻结，请在天初 OA 查看本轮附件</div>}
              </div>
              :field.type==='DDSelectField'?<Select style={{width:'100%'}} placeholder='请选择' value={draft.fields[field.id]||undefined} disabled={locked||mutate.isPending||createUnconfirmed}
                optionList={field.options.map(value=>({value,label:value}))} onChange={value=>setEdited({...draft,fields:{...draft.fields,[field.id]:value as string}})}/>
              :field.type==='DDDateField'?<DatePicker type='date' format='yyyy-MM-dd' style={{width:'100%'}} value={draft.fields[field.id]||undefined} disabled={locked||mutate.isPending||createUnconfirmed}
                onChange={(_,value)=>setEdited({...draft,fields:{...draft.fields,[field.id]:(value as string)||''}})}/>
              :field.type==='NumberField'?<Input inputMode='decimal' placeholder={field.hint} style={{width:'100%'}} value={draft.fields[field.id]||''} disabled={locked||mutate.isPending||createUnconfirmed} onChange={value=>setEdited({...draft,fields:{...draft.fields,[field.id]:value}})}/>
              :<TextArea rows={3} aria-label={field.label}
                placeholder={field.id === 'sample_note' ? '说明打样目的、规格或特殊工艺要求' : undefined}
                value={draft.fields[field.id]||''} disabled={locked||mutate.isPending||createUnconfirmed} onChange={value=>{
                  if (field.id === 'sample_note') setNoteEdited(true)
                  setEdited({...draft,fields:{...draft.fields,[field.id]:value}})
                }}/> }
            </Field>)}
        </div>
        {hasForm && !creation && query.data && !query.data.native_form && (<>
        {/* 天初原生模板没有这些“Excel 补充资料”格：样品明细表改为上传，
            这些字段只服务于旧的钉钉/CRM 导出申请表，不再在原生天初 OA 表单里追问。 */}
        <div style={{borderTop:'1px solid var(--crm-border)', paddingTop:14, marginTop:4, display:'grid', gap:10}}>
        <div style={{display:'flex',alignItems:'center',justifyContent:'space-between',gap:12,flexWrap:'wrap'}}>
          <div style={{fontWeight:600}}>打样申请单补充资料（CRM 导出用）</div>
          {sampleId && <Button size="small" onClick={()=>exportSampleApplicationForm(sampleId)}>下载 CRM 打样申请单</Button>}
        </div>
        <div style={{fontSize:12,lineHeight:1.7,color:'var(--crm-text-3)'}}>
          这些内容只用于 CRM 导出/打印《打样申请单》，不再随天初 OA 审批上传；送审用的样品明细表请在上方上传
        </div>
        <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit, minmax(min(100%, 260px), 1fr))',gap:'10px 12px'}}>
          {([['sample_purpose','打样目的',['客审确认样','报价核算样','定制改款样','送检上架样']],
             ['urgency','紧急程度',['普通','急','紧急']]] as const).map(([key,label,options])=>
            <Field key={key} label={label}>
              <Select style={{width:'100%'}} placeholder="请选择" value={draft.fields['_'+key]||undefined}
                disabled={locked||mutate.isPending||createUnconfirmed}
                optionList={options.map(value=>({value,label:value}))}
                onChange={value=>setEdited({...draft,fields:{...draft.fields,['_'+key]:value as string}})}/>
            </Field>)}
          <Field label="样品情况">
            <SampleSituation value={draft.fields._sample_situation}
              disabled={locked||mutate.isPending||createUnconfirmed}
              onChange={value=>setEdited({...draft,fields:{...draft.fields,_sample_situation:value}})} />
          </Field>
          {!query.data?.native_form && (() => { const raw = draft.fields['_estimated_hours'] || ''; const n = Number(raw)
            const points = raw.trim() && Number.isFinite(n) ? n * 10 : null
            return <>
              <Field label="预计工时（小时）" required>
                <Input className="sample-hours-input" style={{width:'100%'}} value={raw} disabled={locked||mutate.isPending||createUnconfirmed}
                  onChange={value=>{setHoursMissing(false);setEdited({...draft,fields:{...draft.fields,['_estimated_hours']:value}})}}/>
                {/* 这句是"照着做"的提示：告诉人填哪个、系统会替他算什么 */}
                <div style={{marginTop:4,fontSize:12,color:hoursMissing?'var(--crm-error)':'var(--crm-text-3)'}}>
                  {hoursMissing?'请填写预计工时，系统会自动换算打样积分':`工时单位为小时，打样积分按工时 × 10 自动计算`}
                </div>
              </Field>
              {points !== null && <Field label="打样积分">
                <div style={{height:32,lineHeight:'32px',fontSize:13,color:'var(--crm-text-2)'}}>{points} 分</div>
              </Field>}
            </> })()}
          <Field label="打样费用（元）">
            <Input style={{width:'100%'}} placeholder="留空表示未填；免费请填 0" value={draft.fields['_sample_fee']||''}
              disabled={locked||mutate.isPending||createUnconfirmed}
              onChange={value=>setEdited({...draft,fields:{...draft.fields,['_sample_fee']:value}})}/>
          </Field>
          <Field label="交样时间">
            <DatePicker type="date" format="yyyy-MM-dd" showClear style={{width:'100%'}}
              value={draft.fields['_deliver_date'] ? new Date(draft.fields['_deliver_date']) : undefined}
              disabled={locked||mutate.isPending||createUnconfirmed}
              onChange={(_,value)=>setEdited({...draft,fields:{...draft.fields,['_deliver_date']:(value as string)||''}})}/>
          </Field>
          <Field label="打样人">
            <Input style={{width:'100%'}} value={draft.fields['_sample_maker']||''} disabled={locked||mutate.isPending||createUnconfirmed}
              onChange={value=>setEdited({...draft,fields:{...draft.fields,['_sample_maker']:value}})}/>
          </Field>
          {([['material_spec','主要材质和规格'],['product_size','产品尺寸'],['printing','产品印刷'],['accessories','主要辅料'],['packaging','包装要求'],['craft_requirement','做法要求']] as const).map(([key,label])=>
            <Field key={key} label={label} span>
              <TextArea rows={2} value={draft.fields['_'+key]||''} disabled={locked||mutate.isPending||createUnconfirmed}
                onChange={value=>setEdited({...draft,fields:{...draft.fields,['_'+key]:value}})}/>
            </Field>)}
        </div>
        {/* 栏名照申请单原件那一格（主人 2026-10-16：「这个就改成产品图片（多方位图片）」）——
            这里上传的图片会**真的印在申请表「产品图片（多方位图片）」那一格上**（最多 4 张），
            其余文件（PDF 图纸、Excel…）作为天初 OA 附件随单传上去。 */}
        <div style={{fontWeight:600}}>产品图片（多方位图片）</div>
        {!locked && sampleId && <AttachmentPanel businessType="sample" businessId={sampleId} writePermission="sample:manage"
          category="sample_product_image" onlyCategory="sample_product_image" includeUncategorizedImages maxFiles={4}
          accept=".png,.jpg,.jpeg,.gif,.bmp,.webp,.tif,.tiff" uploadLabel="上传产品图片"
          hint="最多4张，仅放入Excel的四个产品图片框，不会作为独立附件传到天初 OA。单个文件不超过20 MB"/>}
        {locked && <div>已提交的资料已冻结，请在天初 OA 查看本轮附件</div>}
        </div>
        </>)}
      </>}
      {sampleId && <div style={{fontWeight:600}}>审批过程与结果</div>}
      {records.map(row=><div key={row.id} style={{border:'1px solid var(--crm-border)',padding:12}}>
        <div>{row.provider === 'self_oa' ? '天初 OA' : '历史审批'} · 第{row.submit_round??1}轮 · {row.status_label} · 最近同步：{time(row.synced_at)}</div>
        {/* 打开这个弹窗就先向天初 OA 对一次（仍在审批中再每 10 秒对一次）。
            原来只靠 5 秒轮询 CRM 快照 + 手动「立即同步」，OA 批完了这边还挂着"待审"，
            用户以为卡住了。AutoOaSync 自己会判 provider/instance/status，非自建 OA 不触发。 */}
        <AutoOaSync row={row} invalidateKeys={[['sample-dingtalk',sampleId],['samples'],['sample-detail',sampleId]]} />
        {row.provider==='self_oa'&&row.instance_id&&<SyncOaButton oaId={row.id} invalidateKeys={[[ 'sample-dingtalk',sampleId ],['samples'],['sample-detail',sampleId]]}/>}
        {row.sync_notice&&<div>{row.sync_notice}</div>}
        <OaFormSnapshot result={row.result}/>
        {row.error&&<div style={{color:'var(--crm-error)'}}>{row.error}</div>}
        <SampleApprovalHistory result={row.result} label={row.status_label} synced={row.synced_at}/>
        {/* 「结果待人工核对」的三个出口（认领/重发/作废）。按钮由服务端的
            allowed_actions 决定 —— 打样这条链原先一个都没有，超时后单据彻底卡死。 */}
        <div style={{marginTop:8,display:'flex',gap:12}}>
          <ResolveOaActions row={row} invalidateKeys={[['sample-dingtalk',sampleId],['samples'],['sample-detail',sampleId]]}
            onAdopt={target=>{setAdoptTarget(target);setAdoptKey(newRequestKey())}}
            onDone={()=>void query.refetch()}/>
        </div>
      </div>)}
      {sampleId&&query.data&&!legacyInquiry&&!records.length&&<div>{submitted?'尚未返回可查看的审批记录，请核对原天初 OA 单或稍后刷新':'尚未提交天初 OA 打样审批'}</div>}
      <AdoptOaInstanceModal target={adoptTarget} requestKey={adoptKey}
        invalidateKeys={[['sample-dingtalk',sampleId],['samples'],['sample-detail',sampleId]]}
        onClose={()=>{setAdoptTarget(null);setAdoptKey(null)}}/>
    </div>
  </Modal>
}
