import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { IconRefresh } from '@douyinfe/semi-icons'
import { Button, Modal, Tag } from '@douyinfe/semi-ui'

import { AppPagination } from '../../shared/components/AppPagination'
import { fields, feedbackFields, getSurveyResults, type SurveyResults } from './api'
import './satisfaction.css'

/** 满意度后端最多返回 20 条；这里不要沿用全站记住的 50/100，否则会触发后端上限。 */
const SATISFACTION_PAGE_SIZE_OPTIONS = [10, 20]

const dateFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', dateStyle: 'medium', timeStyle: 'short' })
const currentMonth = () => new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit',
}).format(new Date())

type ResponseRow = SurveyResults['items'][number]

function ResponseDetail({ row, result, onClose }: { row: ResponseRow; result: SurveyResults; onClose: () => void }) {
  const customer = row.answers.customer_name || '未填写客户名称'
  const groups = result.question_groups ?? [{ title: '逐项评分', questions: result.questions }]
  const facts = fields.filter(([key]) =>
    key !== 'customer_name' && !feedbackFields.some(([field]) => field === key) && row.answers[key])
  const feedback = feedbackFields.filter(([key]) => row.answers[key])
  let scoreIndex = 0

  return (
    <Modal title="客户评价答卷" visible width="min(900px, calc(100vw - 28px))" footer={null} onCancel={onClose}>
      <article className="satisfaction-response">
        <div className="satisfaction-response-header">
          <div>
            <h2>{customer}</h2>
            <p>归属业务员 {row.name} · 提交于 {dateFormat.format(new Date(row.created_at))}</p>
          </div>
          <div className="satisfaction-response-score">
            <span>综合得分</span>
            <strong>{row.score.toFixed(1)} <small>分</small></strong>
            <Tag color={row.needs_followup ? 'orange' : 'blue'}>{row.grade}</Tag>
          </div>
        </div>
        {facts.length > 0 && <section className="satisfaction-response-section">
          <h3>客户与订单信息</h3>
          <dl className="satisfaction-response-facts">{facts.map(([key, label]) => (
            <div className="satisfaction-answer" key={key}><dt>{label}</dt><dd>{row.answers[key]}</dd></div>
          ))}</dl>
        </section>}
        <section className="satisfaction-response-section">
          <h3>逐项评分</h3>
          <div className="satisfaction-response-groups">{groups.map((group) => (
            <div className="satisfaction-response-group" key={group.title}>
              {groups.length > 1 && <h4>{group.title}</h4>}
              <ul>{group.questions.map((question) => {
                const score = row.answers.scores[scoreIndex++]
                return <li key={question}><span>{question}</span><strong>{score} 分</strong></li>
              })}</ul>
            </div>
          ))}</div>
        </section>
        {feedback.length > 0 && <section className="satisfaction-response-section">
          <h3>客户意见</h3>
          <dl className="satisfaction-response-feedback">{feedback.map(([key, label]) => (
            <div className="satisfaction-answer" key={key}><dt>{label}</dt><dd>{row.answers[key]}</dd></div>
          ))}</dl>
        </section>}
      </article>
    </Modal>
  )
}

export default function SurveyResultsPanel({ userId, personal = false }: { userId: number; personal?: boolean }) {
  const [month, setMonth] = useState(currentMonth)
  const [salesperson, setSalesperson] = useState<number>()
  const [page, setPage] = useState(1)
  // 不读全站分页记忆：满意度后端上限是 20，跟着全站用 50/100 会被 422。
  const [pageSize, setPageSize] = useState(20)
  const [selected, setSelected] = useState<string>()
  const query = useQuery({
    queryKey: ['satisfaction-results', userId, personal ? 'self' : 'all', month, personal ? undefined : salesperson, page, pageSize],
    queryFn: () => getSurveyResults(month, page, personal ? undefined : salesperson, pageSize),
  })
  const result = query.data
  const detail = result?.items.find((row) => row.id === selected)
  const selectedName = result?.summary.find((row) => row.salesperson_id === salesperson)?.name

  return (
    <section className="analytics-view satisfaction-results" aria-label="客户满意度">
      {personal && <p className="analytics-scope-note">仅显示通过你的专属链接提交的客户评价。</p>}
      <div className="toolbar">
        <label>统计月份 <input type="month" value={month} onChange={(event) => {
          if (!event.target.value) return
          setMonth(event.target.value)
          setSalesperson(undefined)
          setPage(1)
        }} /></label>
        <Button type="primary" theme="outline" icon={<IconRefresh />} loading={query.isFetching}
          onClick={() => void query.refetch()}>刷新</Button>
      </div>
      {query.isLoading && <p role="status">正在加载评价</p>}
      {query.isError && <p role="alert">{query.error.message}</p>}
      {result && (result.summary.length ? <>
        <section className="satisfaction-results-section">
          <div className="satisfaction-results-heading"><h2>{personal ? '我的评价汇总' : '业务员汇总'}</h2></div>
          <div className="satisfaction-table">
            <table>
              <thead><tr><th>业务员</th><th>评价份数</th><th>平均分</th><th>80 分达标率</th><th>低于 70 分</th></tr></thead>
              <tbody>{result.summary.map((row) => <tr key={row.salesperson_id} className={salesperson === row.salesperson_id ? 'satisfaction-row-selected' : undefined}>
                <th scope="row">{personal ? row.name : <Button theme="borderless" aria-pressed={salesperson === row.salesperson_id}
                  onClick={() => { setSalesperson(row.salesperson_id); setPage(1) }}>{row.name}</Button>}</th>
                <td>{row.count}</td><td><strong>{row.average.toFixed(1)}</strong></td>
                <td>{(row.passing / row.count * 100).toFixed(1)}%</td><td>{row.needs_followup}</td>
              </tr>)}</tbody>
            </table>
          </div>
        </section>
        <section className="satisfaction-results-section">
          <div className="satisfaction-results-heading">
            <h2>{personal ? '我的客户评价' : selectedName ? `${selectedName}的客户评价` : '客户评价明细'}</h2>
            <span>{result.total} 份</span>
            {!personal && salesperson !== undefined && <Button theme="borderless" onClick={() => { setSalesperson(undefined); setPage(1) }}>查看全部</Button>}
          </div>
          <div className="satisfaction-table">
            <table>
              <thead><tr><th>客户</th><th>合作订单</th><th>业务员</th><th>得分</th><th>满意度</th><th>提交时间</th><th>操作</th></tr></thead>
              <tbody>{result.items.map((row) => <tr key={row.id}>
                <th scope="row">{row.answers.customer_name || '未填写'}</th>
                <td>{row.answers.order_number || '—'}</td><td>{row.name}</td><td><strong>{row.score.toFixed(1)}</strong></td>
                <td><Tag color={row.needs_followup ? 'orange' : 'grey'}>{row.grade}</Tag>
                  {row.needs_followup && <span className="satisfaction-followup">需回访</span>}</td>
                <td>{dateFormat.format(new Date(row.created_at))}</td>
                <td><Button theme="borderless" onClick={() => setSelected(row.id)}>查看答卷</Button></td>
              </tr>)}</tbody>
            </table>
          </div>
          {result.total > 0 && (
            <AppPagination page={page} pageSize={pageSize} total={result.total}
              pageSizeOptions={SATISFACTION_PAGE_SIZE_OPTIONS}
              onPageChange={setPage}
              onPageSizeChange={(size) => { setPageSize(size); setPage(1) }} />
          )}
        </section>
        {detail && <ResponseDetail row={detail} result={result} onClose={() => setSelected(undefined)} />}
      </> : <p role="status">本月暂无客户评价</p>)}
    </section>
  )
}
