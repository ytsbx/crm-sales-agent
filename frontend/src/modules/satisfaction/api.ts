import { api } from '../../shared/api/client'

type Question = { text: string; weight: number }
export type Survey = {
  template_version: number
  groups: { title: string; questions: Question[] }[]
  ratings: Record<number, string>
}

export const feedbackFields = [
  ['best', '最满意的方面'],
  ['improvement', '最需要改进的方面'],
  ['suggestions', '其他建议 / 期望'],
  ['willingness', '是否愿意继续合作并推荐给同行'],
] as const

export const customerFields = [
  { key: 'customer_name', label: '客户名称', type: 'text', maxLength: 150 },
  { key: 'wangwang_store', label: '阿里旺旺ID/店铺', type: 'text', maxLength: 150 },
  { key: 'contacted_salesperson', label: '对接业务员', type: 'text', maxLength: 150 },
  { key: 'order_number', label: '合作订单', type: 'text', maxLength: 150 },
  { key: 'evaluation_date', label: '评价日期', type: 'date' },
  { key: 'evaluator_contact', label: '评价人/联系电话', type: 'text', maxLength: 150 },
] as const

export const fields = [
  ...customerFields.map(({ key, label }) => [key, label] as const),
  ...feedbackFields,
  ['evaluator_name', '评价人'],
  ['phone', '联系电话'],
] as const

export type Answers = Partial<Record<(typeof fields)[number][0], string>>
export type SurveyResults = {
  summary: { salesperson_id: number; name: string; count: number; average: number; passing: number; needs_followup: number }[]
  items: {
    id: string; name: string; created_at: string; score: number; grade: string
    needs_followup: boolean; answers: Answers & { scores: number[] }
  }[]
  questions: string[]
  question_groups?: { title: string; questions: string[] }[]
  total: number
  page_size: number
}

async function publicRequest<T>(token: string, body?: object): Promise<T> {
  const response = await fetch('/api/v1/satisfaction/public/' + encodeURIComponent(token) + (body ? '/responses' : ''), {
    method: body ? 'POST' : 'GET',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
  })
  const payload = await response.json().catch(() => null)
  if (!response.ok || payload?.code !== 0) {
    throw new Error(payload?.message || '暂时无法连接，请稍后重试')
  }
  return payload.data as T
}

export const getSurvey = (token: string) => publicRequest<Survey>(token)
export const submitSurvey = (token: string, body: Answers & {
  request_id: string; template_version: number; scores: number[]
}) => publicRequest(token, body)
export const getMySurveyLink = () => api.post<{ path: string; public_url: string | null }>('/satisfaction/my-link')
export const getSurveyResults = (month: string, page: number, salespersonId?: number) =>
  api.get<SurveyResults>('/satisfaction/results', { month: month + '-01', page, salesperson_id: salespersonId })
export const surveyLinkRoles = ['salesperson', 'sales_manager', 'admin']
