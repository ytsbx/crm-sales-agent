import { api } from './client'
import type { PageResult } from '../types'

/** 出货台账（2026-12-09 一期）：只抄业务单，平台零售不进 CRM。 */
export interface ShipmentItem {
  id: number
  ioi_id: number
  sku_id?: string | null
  name?: string | null
  qty?: string | null
  sale_price?: string | null
  sale_amount?: string | null
  /** 这张单当时聚水潭给的基础售价快照，不是成本 */
  base_price?: string | null
  line_ok?: boolean | null
  /** 原始单价：没改过就是当前价；改过则取最早一条改价记录的改前价 */
  original_price?: string | null
  /** CRM 当前报价（按 SKU 编码取建议零售价），查不到为空、不判对错 */
  reference_price?: string | null
  price_changes?: {
    old_price: string | null
    new_price: string
    reason: string
    changed_by: string
    changed_at: string | null
  }[]
}

export interface Shipment {
  original_order_id?: number
  id: number
  io_id: number
  o_id?: number | null
  so_id?: string | null
  crm_order_id?: number | null
  crm_order_no?: string | null
  shop_id: string
  shop_name?: string | null
  io_date?: string | null
  source_created_at?: string | null
  status: string
  order_type?: string | null
  drp_co_id_from?: string | null
  /** 分销商名字：只有聚水潭订单上有，出库单本身只有一个编号（2026-12-10） */
  distributor_name?: string | null
  labels?: string | null
  buyer_id?: string | null
  shop_buyer_id?: string | null
  receiver_name?: string | null
  pay_amount?: string | null
  buyer_paid_amount?: string | null
  freight?: string | null
  free_amount?: string | null
  amount_status: 'verified' | 'pending' | 'anomaly' | 'no_price'
  amount_issues?: string[] | null
  sales_staff_name?: string | null
  sales_owner_id?: number | null
  sales_name?: string | null
  customer_id?: number | null
  customer_name?: string | null
  attribution_status: 'auto' | 'claimed' | 'unattributed'
  attribution_basis?: string | null
  claimed_at?: string | null
  creator_name?: string | null
  items?: ShipmentItem[]
  /** 明细货值（sum 明细金额）＝榜上计入的金额；源单整单无价时为 null */
  goods_amount?: string | null
  /** 明细摘要「白色T恤×2、黑裤×1 等5项」，列表一格看得下 */
  items_brief?: string | null
  items_count?: number
  /** 整单件数合计 */
  qty_total?: string | null
}

export interface ShipmentQuery {
  date_from?: string
  date_to?: string
  status?: string
  amount_status?: string
  attribution?: string
  customer_id?: number
  jst_o_id?: string
  sales_owner_id?: number
  /** 只看没有业务员的单（榜的「未归属」桶口径） */
  owner_none?: boolean
  /** 2026-12-11：聚水潭写了名字、CRM 没账号的「名字桶」，按 trim 后的原文精确过滤 */
  sales_staff_name?: string
  /** 只看聚水潭名字也为空的单（未归属桶的新口径） */
  staff_blank?: boolean
  /** true=只看供销单；false=排除供销单。业绩榜个人口径排除供销，看单要与榜一致 */
  supply_only?: boolean
  shop_id?: string
  order_type?: string
  keyword?: string
  exclude_voided?: boolean
  page?: number
  page_size?: number
}

export interface BuyerLink {
  id: number
  shop_id: string
  buyer_id: string
  buyer_name?: string | null
  customer_id: number
  confirmed_by?: number | null
  confirmed_at?: string | null
}

export interface DrpLink {
  id: number
  drp_co_id: string
  drp_name?: string | null
  customer_id: number
  confirmed_by?: number | null
  confirmed_at?: string | null
}

/** 台账分页结果：比通用分页多一个「当前筛选条件下的货值合计」。
    客户档案「出货」页签要显示"这客户一共发了多少钱"，不能拿当前页 20 张相加。 */
export interface ShipmentPage extends PageResult<Shipment> {
  goods_amount_total?: string
}

export function listShipments(query: ShipmentQuery) {
  return api.get<ShipmentPage>('/shipments', query)
}

/** 筛选行选项源：店铺/单据类型去重＋张数。 */
export interface ShipmentFacets {
  shops: { shop_id: string; shop_name: string | null; count: number }[]
  order_types: { value: string; count: number }[]
}
export function shipmentFacets() {
  return api.get<ShipmentFacets>('/shipments/facets')
}

/** 按当前筛选导出 CSV（后端带 BOM，Excel 直接开）。 */
export function exportShipments(query: ShipmentQuery) {
  const qs = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '') qs.set(k, String(v))
  }
  return api.download(`/shipments/export?${qs.toString()}`, '出货明细.csv')
}

export function getShipment(id: number) {
  return api.get<Shipment>(`/shipments/${id}`)
}

export function claimShipment(id: number, payload: {
  customer_id: number
  sales_owner_id?: number | null
  preserve_sales_owner?: boolean
  /** 同买家历史单回填范围：不传=全量；[]=不回填；[id...]=只回填勾中的（2026-12-11） */
  backfill_ids?: number[] | null
}) {
  return api.post<{ shipment: Shipment; backfilled: number }>(`/shipments/${id}/claim`, payload)
}

/** 人工改单价：原因必填，改前改后与改动人全程留痕，绝不静默覆盖。 */
export function changeShipmentItemPrice(shipmentId: number, itemId: number,
                                        payload: { sale_price: string; reason: string }) {
  return api.post<{ item_id: number; old_price: string | null; new_price: string; reason: string }>(
    `/shipments/${shipmentId}/items/${itemId}/price`, payload,
  )
}

export interface RelatedShipment {
  shipment_id: number
  io_id: number
  io_date: string | null
  shop_name: string | null
  receiver_name: string | null
  receiver_mobile: string | null
  /** 终端买家号：收件人为空时用它区分候选行 */
  buyer_id?: string | null
  /** 应付金额（线下 pay_amount）；勾选时用来判断这张单值多少 */
  pay_amount?: string | null
  /** 聚水潭单据状态：Confirmed / WaitConfirm / … */
  status?: string | null
}

export function listRelatedShipments(id: number, params?: {
  day?: string
  supply_only?: boolean
  /** customer＝认客户（按客户空筛），owner＝认业务员（按业务员空筛） */
  kind?: 'customer' | 'owner'
  by_created?: boolean
}) {
  // scope：候选口径——drp=同一家分销商（供销单），buyer=同店同买家号，
  // receiver=同店同收件人同电话（没有买家号时回退）
  // day / supply_only 跟随当前清单的日期和渠道，避免带出同买家历史几百上千张旧单
  return api.get<{ items: RelatedShipment[]; total: number; scope?: 'drp' | 'buyer' | 'receiver' | '' }>(
    `/shipments/${id}/related`, params,
  )
}

export interface ShipmentSyncStatus {
  cursor?: unknown
  /** 归属/金额三态计数（已排除作废单，与台账列表同口径） */
  counts?: { attribution?: Record<string, number>; amount?: Record<string, number> }
  /** 含作废单的全量计数（「含作废」开关打开时用） */
  counts_all?: { attribution?: Record<string, number>; amount?: Record<string, number> }
  /** 已排除的作废单张数（Delete/Cancelled） */
  voided?: number
  enabled?: boolean
  scope?: Record<string, unknown>
}

export function shipmentSyncStatus() {
  return api.get<ShipmentSyncStatus>('/shipments/sync-status')
}

export function triggerShipmentSync() {
  return api.post<{ accepted: boolean }>('/shipments/sync', {})
}

export function listBuyerLinks(query: { page?: number; page_size?: number }) {
  return api.get<PageResult<BuyerLink>>('/shipments/links/buyers', query)
}

export function saveBuyerLink(payload: { shop_id: string; buyer_id: string; customer_id: number; buyer_name?: string | null }) {
  return api.post<{ id: number }>('/shipments/links/buyers', payload)
}

export function listDrpLinks(query: { page?: number; page_size?: number }) {
  return api.get<PageResult<DrpLink>>('/shipments/links/drp', query)
}

export function saveDrpLink(payload: { drp_co_id: string; customer_id: number; drp_name?: string | null }) {
  return api.post<{ id: number }>('/shipments/links/drp', payload)
}
/** 业务员映射字典（2026-12-09）：聚水潭单上人名 → CRM 员工。 */
export interface SalesLink {
  id: number
  jst_name: string
  user_id?: number | null
  user_name?: string | null
  source: 'auto' | 'manual'
  confirmed_at?: string | null
}

export function listSalesLinks(query: { page?: number; page_size?: number }) {
  return api.get<PageResult<SalesLink>>('/shipments/links/sales', query)
}

export function saveSalesLink(payload: { jst_name: string; user_id: number }) {
  return api.post<{ id: number; backfilled: number }>('/shipments/links/sales', payload)
}

/** 订单详情「出货记录」页签：本订单接的聚水潭号对应的出库单（二期第 1 步）。 */
export function listOrderShipments(orderId: number) {
  return api.get<{ items: Shipment[] }>(`/shipments/of-order/${orderId}`)
}

/** 每日出货榜行（2026-12-09 主人拍板 A 出货额口径）。
 *  2026-12-11 起一人一桶：owner_key 是桶的唯一标识——
 *  "u:<用户id>" 有 CRM 账号、"n:<聚水潭名字>" 只有单上名字、"unassigned" 两者都没有。 */
export interface BoardRow {
  owner_key: string
  sales_owner_id: number | null
  sales_name: string | null
  /** 聚水潭单上写的业务员原文（名字桶时同时用作 sales_name） */
  sales_staff_name?: string | null
  shipment_count: number
  goods_amount: string
  counted_amount_count?: number
  pending_count: number
  anomaly_count: number
  no_price_count: number
  counted_review_count?: number
  /** 仅未归属桶返回：涉及哪些店铺（去重），悬浮「未归属」时展示 */
  shops?: string[]
  /** 仅名字桶返回：括号里的工号（「主管号」「倩倩」），同一本名多个工号并成一行后小字展示 */
  sales_titles?: string[]
  /** 仅未归属的供销桶返回：按分销商拆分，前端的「23 家分销商 · 290 张」与悬浮明细 */
  distributors?: { drp_co_id: string; name: string | null; shipment_count: number; amount: string }[]
  distributor_count?: number
}

/** 供销渠道行：口径同个人榜（按业务员汇总），只是单独成一块展示。 */
export type SupplyRow = BoardRow

export interface ProductRankRow {
  sku: string
  name: string | null
  qty: string
  shipment_count: number
}

export interface CustomerRankRow {
  customer_id: number | null
  customer_name: string | null
  shipment_count: number
  amount: string | null
  missing_amount_count: number
  /** 仅待归属行返回：这笔大桶由哪些分销商构成（供销渠道才有） */
  distributors?: { drp_co_id: string; name: string | null; shipment_count: number; amount: string }[]
  distributor_count?: number
}

export interface BoardPayload {
  missing_created_count?: number
  items: BoardRow[]
  total_goods_amount: string
  shipment_count: number
  supply?: { items: SupplyRow[]; total_goods_amount: string; shipment_count: number }
  rankings?: {
    products: ProductRankRow[]
    customers: { offline: CustomerRankRow[]; supply: CustomerRankRow[] } | null
  }
}

/** SKU 汇总口径：all=全部有效出库单（默认），confirmed=已确认，wait=待确认。 */
export type SkuStatus = 'all' | 'confirmed' | 'wait'

export function shipmentDailyBoard(date?: string, includeRankings?: boolean, skuStatus: SkuStatus = 'all') {
  return api.get<BoardPayload>('/shipments/daily-board', {
    date, include_rankings: includeRankings, sku_status: skuStatus,
  })
}

/** 订单核账行：货款一单只算一次（CRM 订单总额单源）；未接号标待核。 */
export interface ReconcileRow {
  crm_order_id: number | null
  crm_order_no: string | null
  jst_o_id: number | null
  shop_id: string
  customer_id: number | null
  customer_name: string | null
  batch_count: number
  io_ids: number[]
  goods_amount: string
  order_amount: string | null
  amount_note: string | null
}

export function shipmentOrderReconcile(query: { date_from?: string; date_to?: string }) {
  return api.get<{ items: ReconcileRow[] }>('/shipments/order-reconcile', query)
}
