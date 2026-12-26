/** 与后端约定的通用类型。 */

/** Semi Tag 可用的颜色取值（收敛成一个联合类型，避免各处写成任意 string）。 */
export type TagTone =
  | 'amber'
  | 'blue'
  | 'cyan'
  | 'green'
  | 'grey'
  | 'indigo'
  | 'lime'
  | 'orange'
  | 'pink'
  | 'purple'
  | 'red'
  | 'teal'
  | 'violet'
  | 'yellow'

export interface Envelope<T> {
  code: number
  message: string
  data: T
}

export interface PageResult<T> {
  items: T[]
  page: number
  page_size: number
  total: number
}

export interface LoginResult {
  access_token: string
  token_type: string
  user: { id: number; name: string; username: string }
}

export interface CurrentUser {
  oa_embedded?: boolean
  identity_platform_bindings_enabled?: boolean
  initial_password_pending?: boolean
  can_view_initial_password?: boolean
  id: number
  name: string
  username: string
  department?: string | null
  roles: string[]
  data_scope: string
  permissions?: string[]
}

export interface Product {
  display_name?: string
  sku_summary?: string
  can_add_style_photo?: boolean
  can_add_crm_cover?: boolean
  preview_url?: string | null
  preview_sku_id?: number
  preview_origin?: string
  has_crm_cover?: boolean
  jst_style_code?: string | null
  product_category_code?: string | null
  style_category_code?: string | null
  source_image_url?: string | null
  jst_style_image_url?: string | null
  /** 字段级人工维护标记；聚水潭同步只跳过这里列出的字段。 */
  manual_fields?: { packaging_reference?: { standard_kg: number; sheet: string; row: number }; fields?: Record<string, { by?: number | null; at?: string }> } | null
  id: number
  name: string
  /** CRM 款式简称。 */
  short_name?: string | null
  remark?: string | null
  description?: string | null
  knowledge?: string | null
  /** 归属部门（产品信息卡）。 */
  department_id?: number | null
  status: string
  sku_count: number
  created_at: string
  updated_at: string
}

export interface Sku {
  packing_held?: string[]
  packing_warnings?: string[]
  packing_impact?: {code:string;name:string;bundle:boolean}[] | null
  computed_net?: boolean
  packing_sources?: Record<string,string>
  packing_choices?: number[][]
  crm_code?: string | null
  reference_images?: string[]
  jst_remark?: string | null
  jst_enabled?: number | null
  bulk_length?: number | null
  bulk_width?: number | null
  bulk_height?: number | null
  bulk_gross_weight?: number | null
  express_length?: number | null
  express_width?: number | null
  express_height?: number | null
  express_gross_weight?: number | null

  jst_bundle_code?: string | null
  jst_id?: string | null
  source_image_url?: string | null
  /** 字段级人工维护标记；聚水潭同步只跳过这里列出的字段。 */
  manual_fields?: { packing_parent?: number; packaging_reference?: { standard_kg: number; sheet: string; row: number }; fields?: Record<string, { by?: number | null; at?: string }> } | null
  outer_carton_code?: string | null
  unit_package_volume?: number | null
  carton_length?: number | null
  carton_width?: number | null
  carton_height?: number | null
  carton_weight?: number | null
  cost_status?: { state: string; label: string }
  id: number
  product_id: number
  product_name?: string | null
  sku_code: string
  name?: string | null
  specification?: string | null
  color?: string | null
  material?: string | null
  length?: number | null
  width?: number | null
  height?: number | null
  weight?: number | null
  carton_qty?: number | null
  carton_volume?: number | null
  moq?: number | null
  package_type?: string | null
  unit?: string | null
  /** ==== 产品信息卡 · 销售版 ==== */
  unit_gross_weight?: number | null
  unit_net_weight?: number | null
  material_attributes?: Record<string, number> | null
  standard_package?: string | null
  lead_time_days?: number | null
  /** 单件成本（内部）：没有 price:manage 权限时后端返回 null，用 unit_cost_visible 区分「没填」与「无权限」。 */
  unit_cost?: number | null
  unit_cost_visible?: boolean
  selling_point_1?: string | null
  selling_point_2?: string | null
  selling_point_3?: string | null
  usage_scenario?: string | null
  competitor_diff?: string | null
  reviewer?: string | null
  status: string
  created_at: string
}

export interface SkuWarehouseStock {
  warehouse_failed?: boolean
  remaining_qty?: string | null
  name: string
  qty: string | null
  order_lock: string | null
  pick_lock: string | null
  source_modified_at: string | null
  synced_at: string | null
  sync_status: string
}

export interface SkuWithWarehouses extends Sku {
  warehouses: Record<string, SkuWarehouseStock>
}

/** 产品中心首页：一行一个 SKU，带产品级字段、价格与两仓库存。 */
export interface SkuOverview extends Sku {
  has_crm_cover?: boolean
  main_image_url?: string | null
  main_image_code?: string | null
  known_remaining_qty?: string | null
  product_sku_count: number
  issues?: string[]
  product_display_name?: string | null
  product_sku_summary?: string
  jst_style_code?: string | null
  product_category_code?: string | null
  style_category_code?: string | null
  product_image_url?: string | null
  display_photo_id?: number | null
  real_photo_id?: number | null
  sku_type: 'single' | 'bundle'
  factory_cost?: number | null
  sale_price?: number | null
  price_visible?: boolean
  warehouses?: Record<string, SkuWarehouseStock>
}

export interface Customer {
  channels?: { ordinary: boolean; distribution: boolean }
  id: number
  name: string
  /**
   * 展示名（2026-12-04）：企微客户优先显示「我自己填的备注名」，
   * 我没填备注时与 `name`（企微昵称）相同。只影响显示，
   * 编辑、查重、搜索仍用 `name`。
   */
  display_name?: string | null
  /** 我名下有多少个客户用了同一个展示名（>1 时列表提示「重名」） */
  display_name_duplicate_count?: number
  short_name?: string | null
  customer_type?: string | null
  country?: string | null
  region?: string | null
  address?: string | null
  domain?: string | null
  tax_no?: string | null
  /** 法定代表人（2026-12-07）：开票资料与合同甲方段用 */
  freight_terms?: string | null
  legal_person?: string | null
  /** 个人客户本人的联系方式；企业客户为 null，联系方式看联系人 */
  phone?: string | null
  wechat?: string | null
  /** 阿里旺旺名称（2026-12-08）：阿里店铺客户的联系入口 */
  wangwang?: string | null
  email?: string | null
  source?: string | null
  /** 阿里巴巴店铺名称（2026-12-08）：来源为“阿里巴巴店铺”时记录 */
  alibaba_shop?: string | null
  level?: string | null
  status: string
  pool_status: string
  /** 有效跟进人（客户没有默认负责人，见 2026-11-27） */
  followers?: {
    user_id: number
    name: string
    source: string
    created_at: string
  }[]
  follower_count?: number
  contact_count: number
  /** 领导六阶段（自动推导：了解/报价/打样/首单/返单/稳定复购） */
  stage?: string | null
  stage_label?: string | null
  /** 合作历史与最近 12 个月采购项目分开统计，取消订单不计入。 */
  historical_order_count?: number
  recent_order_count?: number
  /** 当前仍开放的商机数量，不混入客户合作阶段。 */
  current_opportunity_count?: number
  /** active / watch / stale / unknown，由跟进和业务进展的最新时间共同判断。 */
  activity_status?: string
  /** 客户标签（PRD §6.1 列表要展示标签） */
  tags?: { id: number; name: string; type: string; status: string }[]
  remark?: string | null
  last_followup_at?: string | null
  /**
   * 历史导入时没有提供联系日期 → 标记"上次联系时间未知"。
   * 它和"只是还没跟进"不同：前者是历史资料缺口，后者是新客户的正常起点。
   * 企业微信导入只是同步联系人，没有历史日期可补；列表行内只显示来源，不逐行显示「未跟进」。
   */
  last_contact_unknown?: boolean
  /** 最近业务进展（报价/打样/下单/回款刷新）——与"最近跟进"分开看，§2.3 */
  last_progress_at?: string | null
  /** 约定的下次跟进时间（派生自未完成的跟进任务）——三时钟的第三个 */
  next_followup_at?: string | null
  created_at: string
  updated_at: string
}

export interface Contact {
  id: number
  customer_id?: number | null
  name: string
  title?: string | null
  department?: string | null
  mobile?: string | null
  email?: string | null
  wechat?: string | null
  /** 阿里旺旺名称（2026-12-08）：与微信/手机一样受联系方式脱敏保护 */
  wangwang?: string | null
  /** 阿里巴巴店铺账号（2026-12-08）：与微信/旺旺并列的联系渠道 */
  alibaba?: string | null
  is_primary: boolean
  remark?: string | null
  created_at: string
  /**
   * 后端对**联系方式**做了脱敏（第八批 8.2）：`mobile / phone / email / wechat / wangwang`
   * 里带星号，说明当前账号没有"看完整号码"的权限。
   *
   * 界面必须据此**锁住那几个输入框**：不然"打开编辑框 → 只改职位 → 保存"
   * 会把星号写回库里，真实号码就永久丢了（后端也会拒，但那属于兜底，不该走到）。
   */
  contact_masked?: boolean
  /**
   * 当前账号能看到的企微备注：自己的备注始终可见；别人的备注只有
   * 对方在 CRM 里勾了「共享」才返回。姓名仍是企微昵称，备注不参与改名。
   */
  wecom_remarks?: ContactWecomRemark[]
  /** 这个联系人是否已绑定企微外部联系人：没绑定时不给「刷新企微」入口 */
  wecom_bound?: boolean
}

export interface ContactWecomRemark {
  wecom_userid: string
  owner_name?: string | null
  remark: string
  /** 员工在企微填的「描述」 */
  description?: string | null
  /** 员工在企微填的「备注手机号」——同时会被同步补进联系人「手机」（空才补） */
  remark_mobile?: string | null
  /** 员工在企微填的「备注企业」 */
  remark_corp_name?: string | null
  mine: boolean
  shared: boolean
}
