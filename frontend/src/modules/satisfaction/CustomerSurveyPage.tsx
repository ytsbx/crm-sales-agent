import { useState, type FormEvent } from 'react'
import { DatePicker } from '@douyinfe/semi-ui'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useParams } from 'react-router-dom'

import { customerFields, feedbackFields, getSurvey, submitSurvey, type Answers, type Survey } from './api'
import './satisfaction.css'

const ratings = [5, 4, 3, 2, 1]

function SurveyForm({ token, survey }: { token: string; survey: Survey }) {
  const [scores, setScores] = useState<Record<number, number>>({})
  const [answers, setAnswers] = useState<Answers>({})
  const [requestId] = useState(() => crypto.randomUUID())
  const submission = useMutation({ mutationFn: (body: Parameters<typeof submitSurvey>[1]) => submitSurvey(token, body) })
  const questions = survey.groups.flatMap((group) => group.questions)
  const answeredCount = Object.keys(scores).length

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submission.isPending) return
    submission.mutate(submission.variables ?? {
      ...answers,
      request_id: requestId,
      template_version: survey.template_version,
      scores: questions.map((_, index) => scores[index]),
    })
  }

  if (submission.isSuccess) {
    return (
      <div className="satisfaction-intro satisfaction-confirmation">
        <span className="satisfaction-confirmation-mark" aria-hidden="true">✓</span>
        <h1>感谢您的评价</h1>
        <p role="status">评价已提交</p>
      </div>
    )
  }

  return (
    <>
      <header className="satisfaction-intro">
        <div>
          <h1>客户满意度问卷</h1>
          <p>请按您的实际体验逐项评分</p>
        </div>
        <div className="satisfaction-progress">
          <span>填写进度</span>
          <span className="satisfaction-progress-count" aria-live="polite">{answeredCount} / {questions.length} 项</span>
          <progress aria-label="评分完成进度" value={answeredCount} max={questions.length} />
        </div>
      </header>
      <form onSubmit={submit}>
        <fieldset className="satisfaction-form" disabled={!!submission.variables}>
          <section className="satisfaction-section">
            <h2>客户与订单信息</h2>
            <div className="satisfaction-customer-fields">
              {customerFields.map((field) => {
                const required = field.key === 'customer_name'
                return (
                  <label className="satisfaction-field" key={field.key}>
                    <span>{field.label}{required && <span className="satisfaction-required" aria-hidden="true"> *</span>}</span>
                    {field.type === 'date' ? (
                      <DatePicker className="satisfaction-date-picker" aria-label={field.label}
                        type="date" format="yyyy-MM-dd" placeholder="选择日期" inputReadOnly showClear
                        value={answers[field.key] ?? ''}
                        disabled={!!submission.variables}
                        onChange={(_, date) => setAnswers({ ...answers, [field.key]: typeof date === 'string' && date ? date : undefined })} />
                    ) : (
                      <input type="text" required={required} pattern={required ? '.*\\S.*' : undefined}
                        maxLength={field.maxLength}
                        value={answers[field.key] ?? ''}
                        onChange={(event) => setAnswers({ ...answers, [field.key]: event.target.value })} />
                    )}
                  </label>
                )
              })}
            </div>
          </section>
          {survey.groups.map((group) => (
            <section className="satisfaction-section" key={group.title}>
              <h2>{group.title}</h2>
              {group.questions.map((question) => {
                const index = questions.indexOf(question)
                return (
                  <fieldset className="satisfaction-question" key={question.text}>
                    <legend>{question.text}</legend>
                    <div className="satisfaction-options">
                      {ratings.map((rating) => (
                        <label key={rating}>
                          <input type="radio" name={`score-${index}`} required value={rating}
                            checked={scores[index] === rating}
                            onChange={() => setScores((previous) => ({ ...previous, [index]: rating }))} />
                          <span><b>{rating}</b><small>{survey.ratings[rating]}</small></span>
                        </label>
                      ))}
                    </div>
                  </fieldset>
                )
              })}
            </section>
          ))}
          <section className="satisfaction-section">
            <h2>客户意见</h2>
            {feedbackFields.map(([key, label]) => (
              <label className="satisfaction-field" key={key}>{label}
                <textarea maxLength={1500} rows={2} value={answers[key] ?? ''}
                  onChange={(event) => setAnswers({ ...answers, [key]: event.target.value })} />
              </label>
            ))}
          </section>
        </fieldset>
        <footer className="satisfaction-footer">
          {submission.isError && <p role="alert">{submission.error.message}</p>}
          <button type="submit" disabled={submission.isPending}>
            {submission.isPending ? '提交中' : submission.isError ? '重试提交' : '提交评价'}
          </button>
        </footer>
      </form>
    </>
  )
}

export default function CustomerSurveyPage() {
  const { token = '' } = useParams()
  const query = useQuery({ queryKey: ['public-survey', token], queryFn: () => getSurvey(token), retry: false })
  return (
    <main className="satisfaction-public">
      <div className="satisfaction-sheet">
        {query.data ? <SurveyForm key={token} token={token} survey={query.data} /> : (
          <div className="satisfaction-intro">
            <h1>客户满意度问卷</h1>
            {query.isError ? <><p role="alert">{query.error.message}</p><button type="button" onClick={() => void query.refetch()}>重试</button></> :
              <p role="status">正在加载问卷</p>}
          </div>
        )}
      </div>
    </main>
  )
}
