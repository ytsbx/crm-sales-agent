import type { ReactNode } from 'react'
import { createBrowserRouter, Navigate, useLocation } from 'react-router-dom'

import AppLayout from './layout/AppLayout'
import RoutePermissionGuard from './RoutePermissionGuard'
import { lazyPage } from './lazyPage'
import { useAuthStore } from '../shared/store/auth'
import { loginUrl } from '../shared/safe-url'

// ---------------------------------------------------------------------------
// 页面按需加载（第九批 §9.11）
//
// 这里此前是 33 条**同步 import**，构建成一个 1.79 MB 的单文件：进登录页也要
// 先下载报价中心、洞察、知识库的全部代码。改成 `lazyPage` 之后，每个页面各自
// 成块（`app/lazyPage.tsx` 里统一带了加载态、失败重试与"发版后旧资源"的处理），
// 图表、Excel 等重依赖只跟着用到它们的页面走。
//
// 注意：同一个页面组件被多条路由复用（例：`OrderListPage` 同时服务
// `/orders` 与 `/receivables`），`lazyPage` 对同一个 loader 只会取一次块。
// ---------------------------------------------------------------------------
const CustomerSurveyPage = lazyPage(() => import('../modules/satisfaction/CustomerSurveyPage'))
const LoginPage = lazyPage(() => import('../modules/auth/LoginPage'))
const WorkbenchPage = lazyPage(() => import('../modules/workbench/WorkbenchPage'))
const CustomerListPage = lazyPage(() => import('../modules/customer/CustomerListPage'))
const CustomerDetailPage = lazyPage(() => import('../modules/customer/CustomerDetailPage'))
const DuplicateCasePage = lazyPage(() => import('../modules/customer/DuplicateCasePage'))
const LeadListPage = lazyPage(() => import('../modules/lead/LeadListPage'))
const OpportunityListPage = lazyPage(() => import('../modules/opportunity/OpportunityListPage'))
const OpportunityDetailPage = lazyPage(() => import('../modules/opportunity/OpportunityDetailPage'))
const QuoteListPage = lazyPage(() => import('../modules/quote/QuoteListPage'))
const QuoteDetailPage = lazyPage(() => import('../modules/quote/QuoteDetailPage'))
const ApprovalPage = lazyPage(() => import('../modules/approval/ApprovalPage'))
const OrderListPage = lazyPage(() => import('../modules/order/OrderListPage'))
const OrderCenterPage = lazyPage(() => import('../modules/order/OrderCenterPage'))
const JstOrderDetailPage = lazyPage(() => import('../modules/order/JstOrderDetailPage'))
const OrderDetailPage = lazyPage(() => import('../modules/order/OrderDetailPage'))
const OrderDraftsPage = lazyPage(() => import('../modules/order/OrderDraftsPage'))
const KnowledgePage = lazyPage(() => import('../modules/knowledge/KnowledgePage'))
const DocumentsPage = lazyPage(() => import('../modules/contract/DocumentsPage'))
// 生成合同（2026-12-06）：填完存草稿再导出 Word，和台账页分开，免得一页塞两件事
const ContractBuilderPage = lazyPage(() => import('../modules/contract/ContractBuilderPage'))
const LibraryPage = lazyPage(() => import('../modules/library/LibraryPage'))
const CasesPage = lazyPage(() => import('../modules/cases/CasesPage'))
const ProductInsightsPage = lazyPage(() => import('../modules/product/ProductInsightsPage'))
const WeComPage = lazyPage(() => import('../modules/wecom/WeComPage'))
const ProductInventoryPage = lazyPage(() => import('../modules/product/ProductInventoryPage'))
const ProductListPage = lazyPage(() => import('../modules/product/ProductListPage'))
const ProductDetailPage = lazyPage(() => import('../modules/product/ProductDetailPage'))
const ProductBundleDetailPage = lazyPage(() => import('../modules/product/ProductBundleDetailPage'))
const RecycleBinPage = lazyPage(() => import('../modules/recycle/RecycleBinPage'))
const PoolRecyclePage = lazyPage(() => import('../modules/recycle/PoolRecyclePage'))
const PriceCenterPage = lazyPage(() => import('../modules/pricing/PriceCenterPage'))
const PricingPage = lazyPage(() => import('../modules/pricing/PricingPage'))
const LogisticsPage = lazyPage(() => import('../modules/logistics/LogisticsPage'))
const SampleListPage = lazyPage(() => import('../modules/sample/SampleListPage'))
const TaskListPage = lazyPage(() => import('../modules/task/TaskListPage'))
const AnalyticsPage = lazyPage(() => import('../modules/analytics/AnalyticsPage'))
const AgentPage = lazyPage(() => import('../modules/agent/AgentPage'))
const SettingsPage = lazyPage(() => import('../modules/settings/SettingsPage'))

function RequireAuth({ children }: { children: ReactNode }) {
  const token = useAuthStore((state) => state.token)
  const { pathname, search, hash } = useLocation()
  if (!token) {
    return <Navigate to={loginUrl(pathname + search + hash)} replace />
  }
  return <>{children}</>
}

export const router = createBrowserRouter([
  { path: '/customer-survey/:token', element: <CustomerSurveyPage /> },
  { path: '/login', element: <LoginPage /> },
  {
    path: '/',
    element: (
      <RequireAuth>
        <AppLayout />
      </RequireAuth>
    ),
    children: [
      {
        // 权限守卫套在所有子路由外面（主人 2026-10-12 拍板：入口留着、点进来说原因）。
        // 为什么是 pathless layout 而不是逐个包：逐个包迟早漏一个，
        // 而漏掉的那个页面会渲染出来、接口全 403、用户只看到"系统坏了"。
        //
        // 守卫必须放在**路由树里**（不能用 `window.location` 判），
        // 所以它是 element 而不是在 AppLayout 里判 —— AppLayout 里没有
        // 与路由同步的 location。
        element: <RoutePermissionGuard />,
        children: [
      { index: true, element: <Navigate to="/workbench" replace /> },
      { path: 'workbench', element: <WorkbenchPage /> },
      { path: 'customers', element: <CustomerListPage /> },
      { path: 'duplicate-cases', element: <DuplicateCasePage /> },
      { path: 'customers/:id', element: <CustomerDetailPage /> },
      {
        path: 'leads',
        element: <LeadListPage />,
      },
      {
        path: 'opportunities',
        element: <OpportunityListPage />,
      },
      { path: 'opportunities/:id', element: <OpportunityDetailPage /> },
      {
        path: 'quotes',
        element: <QuoteListPage />,
      },
      { path: 'quotes/:id', element: <QuoteDetailPage /> },
      { path: 'approvals', element: <ApprovalPage /> },
      {
        path: 'orders',
        element: <OrderCenterPage />,
      },
      // 2026-12-11 主人：聚水潭订单号点进来是独立详情页，出库批次一次看全
      { path: 'orders/jst/:orderId', element: <JstOrderDetailPage /> },
      { path: 'orders/:id', element: <OrderDetailPage /> },
      { path: 'shipments', element: <Navigate to="/orders" replace /> },
      { path: 'shipment-board', element: <Navigate to="/orders?section=performance" replace /> },
      { path: 'order-drafts', element: <OrderDraftsPage /> },
      { path: 'order-drafts/:id', element: <OrderDraftsPage /> },
      { path: 'receivables', element: <OrderListPage initialTab="receivables" /> },
      { path: 'inquiries', element: <KnowledgePage /> },
      { path: 'documents', element: <DocumentsPage /> },
      { path: 'documents/generate', element: <ContractBuilderPage /> },
      { path: 'library', element: <LibraryPage /> },
      { path: 'cases', element: <CasesPage /> },
      { path: 'insights', element: <ProductInsightsPage /> },
      {
        path: 'wecom',
        element: <WeComPage />,
      },
      {
        path: 'products',
        element: <ProductListPage />,
      },
      { path: 'product-inventory', element: <ProductInventoryPage /> },
      // 套装详情独立成页，路径放在 products/:id 前面，避免被产品详情吞掉。
      { path: 'products/bundles/:id', element: <ProductBundleDetailPage /> },
      { path: 'products/:id', element: <ProductDetailPage /> },
      { path: 'recycle-bin', element: <RecycleBinPage /> },
      { path: 'pool-recycle', element: <PoolRecyclePage /> },
      {
        path: 'prices',
        element: <PriceCenterPage />,
      },
      { path: 'pricing', element: <PricingPage /> },
      { path: 'logistics', element: <LogisticsPage /> },
      { path: 'samples', element: <SampleListPage /> },
      // 深链：点样品编号 / 从案例证据跳进来时直接打开该条详情
      { path: 'samples/:id', element: <SampleListPage /> },
      {
        path: 'tasks',
        element: <TaskListPage />,
      },
      {
        path: 'analytics',
        element: <AnalyticsPage />,
      },
      {
        path: 'agent',
        element: <AgentPage />,
      },
      {
        path: 'settings',
        element: <SettingsPage />,
      },
        ],
      },
    ],
  },
  { path: '*', element: <Navigate to="/workbench" replace /> },
])
