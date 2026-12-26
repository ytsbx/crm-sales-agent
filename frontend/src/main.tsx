import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import { ConfigProvider, Toast } from '@douyinfe/semi-ui'
import zh_CN from '@douyinfe/semi-ui/lib/es/locale/source/zh_CN'
import { UploadDock } from './shared/components/UploadProgress'
import { RouterProvider } from 'react-router-dom'

// React 19 需要先引入 Semi 适配器，再使用任何 Semi 组件
import '@douyinfe/semi-ui/react19-adapter'
// 注意：Semi 的 package.json exports 没有导出 dist 目录，
// 用裸包名引 CSS 会被 Vite 拒绝，所以这里直接指到 node_modules 里的文件。
import '../node_modules/@douyinfe/semi-ui/dist/css/semi.min.css'
// 全站统一中文字体：思源黑体可变字重（本地打包，不依赖外网 CDN）
import '@fontsource-variable/noto-sans-sc/index.css'
// 旧页面/模块样式：仍在逐模块清理
import './index.css'
// 新的设计系统（纯白简洁的 Semi Design 视觉）
// 必须排在 index.css 之后：同优先级下后加载的新样式才能压住旧全局规则
import './styles/tokens.css'
import './styles/base.css'
import './styles/semi-overrides.css'
import './styles/layout.css'
import './styles/shared.css'
import './styles/modal.css'
import './styles/modules-unify.css'
import './shared/styles/motion.css'
import './shared/styles/select-focus-guard.css'

import { BootReady } from './app/BootReady'
import { router } from './app/router'
import { installToastGuard } from './shared/toast-guard'
import { queryClient } from './shared/query-client'
import { loginReturnPath } from "./shared/safe-url"
import { api, ApiError } from './shared/api/client'
import { oaExchange } from './shared/api/auth'
import { useAuthStore } from './shared/store/auth'

// 提示条兜底闸：必须在任何页面渲染前装好，否则首批提示可能还是空白的
installToastGuard()

/**
 * index.html 里的主样式表在生产构建中被改成非阻塞预加载，这里等它们真正就绪。
 * 任何一项加载失败都返回 false：加载屏继续盖在上面并提示刷新，不让无样式的页面露出。
 */
function waitForDeferredStyles(): Promise<boolean> {
  const links = Array.from(document.querySelectorAll<HTMLLinkElement>('link[data-crm-defer-style]'))
  if (!links.length) return Promise.resolve(true)
  return Promise.all(links.map((link) => new Promise<boolean>((resolve) => {
    if (link.dataset.ready === '1' || link.sheet) {
      resolve(true)
      return
    }
    link.addEventListener('load', () => resolve(true), { once: true })
    link.addEventListener('error', () => resolve(false), { once: true })
  }))).then((results) => results.every(Boolean))
}

/** 首屏骨架已挂载且主样式就绪，淡出 index.html 的启动加载屏。 */
function dismissBootScreen() {
  const boot = document.getElementById('crm-boot')
  if (!boot || boot.style.opacity === '0') return
  boot.style.opacity = '0'
  boot.style.pointerEvents = 'none'
  window.setTimeout(() => boot.remove(), 180)
}

/** 主样式加载失败时保留加载屏，给出明确原因和可点击的“刷新重试”。 */
function failBootScreen() {
  const boot = document.getElementById('crm-boot')
  if (!boot) return
  boot.classList.add('is-slow')
  const text = document.getElementById('crm-boot-text')
  if (text) text.textContent = '页面资源加载失败，请刷新重试'
}

const APPROVAL_STATE_PREFIX = 'ar_'

/** /sso/callback 同时承接 OA 登录和审批授权；审批授权标签页直接渲染轻量结果页。 */
function renderApprovalStatus(title: string, detail: string) {
  document.title = `${title} · 天初CRM`
  const root = document.getElementById('root')
  if (!root) return
  root.replaceChildren()
  const box = document.createElement('main')
  box.style.cssText = 'min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:#fff;color:#1d2129;font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei",sans-serif'
  const card = document.createElement('div')
  card.style.cssText = 'width:100%;max-width:420px;text-align:center'
  const heading = document.createElement('h2')
  heading.style.cssText = 'margin:0 0 10px;font-size:20px;font-weight:600'
  heading.textContent = title
  const text = document.createElement('p')
  text.style.cssText = 'margin:0;color:#4e5969;font-size:14px;line-height:1.7'
  text.textContent = detail
  const close = document.createElement('button')
  close.type = 'button'
  close.textContent = '关闭此页'
  close.style.cssText = 'margin-top:20px;padding:7px 18px;border:1px solid #d9dce2;border-radius:6px;background:#fff;color:#1d2129;font:inherit;font-size:14px;cursor:pointer'
  close.onclick = () => window.close()
  card.append(heading, text, close)
  box.append(card)
  root.append(box)
  dismissBootScreen()
}

async function finishApprovalCallback(params: URLSearchParams) {
  const state = params.get('state') ?? ''
  const single = (key: string) => params.getAll(key).length <= 1
  const body: Record<string, string> = { state }
  if (params.has('error') || !state || params.getAll('state').length !== 1 || !single('code') || !single('iss')) {
    body.error = params.get('error') || 'authorization_failed'
  } else if (!params.get('code')) {
    body.error = 'authorization_failed'
  } else {
    body.code = params.get('code')!
    if (params.get('iss')) body.iss = params.get('iss')!
  }
  window.history.replaceState({}, '', '/sso/callback')
  const embedded = window.parent !== window
  const notifyParent = (authorized: boolean) => {
    window.parent.postMessage({ type: 'crm-approval-read', state, authorized }, window.location.origin)
  }
  if (!embedded) renderApprovalStatus('正在完成 OA 授权', '请稍候，完成后会自动返回 CRM')
  try {
    const response = await fetch('/api/v1/oa/approval-read/exchange', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    let envelope: { code?: number; message?: string; data?: { authorized?: boolean } } | null = null
    try {
      envelope = await response.json()
    } catch {
      envelope = null
    }
    if (!response.ok || envelope?.code !== 0 || envelope.data?.authorized !== true) {
      throw new Error(envelope?.message || 'OA 授权未完成，请返回 CRM 重试')
    }
    if (embedded) return notifyParent(true)
    renderApprovalStatus('授权成功', '请返回 CRM 查看审批意见和报价评论')
    if (typeof BroadcastChannel !== 'undefined') {
      const channel = new BroadcastChannel('crm-approval-read')
      channel.postMessage('authorized')
      channel.close()
    }
    window.setTimeout(() => window.close(), 300)
  } catch (error) {
    if (embedded) return notifyParent(false)
    renderApprovalStatus('授权未完成', error instanceof Error ? error.message : 'OA 授权未完成，请返回 CRM 重试')
  }
}

/** OA 软件内嵌打开时，URL 片段带一次性票据；先用它换登录凭证，再把票据从地址栏去掉。 */
async function consumeOaTicket() {
  const params = new URLSearchParams(window.location.search)
  if (window.location.pathname === '/sso/callback') {
    if ((params.get('state') ?? '').startsWith(APPROVAL_STATE_PREFIX)) {
      await finishApprovalCallback(params)
      return
    }
    window.history.replaceState({}, '', '/login')
    const state = params.get('state')
    if (!state || params.getAll('state').length !== 1) {
      sessionStorage.setItem('crm-oa-sso-error', 'OA 登录未完成，请重新选择登录方式')
      window.location.replace('/login?oa_error=1')
      return
    }
    // OA 拒绝或参数异常也要让后端核销本次请求，不能拿错误回调中的 code 换码。
    const code = params.get('code')
    const invalid = !code || params.has('error') || params.size !== new Set(params.keys()).size
    try {
      const result = await api.post<{ access_token: string; next: string }>('/auth/oidc/exchange',
        invalid ? { state, error: 'login_incomplete' } : { state, code })
      useAuthStore.getState().clear()
      useAuthStore.getState().setAuth(result.access_token, null)
      window.location.replace(loginReturnPath(result.next))
    } catch (error) {
      sessionStorage.setItem('crm-oa-sso-error', invalid ? 'OA 登录未完成，请重新选择登录方式'
        : error instanceof ApiError && error.status === 503
        ? 'OA 暂时无法核验登录，请稍后重试'
        : 'OA 登录失败，请确认账号已绑定并重新登录')
      window.location.replace('/login?oa_error=1')
    }
    return
  }
  const hashParams = new URLSearchParams(window.location.hash.replace(/^#/, ''))
  const ticket = params.get('oa_ticket') ?? hashParams.get('oa_ticket')
  if (!ticket) return
  params.delete('oa_ticket')
  hashParams.delete('oa_ticket')
  const query = params.toString()
  const hash = hashParams.toString()
  window.history.replaceState(
    {},
    '',
    `${window.location.pathname}${query ? `?${query}` : ''}${hash ? '#' + hash : ''}`,
  )
  useAuthStore.getState().clear()
  try {
    const result = await oaExchange(ticket)
    useAuthStore.getState().setAuth(result.access_token, null)
  } catch (error) {
    sessionStorage.setItem(
      'crm-oa-sso-error',
      error instanceof ApiError ? error.message : '天初 OA 登录失败，请重新打开',
    )
    window.history.replaceState({}, '', '/login?oa_error=1')
  }
}

const publicPage = window.location.pathname.startsWith('/customer-survey/') || window.location.pathname.startsWith('/share/material/')
if (publicPage) {
  const policy = document.createElement('meta')
  policy.name = 'referrer'
  policy.content = 'no-referrer'
  document.head.append(policy)
} else {
  document.title = '天初CRM · 企业协同工作平台'
  document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.setAttribute('href', '/tianchu-logo.svg?v=tc1')
}

const isOidcCallback = window.location.pathname === '/sso/callback'
void (publicPage ? Promise.resolve() : consumeOaTicket()).finally(() => {
  if (isOidcCallback) return
  // 先等主样式表就绪再挂载 React：避免 Semi 表格/弹层在无样式状态下做一次
  // 错误的尺寸测量；这段时间 index.html 的启动加载屏一直盖在最上层。
  void waitForDeferredStyles().then((ready) => {
    if (!ready) {
      failBootScreen()
      return
    }
    createRoot(document.getElementById('root')!).render(
      <StrictMode>
        <QueryClientProvider client={queryClient}>
          <ConfigProvider locale={zh_CN}>
            <RouterProvider router={router} />
            {!publicPage && <UploadDock openQuote={id => void router.navigate(`/quotes/${id}`)} />}
            <BootReady onReady={dismissBootScreen} />
          </ConfigProvider>
        </QueryClientProvider>
      </StrictMode>,
    )
    window.setTimeout(() => {
      const message = sessionStorage.getItem('crm-oa-sso-error')
      if (message) {
        sessionStorage.removeItem('crm-oa-sso-error')
        Toast.error(message)
      }
    }, 200)
  })
})
