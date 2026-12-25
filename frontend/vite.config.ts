import react from '@vitejs/plugin-react'
import { defineConfig, type ViteDevServer } from 'vite'

function serveCustomerSurvey({ middlewares }: Pick<ViteDevServer, 'middlewares'>) {
  middlewares.use((request, _response, next) => {
    if (request.url?.startsWith('/customer-survey/')) {
      request.url = '/customer-survey.html'
    }
    next()
  })
}

/**
 * 生产构建里把主样式表改成非阻塞加载。
 *
 * 页面原来的白屏：1 MB 的主 CSS 是渲染阻塞资源，浏览器在它下载完之前连
 * `#crm-boot` 里的纯 HTML 提示都不会画。这里用 preload-as-style 方式先并行
 * 拉取、不阻塞首屏绘制；index.html 自带的加载屏先出现，main.tsx 确认样式
 * 就绪且 React 首屏已挂载后再移除加载屏。
 * 只处理带 `crm-boot` 的主入口，问卷独立入口保持原样。
 */
function deferMainStyles() {
  return {
    name: 'crm-defer-main-styles',
    apply: 'build' as const,
    transformIndexHtml: {
      order: 'post' as const,
      handler(html: string) {
        if (!html.includes('id="crm-boot"')) return html
        return html.replace(/<link\b([^>]*\brel="stylesheet"[^>]*)>/g, (match, attrs: string) => {
          const href = attrs.match(/\bhref="([^"]+)"/)?.[1]
          if (!href) return match
          const crossorigin = /\bcrossorigin\b/.test(attrs) ? ' crossorigin' : ''
          return (
            `<link rel="preload" as="style"${crossorigin} href="${href}" data-crm-defer-style ` +
            'onload="this.onload=null;this.rel=\'stylesheet\';this.dataset.ready=\'1\'">\n' +
            `    <noscript><link rel="stylesheet"${crossorigin} href="${href}"></noscript>`
          )
        })
      },
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    {
      name: 'customer-survey-html',
      configureServer: serveCustomerSurvey,
      configurePreviewServer: serveCustomerSurvey,
    },
    deferMainStyles(),
  ],
  build: {
    // 微信/部分安卓内嵌 WebView 不认 `@media (width<=680px)` 这种新范围语法；
    // 指到 Chrome 87 让 Lightning CSS 降级成 `max-width`，移动端断点才会生效。
    cssTarget: 'chrome87',
    rolldownOptions: { input: ['index.html', 'customer-survey.html'] },
  },
  server: {
    // 开发使用 5274；5173 留给生产静态构建。
    host: true,
    allowedHosts: true,
    port: 5274,
    strictPort: true,
    proxy: {
      // 开发期把 /api 代理到后端，避免跨域配置
      '^/(api/|integration/v1/tasks/)': {
        target: process.env.VITE_API_PROXY_TARGET ?? 'http://127.0.0.1:8008',
        changeOrigin: true,
      },
    },
  },
})
