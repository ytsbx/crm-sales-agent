import { Modal } from '@douyinfe/semi-ui'

import { api, ApiError } from './client'
import { newRequestKey } from './requestKey'
import { currentAuthEpoch, useAuthStore } from '../store/auth'

type Attempt = {
  requestKey: string
  body: string
}

function confirmOriginal(): Promise<boolean> {
  return new Promise((resolve) => {
    Modal.confirm({
      title: '先核对上一次提交',
      content: '上次保存的结果还没有确认。这次修改的内容会留在表单里。先用原来填写的内容核对上一次保存，确认后再提交现在的内容。',
      okText: '核对原提交',
      cancelText: '返回编辑',
      onOk: () => resolve(true),
      onCancel: () => resolve(false),
    })
  })
}

export async function createWithRetry<T>(url: string, payload: object): Promise<T> {
  const user = useAuthStore.getState().user
  if (!user) throw new Error('登录信息尚未加载，请稍后再试。')
  const epoch = currentAuthEpoch()
  const storageKey = `crm-create-attempt:${user.id}:${url}`
  const body = JSON.stringify(payload)
  let attempt: Attempt
  let recovering: boolean
  try {
    const raw = sessionStorage.getItem(storageKey)
    recovering = raw !== null
    attempt = raw ? JSON.parse(raw) : { requestKey: newRequestKey(), body }
    if (!recovering) sessionStorage.setItem(storageKey, JSON.stringify(attempt))
  } catch {
    throw new Error('浏览器无法保存防重复编号，本次未提交。')
  }
  const clear = () => {
    try {
      const raw = sessionStorage.getItem(storageKey)
      if (raw && (JSON.parse(raw) as Attempt).requestKey === attempt.requestKey) {
        sessionStorage.removeItem(storageKey)
      }
    } catch {
      // 清除失败时保留原编号，下次仍可核对。
    }
  }
  const changed = attempt.body !== body
  if (changed && !(await confirmOriginal())) throw new Error('已返回编辑，上一次提交仍待核对。')
  if (currentAuthEpoch() !== epoch) throw new Error('登录状态已变化，请重新打开表单。')
  const record = JSON.parse(attempt.body)
  let result: T
  try {
    result = await api.post<T>(url, { ...record, request_key: attempt.requestKey })
  } catch (error) {
    const status = error instanceof ApiError ? error.status : undefined
    if (status === 400 || status === 422 || (!recovering && (status === 401 || status === 403 || status === 404))) {
      clear()
      throw error
    }
    if (status === 409 && error instanceof ApiError && error.code !== 40901 && !recovering) {
      clear()
      throw error
    }
    throw new Error('暂未确认这次保存的结果。请保留原表单并再次保存，系统会用同一个编号核对。')
  }
  clear()
  if (changed) throw new Error('上一次保存已确认。请先在列表核对原记录，再决定是否新建当前内容。')
  return result
}
