import { api } from './client'
import { createWithRetry } from './create-with-retry'
import type { PageResult, Product, Sku, SkuOverview, SkuWithWarehouses } from '../types'

export interface ProductQuery {
  keyword?: string
  status?: string
  /** 产品中心“产品”页签传 true，把只有套装 SKU 的承载产品从产品列表移走。 */
  exclude_bundles?: boolean
  product_category?: string
  style_category?: string
  page?: number
  page_size?: number
}

export interface BundleComponent {
  code: string
  quantity: string
  sku_id: number | null
  product_id: number | null
  name: string | null
  unit: string | null
}

/** 组合套装按 SKU 卖，但它是多产品组合，不挂在某一个产品下。 */
export interface ProductBundle extends Sku {
  components: BundleComponent[]
  component_count?: number
}

export interface ProductBundleQuery {
  keyword?: string
  status?: string
  page?: number
  page_size?: number
}

export interface ProductPayload {
  name: string
  description?: string | null
  knowledge?: string | null
  product_category_code?: string | null
  style_category_code?: string | null
  short_name?: string | null
  remark?: string | null
  source_image_url?: string | null
  /** 归属部门（产品信息卡）。 */
  department_id?: number | null
}

export interface SkuPayload {
  bulk_length?: number | string | null
  bulk_width?: number | string | null
  bulk_height?: number | string | null
  bulk_gross_weight?: number | string | null
  express_length?: number | string | null
  express_width?: number | string | null
  express_height?: number | string | null
  express_gross_weight?: number | string | null

  outer_carton_code?: string | null
  unit_package_volume?: number | string | null
  carton_length?: number | string | null
  carton_width?: number | string | null
  carton_height?: number | string | null
  carton_weight?: number | string | null
  sku_code?: string | null
  name?: string | null
  specification?: string | null
  source_image_url?: string | null
  color?: string | null
  material?: string | null
  length?: number | string | null
  width?: number | string | null
  height?: number | string | null
  weight?: number | string | null
  carton_qty?: number | string | null
  carton_volume?: number | string | null
  moq?: number | string | null
  package_type?: string | null
  unit?: string | null
  /** ==== 产品信息卡 · 销售版 ==== */
  standard_package?: string | null
  lead_time_days?: number | null
  unit_cost?: number | string | null
  selling_point_1?: string | null
  selling_point_2?: string | null
  selling_point_3?: string | null
  usage_scenario?: string | null
  competitor_diff?: string | null
  reviewer?: string | null
}

export function listProducts(query: ProductQuery) {
  return api.get<PageResult<Product>>('/products', query)
}

export function listProductBundles(query: ProductBundleQuery) {
  return api.get<PageResult<ProductBundle>>('/product-bundles', query)
}

export function getProductBundle(id: number) {
  return api.get<ProductBundle>(`/product-bundles/${id}`)
}

export function getProduct(id: number) {
  return api.get<Product>(`/products/${id}`)
}

export function createProduct(payload: ProductPayload) {
  return createWithRetry<Product>('/products', payload)
}

export interface ProductNameChange {
  id: number
  entity_type: 'product' | 'sku'
  entity_id: number
  product_id: number
  product_name?: string | null
  entity_code?: string | null
  field_name: string
  field_label: string
  local_name: string
  external_name: string
  local_value?: unknown
  external_value?: unknown
  source: string
  status: string
  resolution?: string | null
  notified_at?: string | null
  resolved_at?: string | null
  resolved_by?: number | null
  note?: string | null
  created_at: string
  updated_at: string
}

export function listProductNameChanges(query: { page?: number; page_size?: number; status?: string }) {
  return api.get<PageResult<ProductNameChange>>('/product-name-changes', query)
}

export function getPendingProductNameChangeCount() {
  return api.get<{ count: number }>('/product-name-changes/pending-count')
}

export function resolveProductNameChange(
  changeId: number,
  payload: { resolution: 'use_external' | 'keep_local'; note?: string },
) {
  return api.post<ProductNameChange>(`/product-name-changes/${changeId}/resolve`, payload)
}

interface EditExpectation {
  expected_fields?: Record<string, string | null>
}

export function updateProduct(id: number, payload: Partial<ProductPayload> & EditExpectation) {
  return api.patch<Product>(`/products/${id}`, payload)
}

export function deleteProduct(id: number) {
  return api.delete<null>(`/products/${id}`)
}

export function listProductSkus(productId: number) {
  return api.get<SkuWithWarehouses[]>(`/products/${productId}/skus`)
}

export function createSku(productId: number, payload: SkuPayload) {
  return createWithRetry<Sku>(`/products/${productId}/skus`, payload)
}

export function updateSku(skuId: number, payload: Partial<SkuPayload> & EditExpectation & { status?: string }) {
  return api.patch<Sku>(`/skus/${skuId}`, payload)
}

export function disableSku(skuId: number) {
  return api.post<null>(`/skus/${skuId}/disable`)
}

export function enableSku(skuId: number) {
  return api.post<null>(`/skus/${skuId}/enable`)
}

export interface SkuOverviewQuery {
  keyword?: string
  status?: string
  product_category?: string
  style_category?: string
  sku_type?: 'single' | 'bundle'
  sort?: 'series' | 'code' | 'newest'
  page?: number
  page_size?: number
}

export function listSkuOverview(query: SkuOverviewQuery) {
  return api.get<PageResult<SkuOverview>>('/skus/overview', query)
}

export function listSkus(query: { keyword?: string; product_id?: number; page?: number; page_size?: number }) {
  return api.get<PageResult<Sku>>('/skus', query)
}

// ---------------------------------------------------------------- 产品附件与导入导出

/** 给产品挂附件（API §14）。file_id 来自 POST /files/upload。 */
export function attachProductFile(
  productId: number,
  payload: { file_id: number; category?: string; remark?: string },
) {
  const params = new URLSearchParams({ file_id: String(payload.file_id) })
  if (payload.category) params.set('category', payload.category)
  if (payload.remark) params.set('remark', payload.remark)
  return api.post<{ business_file_id: number; file_id: number; name: string }>(
    `/products/${productId}/files?${params.toString()}`,
  )
}

/** 按筛选条件导出产品 CSV（API §14）。 */
export function exportProductsFiltered(
  payload: { keyword?: string },
  filename = '产品列表.csv',
) {
  return api.downloadPost('/products/export', payload, filename)
}

/** 按筛选条件导出 SKU CSV（API §15）。 */
export function exportSkusFiltered(
  payload: { keyword?: string; product_id?: number },
  filename = 'SKU列表.csv',
) {
  return api.downloadPost('/skus/export', payload, filename)
}

// ---------------------------------------------------------------- SKU 主数据权威（§8.14）

/** 一个关键字段的来源、更新时间、外部身份与人工确认版本。 */
export interface SkuMasterField {
  field_name: string
  field_label: string
  local_value: string | number | null
  source_system: string | null
  source_verified: boolean
  /**
   * 后端算好的中文结论，**三种取值**：
   * `已核实`（外部来源已核实）/ `待核实`（**有**外部来源但未核实）/
   * `无外部来源`（压根没有外部来源 —— 本地自建 SKU）。
   * 「无外部来源」不再写成「待核实」：那会让人以为还差一步外部核对，而它永远等不到。
   */
  source_status: string
  external_identity: string | null
  source_updated_at: string | null
  source_value: string | number | null
  authority: string | null
  /** 空归属显示「未拍板」——不默认任一系统为主。 */
  authority_label: string
  confirmed_version: number
  /** 上次确认的值。与 `local_value` 不同时说明"本地改了、还没重新确认" */
  confirmed_value: string | number | null
  confirmed_at: string | null
  /**
   * 本地值是否与已确认值不同。
   *
   * 显式区分两种状态：`false` + `confirmed_version === 0` 是**从没确认过**；
   * `true` 是**确认过、后来本地又改了**（前端据此提示
   * 「本地值已修改，尚未重新确认」）。
   */
  local_differs_from_confirmed: boolean
  status: string
}

export interface SkuMasterDiff {
  id: number
  system_type: string
  diff_type: string
  field_name: string | null
  field_label: string | null
  current_value: unknown
  incoming_value: unknown
  status: string
  allowed_resolutions: string[]
  requires_note: boolean
  evidence: Record<string, unknown> | null
}

export interface SkuIdentitySource {
  id: number
  sku_id: number | null
  system_type: string
  shop_id: string | null
  external_code: string
  external_name: string | null
  match_status: string
  match_basis: string | null
  superseded_by_code: string | null
  source_updated_at: string | null
  first_seen_at: string | null
  last_seen_at: string | null
  note: string | null
  has_pending_payload: boolean
}

export interface SkuMasterOverview {
  sku_id: number
  sku_code: string
  fields: SkuMasterField[]
  pending_diffs: SkuMasterDiff[]
  pending_diff_count: number
  latest_confirmed_version: number
  notes: string[]
}

export function getSkuMaster(skuId: number) {
  return api.get<SkuMasterOverview>(`/sku-master/skus/${skuId}`)
}

export function listSkuIdentitySources(skuId: number) {
  return api.get<PageResult<SkuIdentitySource>>('/sku-master/identities', {
    sku_id: skuId, page: 1, page_size: 50,
  })
}

export function replaySkuIdentity(sourceId: number) {
  return api.post(`/sku-master/identities/${sourceId}/replay`)
}

export function renameSkuIdentity(sourceId: number, newExternalCode: string) {
  return api.post(`/sku-master/identities/${sourceId}/rename`, { new_external_code: newExternalCode })
}

export function stopSkuIdentity(sourceId: number, note?: string) {
  return api.post(`/sku-master/identities/${sourceId}/stop`, { note })
}

export function setSkuFieldAuthority(payload: { sku_id: number; field_name: string; authority?: string | null }) {
  return api.post('/sku-master/authority', payload)
}

/** 本地直接确认的结果。 */
export interface SkuLocalConfirmResult {
  sku_id: number
  sku_code: string
  confirmed_fields: string[]
  confirmed_labels: string[]
  values: Record<string, unknown>
  changed_fields: string[]
  changed_labels: string[]
  version_no: number | null
  version_id: number | null
  confirmed_by: number | null
  confirmed_at: string | null
  note: string | null
  /** false = 值与已确认版本一致，**没有**新增快照（避免重复点确认垒版本）。 */
  snapshot_created: boolean
  /**
   * true = 这次只是"又核对了一遍"，没有任何确认值发生变化。
   * 此时**不动确认时间与次数**，只写一条 `sku_master_recheck` 审计。
   */
  recheck: boolean
  message: string
}

/**
 * **本地直接确认**主数据（不依赖差异记录）。
 *
 * 补的是这条链缺的那一段：本地自建的 SKU 既没有确认记录、也没有差异记录，
 * 唯一的确认动作又挂在差异上 —— 于是正式报价永久被拦、无路可走。
 * 「从外部导入一次」也不是可靠出口：来源值与本地一致时零差异，仍然没有入口。
 *
 * 确认的是**当前本地值**（与差异核定的「保留本地」同一口径），
 * 记录操作人与时间并生成一版快照，供正式报价引用。
 */
export function confirmLocalSkuMaster(
  skuId: number,
  payload: { fields?: string[]; note?: string } = {},
) {
  return api.post<SkuLocalConfirmResult>(`/sku-master/skus/${skuId}/confirm-local`, {
    sku_id: skuId,
    ...payload,
  })
}

/** 核定一条主数据差异。resolution 由后端按差异类型白名单校验。 */
export function confirmSkuMasterDiff(diffId: number, payload: { resolution: string; note?: string }) {
  return api.post<{ applied_to_local: boolean; message: string }>(
    `/sku-master/diffs/${diffId}/confirm`,
    payload,
  )
}


export const getJstProductSync = () => api.get<{ enabled: boolean; status: string; checked_until: string | null; last_finished_at: string | null; last_error: string | null; products_imported: number }>('/product-sync/jst')
export const runJstProductSync = () => api.post<Record<string, never>>('/product-sync/jst/run')

/** 商品资料回写一档出箱（2026-12-09）：看板与人工重试。 */
export interface WritebackJob {
  id: number
  product_id: number
  sku_id: number
  jst_sku_id: string
  jst_i_id: string
  payload: Record<string, string>
  status: 'pending' | 'success' | 'failed'
  attempts: number
  last_error?: string | null
  created_at: string
  finished_at?: string | null
}

export function listWritebacks(query: { status?: string; page?: number; page_size?: number }) {
  return api.get<PageResult<WritebackJob>>('/product-writebacks', query)
}

export function retryWriteback(id: number) {
  return api.post<{ id: number; status: string }>(`/product-writebacks/${id}/retry`, {})
}
