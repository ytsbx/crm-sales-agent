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

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    {
      name: 'customer-survey-html',
      configureServer: serveCustomerSurvey,
      configurePreviewServer: serveCustomerSurvey,
    },
  ],
  build: {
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
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET ?? 'http://127.0.0.1:8008',
        changeOrigin: true,
      },
    },
  },
})
