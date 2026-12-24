import InquiryTimeline from './InquiryTimeline'
import type { OaApprovalInstance } from '../../shared/api/dingtalk'
import { IconRefresh } from '@douyinfe/semi-icons'
import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button, Tag, Toast } from '@douyinfe/semi-ui'
import { api, ApiError } from '../../shared/api/client'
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
  const detail = useQuery({
    queryKey: ['inquiry-oa-opinion', approvalId, row.status],
    queryFn: () => api.get<{ approval_opinion?: string | null; submitted_at?: string; status?: string }>(path),
    retry: false,
    gcTime: 0,
  })
  const comments = useQuery({
    queryKey: ['inquiry-oa-comments', approvalId, row.status, page],
    queryFn: () => api.get<{ has_next: boolean; results: ApprovalComment[] }>(path + '/comments', { page }),
    enabled: detail.isSuccess,
    retry: false,
    gcTime: 0,
  })
  const authorize = useMutation({
    mutationFn: () => api.post<{ authorization_url: string }>('/oa/approval-read/authorize'),
  })
  const error = detail.error || comments.error
  const needsAuthorization = error instanceof ApiError && error.code === 40304
  const { refetch: reloadApproval } = detail
  const { refetch: reloadComments } = comments
  const commentExpired = comments.isError
  useEffect(() => {
    if (!needsAuthorization || typeof BroadcastChannel === 'undefined') return
    const channel = new BroadcastChannel('crm-approval-read')
    channel.onmessage = ({ data }) => {
      if (data === 'authorized') void reloadApproval().then(result => {
        if (result.isSuccess && commentExpired) void reloadComments()
      })
    }
    return () => channel.close()
  }, [needsAuthorization, reloadApproval, reloadComments, commentExpired])
  const refresh = async () => {
    const result = await detail.refetch()
    if (result.isSuccess) await comments.refetch()
  }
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

  const busy = detail.isFetching || comments.isFetching
  return <section className="inq-discussion" aria-label="OA 审批意见与报价评论" aria-busy={busy}>
    {!commentsOnly && <InquiryTimeline row={row} detail={error ? undefined : detail.data} />}
    <header className="inq-discussion-header">
      <h3>{commentsOnly ? 'OA 原始报价与讨论' : '报价与讨论'}</h3>
      <Button size="small" theme="borderless" icon={<IconRefresh />} loading={busy} onClick={() => void refresh()}>刷新</Button>
    </header>
    {needsAuthorization ? (
      <div className="inq-discussion-message">
        <div><strong>授权查看审批意见和评论</strong><p>使用本人绑定的天初 OA 账号授权，完成后自动加载，无需退出 CRM。</p></div>
        <Button theme="solid" size="small" loading={authorize.isPending} onClick={() => void openAuthorization()}>使用 OA 授权</Button>
      </div>
    ) : (
      <div className="inq-discussion-body">
        {error && <p className="inq-discussion-error" role="alert">{error.message}</p>}
        {detail.isPending && <p className="inq-discussion-muted" role="status">正在读取审批意见和评论…</p>}
        {!error && detail.isSuccess && <div className="inq-discussion-comments">

          {comments.isPending && <p className="inq-discussion-muted" role="status">正在加载评论…</p>}
          {comments.data?.results.length === 0 && <p className="inq-discussion-muted">{page === 1 ? '暂无 OA 评论' : '本页暂无评论'}</p>}
          {comments.data?.results.map(comment => <article key={comment.id} className="inq-discussion-comment"
            data-responder={comment.is_selected_responder === true}>
            <span className="inq-avatar" aria-hidden="true">{Array.from(comment.author_name.trim())[0] || '人'}</span>
            <div className="inq-discussion-comment-header">
              <div>
                <strong>{comment.author_name}</strong>
                {comment.is_selected_responder && <Tag size="small" color="blue">报价员</Tag>}
              </div>
              <time dateTime={comment.created_at}>{formatBeijingTime(comment.created_at)}</time>
            </div>
            <p>{comment.text}</p>
          </article>)}
          {(page > 1 || comments.data?.has_next) && <nav className="inq-discussion-pagination" aria-label="OA 评论分页">
            <Button size="small" disabled={page === 1 || comments.isFetching} onClick={() => setPage(page - 1)}>上一页</Button>
            <span>第 {page} 页</span>
            <Button size="small" disabled={!comments.data?.has_next || comments.isFetching} onClick={() => setPage(page + 1)}>下一页</Button>
          </nav>}
        </div>}
      </div>
    )}
  </section>
}
