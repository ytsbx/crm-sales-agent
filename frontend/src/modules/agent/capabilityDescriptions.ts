// 用户界面说明与模型工具规则分开维护，未知操作不回退到内部描述。
export const CAPABILITY_DESCRIPTIONS: Readonly<Record<string, string>> = {
  search_customers: '按名称查找客户，或查看自己负责的客户名单与数量。仅展示你有权查看的客户。',
  list_my_followup_customers: '查找自己名下按工作台规则需要跟进的客户。这是待跟进名单，不代表全部客户。',
  get_customer_overview: '集中查看客户基本资料、联系人，以及有权查看的商机、报价、订单和待回款情况。',
  list_opportunities: '查看商机清单，可按进行中、已成交或已失单筛选。',
  get_opportunity_detail: '查看指定商机的需求、最近报价、阶段变化和跟进记录。',
  list_my_tasks: '查看分配给你的待办任务。',
  list_sku_options: '查看可报价的产品规格、商品编码和起订量，方便选择要核价的商品。',
  calculate_price: '根据客户和采购数量核算成本、建议售价与利润率，并提示报价是否需要审批。',
  get_receivables_summary: '汇总有权查看的应收、已收、未收金额和逾期情况。',
  create_followup: '把已经发生的客户沟通或销售活动整理为跟进记录，确认内容后再保存。',
  create_task: '将后续要做的事情整理为待办任务，确认后再创建。',
  update_opportunity_next_action: '为指定商机更新下一步要做的事情，确认后再保存。',
  request_quote_approval: '将指定报价版本提交审批，执行前会请你确认，后续按系统审批流程处理。',
  search_leads: '按名称或关键词查找线索，可按待分配、已分配、跟进中、已转客户或无效筛选。',
  get_contact: '查看联系人的职位、电话、邮箱及是否为主要联系人，信息按你的权限展示。',
  get_product: '查看产品及其规格、包装信息、起订量和计量单位。',
  search_skus: '按产品名称、商品编码或规格查找商品。',
  calculate_logistics: '根据商品、数量和运输要求试算计费重量、运费与时效，供报价参考。',
  get_order: '查看指定订单的金额、明细、履约状态、应收和回款情况。',
  create_quote_draft: '从指定商机准备报价草稿。未指定商机时会先询问你；确认后才创建，不会自动发送或提交审批。',
  create_quote_version: '在已有报价上复制上一版明细，准备新的报价版本。确认后才创建，旧版本保留。',
  get_approval_progress: '查看指定审批或报价的审批进度，也可查询待你处理或由你提交的审批。未说清查询范围时会先询问。',
  compare_quote_versions: '比较同一报价的两个版本，列出价格、费用等变化。未指定版本时比较最近两个可见版本；结果较多时分批展示。',
  explain_quote_blocker: '查看报价发送、导出、作废或转销售订单受阻的原因。',
  explain_shipment_blocker: '查看订单与发货批次的记录，判断为什么没有登记发货入口。',
  list_order_progress: '查看订单清单、系统记录的状态与约定交期。约定交期不代表实际发货时间。',
  get_sample_progress: '查看打样进度和已登记的快递单号。不提供实时物流轨迹，未登记也不代表尚未寄出。',
  find_library_materials: '按标题关键词查找培训资料，并提供打开或下载入口。不根据标题推测文件内容。',
  find_sales_cases: '按关键词、行业或产品线查找销售案例，也可打开指定案例。只展示你有权查看的内容。',
  get_satisfaction_summary: '管理员可按月份查看客户评价份数、平均分和低分数量，并分批查看反馈。本页反馈不代表当月全部评价。',
}

export function capabilityDescription(name: string): string {
  return CAPABILITY_DESCRIPTIONS[name] ?? '此操作可由当前账号使用。请在对话中说明要处理的业务和具体要求。'
}
