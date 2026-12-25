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

import { router } from './app/router'
import { installToastGuard } from './shared/toast-guard'
import { queryClient } from './shared/query-client'
import { loginReturnPath } from "./shared/safe-url"
import { api, ApiError } from './shared/api/client'
import { oaExchange } from './shared/api/auth'
import { useAuthStore } from './shared/store/auth'

// 提示条兜底闸：必须在任何页面渲染前装好，否则首批提示可能还是空白的
installToastGuard()

/** OA 软件内嵌打开时，URL 片段带一次性票据；先用它换登录凭证，再把票据从地址栏去掉。 */
async function consumeOaTicket() {
  const params = new URLSearchParams(window.location.search)
  if (window.location.pathname === '/sso/callback') {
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
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <QueryClientProvider client={queryClient}>
        <ConfigProvider locale={zh_CN}>
          <RouterProvider router={router} />
          {!publicPage && <UploadDock openQuote={id => void router.navigate(`/quotes/${id}`)} />}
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
