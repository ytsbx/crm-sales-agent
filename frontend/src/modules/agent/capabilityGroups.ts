import type { AgentToolRow } from '../../shared/api/agent'

// 只组织已获授权的操作，不改变模型工具、权限或业务规则。
const CAPABILITY_GROUPS = [
  { title: '客户与跟进', names: ['search_customers', 'get_customer_overview', 'get_contact', 'list_my_followup_customers', 'search_leads', 'create_followup', 'list_my_tasks', 'create_task'] },
  { title: '产品与报价', names: ['get_product', 'list_sku_options', 'search_skus', 'calculate_price', 'create_quote_draft', 'create_quote_version', 'compare_quote_versions', 'explain_quote_blocker'] },
  { title: '商机与审批', names: ['list_opportunities', 'get_opportunity_detail', 'update_opportunity_next_action', 'get_approval_progress', 'request_quote_approval'] },
  { title: '订单与交付', names: ['get_order', 'list_order_progress', 'explain_shipment_blocker', 'get_sample_progress', 'calculate_logistics'] },
  { title: '回款与评价', names: ['get_receivables_summary', 'get_satisfaction_summary'] },
  { title: '资料与案例', names: ['find_library_materials', 'find_sales_cases'] },
]

export function groupAgentTools(tools: readonly AgentToolRow[]) {
  const groups = CAPABILITY_GROUPS.map(({ names, ...group }) => ({
    ...group, tools: tools.filter((tool) => names.includes(tool.name)),
  })).filter((group) => group.tools.length > 0)
  const known = new Set(CAPABILITY_GROUPS.flatMap((group) => group.names))
  const remaining = tools.filter((tool) => !known.has(tool.name))
  if (remaining.length) groups.push({ title: '其他操作', tools: remaining })
  return groups
}
