import InquiryTimeline, { type ApprovalDetail } from './InquiryTimeline'
import type { OaApprovalInstance } from '../../shared/api/dingtalk'
import { IconRefresh } from '@douyinfe/semi-icons'
import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Tag, Toast } from '@douyinfe/semi-ui'
import { api, ApiError } from '../../shared/api/client'
import { withOaSession } from './oaSession'
import { formatBeijingTime } from '../../shared/beijing-time'

type ApprovalComment = {
  id: string
  author_name: string
  text: string
  created_at: string
  is_selected_responder: boolean | null
}

export default function InquiryOaDiscussion({ approvalId, row, commentsOnly }: { commentsOnly?: boolean; approvalId: string; row: OaApprovalInstance }) {
  const [page, setPage] = useState(1)
  const path = '/oa/approval-read/approvals/' + encodeURIComponent(approvalId)
  const result = useQuery({
    queryKey: ['inquiry-oa-discussion', approvalId, row.status, page],
    queryFn: () => withOaSession(async () => {
      const detail = await api.get<ApprovalDetail>(path)
      const comments = await api.get<{ has_next: boolean; results: ApprovalComment[] }>(path + '/comments', { page })
      const unique = new Map(comments.results.map(item => [item.id, item]))
      return { detail, comments: [...unique.values()], hasNext: comments.has_next }
    }),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  })
  const { error, isFetching: busy, refetch } = result
  const visible = busy || error ? undefined : result.data
  const authorize = useMutation({
    mutationFn: () => api.post<{ authorization_url: string }>('/oa/approval-read/authorize'),
  })
  const needsAuthorization = error instanceof ApiError && error.code === 40304
  useEffect(() => {
    if (!needsAuthorization || typeof BroadcastChannel === 'undefined') return
    const channel = new BroadcastChannel('crm-approval-read')
    channel.onmessage = ({ data }) => {
      if (data === 'authorized') void refetch()
    }
    return () => channel.close()
  }, [needsAuthorization, refetch])
  const openAuthorization = async () => {
    const tab = window.open('about:blank', '_blank')
    if (!tab) {
      Toast.error('请允许打开 OA 授权页面')
      return
    }
    tab.opener = null
    try {
      const { authorization_url } = await authorize.mutateAsync()
      tab.location.replace(authorization_url)
    } catch (error) {
      tab.close()
      Toast.error(error instanceof Error ? error.message : '暂时无法打开 OA 授权')
    }
  }

  return <section className="inq-discussion" aria-label="OA 审批意见与报价评论" aria-busy={busy}>
    {!commentsOnly && <InquiryTimeline row={row} detail={visible?.detail} />}
    <header className="inq-discussion-header">
      <h3>{commentsOnly ? 'OA 报价回复' : '报价与讨论'}</h3>
      <Button size="small" theme="borderless" icon={<IconRefresh />} loading={busy} onClick={() => void refetch()}>刷新</Button>
    </header>
    {needsAuthorization ? (
      <div className="inq-discussion-message">
        <div><strong>需要确认 OA 身份</strong><p>请使用本人绑定的 OA 账号，确认后自动显示审批意见和评论。</p></div>
        <Button theme="solid" size="small" loading={authorize.isPending} onClick={() => void openAuthorization()}>去 OA 确认</Button>
      </div>
    ) : (
      <div className="inq-discussion-body">
        {error && <p className="inq-discussion-error" role="alert">{error.message}</p>}
        {busy && <p className="inq-discussion-muted" role="status">正在读取审批意见和评论…</p>}
        {visible && <div className="inq-discussion-comments">

          {visible.comments.length === 0 && <p className="inq-discussion-muted">{page === 1 ? '暂无 OA 评论' : '本页暂无评论'}</p>}
          {visible.comments.map(comment => <article key={comment.id} className="inq-discussion-comment"
            data-responder={comment.is_selected_responder === true}>
            <span className="inq-avatar" aria-hidden="true">{Array.from(comment.author_name.trim())[0] || '人'}</span>
            <div className="inq-discussion-comment-header">
              <div>
                <strong>{comment.author_name}</strong>
                {comment.is_selected_responder == null ? <Tag size="small">未标注</Tag> : comment.is_selected_responder && <Tag size="small" color="blue">报价员</Tag>}
              </div>
              <time dateTime={comment.created_at}>{formatBeijingTime(comment.created_at)}</time>
            </div>
            <p style={{whiteSpace: 'pre-wrap'}}>{comment.text}</p>
          </article>)}
          {(page > 1 || visible.hasNext) && <nav className="inq-discussion-pagination" aria-label="OA 评论分页">
            <Button size="small" disabled={page === 1 || busy} onClick={() => setPage(page - 1)}>上一页</Button>
            <span>第 {page} 页</span>
            <Button size="small" disabled={!visible.hasNext || busy} onClick={() => setPage(page + 1)}>下一页</Button>
          </nav>}
        </div>}
      </div>
    )}
  </section>
}
