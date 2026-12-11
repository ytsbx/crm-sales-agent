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

function attemptStorageKey(userId: number, url: string, sourceId?: number | string) {
  return `crm-create-attempt:${userId}:${url}${sourceId === undefined ? '' : `:${sourceId}`}`
}

export function hasPendingCreate(url: string, sourceId?: number | string): boolean {
  const user = useAuthStore.getState().user
  try {
    return Boolean(user && sessionStorage.getItem(attemptStorageKey(user.id, url, sourceId)))
  } catch {
    return false
  }
}

export async function createWithRetry<T>(url: string, payload: object | null, sourceId?: number | string): Promise<T> {
  const user = useAuthStore.getState().user
  if (!user) throw new Error('登录信息尚未加载，请稍后再试。')
  const epoch = currentAuthEpoch()
  const storageKey = attemptStorageKey(user.id, url, sourceId)
  const body = payload === null ? null : JSON.stringify(payload)
  let attempt: Attempt | null
  let recovering: boolean
  try {
    const raw = sessionStorage.getItem(storageKey)
    recovering = raw !== null
    if (raw) {
      attempt = JSON.parse(raw)
    } else if (body !== null) {
      attempt = { requestKey: newRequestKey(), body }
      sessionStorage.setItem(storageKey, JSON.stringify(attempt))
    } else {
      attempt = null
    }
  } catch {
    throw new Error('浏览器无法保存防重复编号，本次未提交。')
  }
  if (!attempt) throw new Error('没有待核对的提交，请刷新列表。')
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
  const changed = body !== null && attempt.body !== body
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
    if (status === 409 && error instanceof ApiError) {
      // 40902：这把编号对应的上一次提交「没有正常结束」（超时/进程崩溃被后端标成失败），
      // 或者同键内容不一致。两种情况都意味着编号已作废、永远核对不成功。
      // 以前只在「非核对模式」下清编号，核对模式里会被这个 409 一直挡住：
      // 点一次弹一次「先核对上一次提交」，核对又失败 —— 用户彻底建不了东西。
      // 现在统一清掉，让用户按当前表单重新提交；重名由列表页的同名查重兜底。
      if (error.code === 40902) {
        clear()
        throw new Error('核对结果：上一次提交没有成功，服务器已把那条记录作废。本地已清掉待核对内容，请重新提交；提交前建议先到列表确认没有建成重复记录。')
      }
      // 40901：同一把编号还在服务器处理中，编号仍有效，保留着等用户稍后重试。
      if (error.code === 40901) {
        throw new Error('上一次提交还在服务器处理中，请等几秒再点一次，先不要改动表单内容。')
      }
      if (!recovering) {
        clear()
        throw error
      }
    }
    throw new Error('暂未确认这次保存的结果。请保留原表单并再次保存，系统会用同一个编号核对。')
  }
  clear()
  if (changed) throw new Error('上一次保存已确认。请先在列表核对原记录，再决定是否新建当前内容。')
  return result
}
