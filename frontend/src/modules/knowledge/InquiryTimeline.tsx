import { IconClock, IconClose, IconComment, IconSend, IconTick } from '@douyinfe/semi-icons'
import type { OaApprovalInstance } from '../../shared/api/dingtalk'
import { approvalProgress, formatApprovalEventTime, formatApprovalTime } from './approval-progress'

export type ApprovalDetail = {
  submitted_at?: string
  approval_opinion?: string | null
  status?: string
  approval_decision?: {
    actor_name?: string | null
    decided_at?: string | null
    opinion?: string | null
    rejection_reason?: string | null
  } | null
}
const text = (value: unknown) => typeof value === 'string' ? value.trim() : ''

export default function InquiryTimeline({ row, detail }: { row: OaApprovalInstance; detail?: ApprovalDetail }) {
  const data = row.result ?? {}
  const submitted = detail?.submitted_at || text(data.submitted_at)
  const history = approvalProgress(data).map(entry => ({
    ...entry, date: formatApprovalEventTime(entry.time),
  })).sort((a, b) => a.date.localeCompare(b.date))
  const internal = row.provider === 'crm'
  const oa = row.provider === 'self_oa'
  const decision = ['approved', 'rejected'].includes(row.status)
  const pending = row.status === 'pending'
  const pendingNames = Array.isArray(data.pending_assignees)
    ? Array.from(new Set(data.pending_assignees.map(item => text(item?.name)).filter(Boolean))).join('、') : ''
  const mismatch = oa && detail?.status && detail.status !== row.status
  const final = oa && decision && !mismatch ? detail?.approval_decision : null
  const reviewer = internal ? text(data.reviewer) : text(final?.actor_name) || text(data.approver_name)
  const reviewed = internal ? text(data.time) : text(final?.decided_at) || text(data.reviewed_at)
  const opinion = internal ? text(data.comment) : decision && (detail?.approval_opinion || final?.opinion)
  const reason = row.status === 'rejected' ? final?.rejection_reason : null
  const result = decision ? row.status === 'approved' ? '审批通过' : '审批驳回'
    : pending ? '等待审批' : row.status_label
  return <ol className="inq-timeline" aria-label="审批时间线">
    {(submitted || (!history.length && row.created_at)) && <li>
      <span className="inq-step-icon"><IconSend /></span>
      <div className="inq-step-line">
        <strong>{submitted ? '提交询价' : '创建审批记录'}</strong>
        <time>{formatApprovalTime(submitted || row.created_at)}</time>
      </div>
      {text(data.owner_name) && <p>申请人　{text(data.owner_name)}</p>}
    </li>}
    {history.map((entry, index) => <li key={index}>
      <span className="inq-step-icon"><IconComment /></span>
      <div className="inq-step-line"><strong>{entry.node}</strong><time>{entry.date}</time></div>
      <p>{entry.person}{entry.status !== entry.node && ' · ' + entry.status}</p>
      {entry.remark && <p className="inq-note">{entry.remark}</p>}
    </li>)}
    <li data-state={row.status}>
      <span className="inq-step-icon">{decision ? row.status === 'approved' ? <IconTick /> : <IconClose /> : <IconClock />}</span>
      <div className="inq-step-line">
        <strong>{result}</strong>
        {decision && reviewed && <time>{formatApprovalTime(reviewed)}</time>}
      </div>
      {pending && !mismatch && (pendingNames || text(data.assignee_name)) &&
        <p>待处理人　{pendingNames || text(data.assignee_name)}</p>}
      {decision && reviewer && <p>审批人　{reviewer}</p>}
      {oa && decision && !history.length && (!reviewer || !reviewed) &&
        <p className="inq-step-hint">OA 未返回{[!reviewer && '审批人', !reviewed && '审批时间'].filter(Boolean).join('和')}</p>}
      {mismatch ? <p>OA 状态已变化，请同步审批记录</p>
        : <>
          {opinion && opinion !== reason && <p className="inq-note"><b>审批意见</b>{opinion}</p>}
          {reason && <p className="inq-note"><b>驳回原因</b>{reason}</p>}
        </>}
    </li>
  </ol>
}
