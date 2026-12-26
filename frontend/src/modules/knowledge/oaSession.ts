import { api, ApiError } from '../../shared/api/client'
import { currentAuthEpoch } from '../../shared/store/auth'

// OA decides whether the current browser session may issue a grant without interaction.
// The callback exchanges the code on the server. No credentials cross the frame boundary.
async function checkOaSession(epoch: number) {
  const { authorization_url } = await api.post<{ authorization_url: string }>(
    '/oa/approval-read/authorize?silent=true', undefined, { timeout: 8000 },
  )
  const url = new URL(authorization_url)
  const state = url.searchParams.get('state')
  if (epoch !== currentAuthEpoch() || url.protocol !== 'https:' ||
      url.searchParams.get('prompt') !== 'none' || !state?.startsWith('ar_')) return false

  return new Promise<boolean>((resolve) => {
    const frame = document.createElement('iframe')
    frame.hidden = true
    frame.title = '核验 OA 登录状态'
    frame.referrerPolicy = 'no-referrer'
    const finish = (ok: boolean) => {
      window.clearTimeout(timer)
      window.removeEventListener('message', receive)
      frame.remove()
      resolve(ok && currentAuthEpoch() === epoch)
    }
    const receive = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || event.source !== frame.contentWindow ||
          event.data?.type !== 'crm-approval-read' || event.data.state !== state) return
      finish(event.data.authorized === true)
    }
    const timer = window.setTimeout(() => finish(false), 12000)
    window.addEventListener('message', receive)
    frame.onerror = () => finish(false)
    frame.src = url.href
    document.body.append(frame)
  })
}

let pending: { epoch: number; result: Promise<boolean> } | undefined

/** Only a missing/expired grant gets one attempt. Never retry a denied approval. */
export async function withOaSession<T>(read: () => Promise<T>): Promise<T> {
  const epoch = currentAuthEpoch()
  try {
    return await read()
  } catch (error) {
    if (!(error instanceof ApiError) || error.code !== 40304 || currentAuthEpoch() !== epoch) throw error
    if (pending?.epoch !== epoch) {
      const result = checkOaSession(epoch).finally(() => {
        if (pending?.result === result) pending = undefined
      })
      pending = { epoch, result }
    }
    if (!await pending.result || epoch !== currentAuthEpoch()) throw error
    return read()
  }
}
