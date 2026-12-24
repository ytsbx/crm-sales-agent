import { create } from 'zustand'
import { currentAuthEpoch, useAuthStore } from '../../shared/store/auth'
import { ApiError } from '../../shared/api/client'
import { listInquiryApprovals, type OaApprovalInstance } from '../../shared/api/dingtalk'

type Task = {
  title: string
  message: string
  state: 'running' | 'success' | 'warning'
  resume?: () => void
}
export const useInquiryTask = create<{task?: Task}>(() => ({}))
export const submittingInquiry = () => useInquiryTask.getState().task?.state === 'running'
function beforeLeave(event: BeforeUnloadEvent) {
  event.preventDefault()
  event.returnValue = ''
}
export function clearInquiryTask() {
  window.removeEventListener('beforeunload', beforeLeave)
  useInquiryTask.setState({task: undefined})
}
useAuthStore.subscribe((next, prev) => {
  if (next.token !== prev.token) clearInquiryTask()
})

export function beginInquiryTask(title: string) {
  const epoch = currentAuthEpoch()
  const active = () => epoch === currentAuthEpoch()
  const update = (message: string, state: Task['state'] = 'running', resume?: () => void) => {
    if (!active()) return
    if (state !== 'running') window.removeEventListener('beforeunload', beforeLeave)
    useInquiryTask.setState({task: {title, message, state, resume}})
  }
  window.addEventListener('beforeunload', beforeLeave)
  update('正在保存询价')
  function stage(message: string) {
    if (!active()) throw new Error('登录状态已变更')
    update(message)
  }
  async function submit(id: number, send: () => Promise<OaApprovalInstance>, resubmit: boolean) {
    stage('正在提交至天初 OA，等待回执')
    try {
      return await send()
    } catch (error) {
      if (error instanceof ApiError && error.status && error.status >= 400 && error.status < 500 && error.status !== 408) throw error
      stage('正在核对天初 OA 提交结果')
      // 只查回执，不重发；重新提交时旧轮次不能代表本次结果。
      const records = await listInquiryApprovals(id).catch(() => [])
      if (!resubmit && records.length === 1 && records[0].instance_id &&
        ['pending','approved'].includes(records[0].status)) return records[0]
      return null
    }
  }
  return {stage, update, submit, active}
}
