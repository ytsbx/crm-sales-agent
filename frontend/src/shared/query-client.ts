import { QueryClient } from '@tanstack/react-query'

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: 1, refetchOnWindowFocus: false },
  },
})

// 仅复用相同查询条件的列表，主动刷新和写入后的失效通知不受限制
for (const key of [
  'customers', 'customer-stage-distribution', 'quotes', 'leads', 'samples',
  'products', 'dashboard-team', 'dashboard-activities',
]) {
  queryClient.setQueryDefaults([key], { staleTime: 60_000 })
}

// 短时间切换页签复用同一账号和筛选条件的结果，写入仍主动失效。
// 商品选项只有名称、图片和规格等目录资料，核价、库存和订单提交仍按各自接口校验。
for (const key of ['sales-planning', 'sales-plans', 'purchase-signals', 'sku-overview', 'skus-for-pricing']) {
  queryClient.setQueryDefaults([key], { staleTime: 15_000 })
}

for (const key of [
  'jst-orders', 'jst-distributors', 'dashboard-trend', 'an-quotes',
  'an-customers', 'an-leads', 'an-pricing', 'analysis-board',
]) {
  queryClient.setQueryDefaults([key], { staleTime: 180_000 })
}
queryClient.setQueryDefaults(['dictionaries'], { staleTime: 300_000 })
