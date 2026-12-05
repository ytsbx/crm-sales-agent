import { useState, type FormEvent } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useParams } from 'react-router-dom'

import { customerFields, feedbackFields, getSurvey, submitSurvey, type Answers, type Survey } from './api'
import './satisfaction.css'

const ratings = [5, 4, 3, 2, 1]

/** 四字评分（非常满意 / 很不满意）在手机窄屏上从中间断行，避免挤成“很不满 / 意”。 */
function ratingText(text: string) {
  if (text.length < 4) return text
  return <>{text.slice(0, 2)}<br className="satisfaction-option-break" />{text.slice(2)}</>
}

function SurveyForm({ token, survey }: { token: string; survey: Survey }) {
  const questions = survey.groups.flatMap((group) => group.questions)
  const [scores, setScores] = useState<Record<number, number>>({})
  const [answers, setAnswers] = useState<Answers>({})
  const [requestId] = useState(() => crypto.randomUUID())
  const [formError, setFormError] = useState('')
  const submission = useMutation({ mutationFn: (body: Parameters<typeof submitSurvey>[1]) => submitSurvey(token, body) })
  const answeredCount = Object.keys(scores).length

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (submission.isPending) return
    if (!(answers.customer_name ?? '').trim()) {
      setFormError('请填写您的公司名称')
      const input = event.currentTarget.elements.namedItem('customer_name')
      if (input instanceof HTMLInputElement) input.focus()
      return
    }
    setFormError('')
    submission.mutate(submission.variables ?? {
      ...answers,
      request_id: requestId,
      template_version: survey.template_version,
      scores: questions.map((_, index) => scores[index] ?? ratings[0]),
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
          <div className="satisfaction-eyebrow">客户体验反馈</div>
          <h1>客户满意度问卷</h1>
          <p>请按您的实际体验逐项评分</p>
        </div>
        <div className="satisfaction-progress">
          <span>填写进度</span>
          <span className="satisfaction-progress-count" aria-live="polite">{answeredCount} / {questions.length} 项</span>
          <progress aria-label="评分完成进度" value={answeredCount} max={questions.length} />
        </div>
      </header>
      <form id="satisfaction-survey-form" onSubmit={submit} noValidate>
        <fieldset className="satisfaction-form" disabled={!!submission.variables}>
          <section className="satisfaction-section">
            <h2><span className="satisfaction-section-number">01</span>基本信息</h2>
            <div className="satisfaction-customer-fields">
              {customerFields.map((field) => {
                return (
                  <label className="satisfaction-field" key={field.key}>
                    <span>
                      {field.key === 'customer_name' ? '您的公司名称' : field.label}
                      {field.key === 'customer_name' && <span className="satisfaction-required" aria-hidden> *</span>}
                    </span>
                    <input type="text"
                      name={field.key}
                      required={field.key === 'customer_name'}
                      aria-required={field.key === 'customer_name'}
                      aria-invalid={field.key === 'customer_name' && !!formError}
                      placeholder={field.key === 'customer_name' ? '请填写公司全称或您的称呼' : undefined}
                      maxLength={field.maxLength}
                      value={answers[field.key] ?? ''}
                      onChange={(event) => {
                        setAnswers({ ...answers, [field.key]: event.target.value })
                        if (field.key === 'customer_name' && formError) setFormError('')
                      }} />
                    {field.key === 'customer_name' && formError && (
                      <span className="satisfaction-field-error" role="alert">{formError}</span>
                    )}
                  </label>
                )
              })}
            </div>
          </section>
          {survey.groups.map((group, groupIndex) => (
            <section className="satisfaction-section" key={group.title}>
              <h2><span className="satisfaction-section-number">{String(groupIndex + 2).padStart(2, '0')}</span>{group.title}</h2>
              {group.questions.map((question) => {
                const index = questions.indexOf(question)
                return (
                  <div className="satisfaction-question-item" key={question.text}>
                    <fieldset className="satisfaction-question">
                      <legend>{index + 1}. {question.text}</legend>
                      <div className="satisfaction-options">
                        {ratings.map((rating) => (
                          <label key={rating}>
                            <input type="radio" name={`score-${index}`} value={rating}
                              checked={scores[index] === rating}
                              onChange={() => setScores((previous) => ({ ...previous, [index]: rating }))} />
                            <span>{ratingText(survey.ratings[rating])}</span>
                          </label>
                        ))}
                      </div>
                    </fieldset>
                  </div>
                )
              })}
            </section>
          ))}
          <section className="satisfaction-section">
            <h2><span className="satisfaction-section-number">{String(survey.groups.length + 2).padStart(2, '0')}</span>意见与建议</h2>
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
          <p className="satisfaction-footer-note">感谢您的时间，每一份反馈都很重要。</p>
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
