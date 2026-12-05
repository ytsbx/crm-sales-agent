import { useRef } from 'react'
import { Link } from 'react-router-dom'
import { useMutation } from '@tanstack/react-query'
import { IconCopy, IconLink } from '@douyinfe/semi-icons'
import { Button, Toast } from '@douyinfe/semi-ui'

import SectionCard from '../../shared/components/SectionCard'
import { ApiError } from '../../shared/api/client'
import { getMySurveyLink } from './api'
import './satisfaction.css'

export default function SurveyLinkPanel() {
  const link = useMutation({ mutationFn: getMySurveyLink })
  const input = useRef<HTMLInputElement>(null)
  const previewPath = link.data?.path
  const url = link.data?.public_url ?? ''
  const unavailable = link.error instanceof ApiError && (link.error.status === 404 || link.error.status === 502)

  async function copyLink() {
    try {
      await navigator.clipboard.writeText(url)
      Toast.success('已复制问卷链接')
    } catch {
      input.current?.focus()
      input.current?.select()
      Toast.warning('已选中链接，可手动复制')
    }
  }

  return (
    <SectionCard className="satisfaction-link-card">
      <div className="satisfaction-link-row">
        <span className="satisfaction-link-icon" aria-hidden="true"><IconLink /></span>
        <div className="satisfaction-link-copy">
          <h3>客户评价链接</h3>
          <p>客户打开后可直接评价，结果自动记到你名下</p>
        </div>
        <div className="satisfaction-link-actions">
          <Link to="/analytics?view=satisfaction">查看评价结果</Link>
          {previewPath ? (
            <>
              <a href={url || previewPath} target="_blank" rel="noreferrer">预览问卷</a>
              {url && <Button theme="outline" icon={<IconCopy />} onClick={copyLink}>复制客户链接</Button>}
            </>
          ) : (
            <Button theme="outline" icon={<IconLink />} loading={link.isPending} onClick={() => link.mutate()}>
              {link.isError ? '重试获取' : '获取专属链接'}
            </Button>
          )}
        </div>
      </div>
      {url && <input className="satisfaction-link-url" ref={input} aria-label="专属问卷链接" value={url}
        readOnly onFocus={(event) => event.currentTarget.select()} />}
      {previewPath && !url && <p className="satisfaction-link-note">当前仅供内部预览，配置公开问卷地址后可复制客户链接</p>}
      {link.isError && <p role="alert" className="satisfaction-link-error">
        {unavailable ? '问卷服务暂时不可用，请稍后重试' : link.error.message}
      </p>}
    </SectionCard>
  )
}
