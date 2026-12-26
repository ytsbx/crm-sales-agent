import ProductHistory from './ProductHistory'
import { skuCodeLabel } from './skuCodeLabel'
import { canBatchPacking, refreshPacking } from './packingUi'
import { usePackingLinks } from './PackingLinks'
import { useImageUrl } from './InsightImages'
import { IconComment, IconEdit, IconFile, IconImage, IconInbox } from '@douyinfe/semi-icons'
import { optionMatcher } from '../../shared/components/optionMatch'
import { ProductChoice } from '../../shared/components/ProductChoice'
import { ProductMaterialEditor } from '../library/SharedMaterials'
import { useMemo, useState, type ReactNode } from 'react'
import { Button, Image, Input, InputNumber, Select, SideSheet, Toast, RadioGroup, Radio } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { getBusinessPrices } from '../../shared/api/pricing'
import { updateProduct, updateSku } from '../../shared/api/product'
import { listDepartments } from '../../shared/api/system'
import { displayName } from '../../shared/display-name'
import { formatUnitPrice } from '../../shared/components/money'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Product, Sku } from '../../shared/types'
import './product-sales-card.css'

/**
 * 产品信息卡（销售版）。
 *
 * 以《产品身份卡 · 销售版》为参考，价格展示按用户确认的最新口径精简：
 * 编码 / 名称 / 归属部门 / 尺寸 / 颜色 / 材质 / 标配清单 / 装箱数 / 箱规 / 毛重 /
 * 起订量 / 交期 / 出厂价（成本） / 基本售价 / 控价 / 毛利率 /
 * 卖点 1-3 / 适用场景 / 对标竞品 / 最后更新 / 审核人 / 备注。
 *
 * 字段以用户模板为准；不额外推导资料必填规则。
 */

const MATERIAL_OPTIONS = [
  { value: 'pvc_thickness', label: 'PVC厚度', unit: 'mm' },
  { value: 'fabric_gsm', label: '面料克重', unit: 'g/㎡' },
  { value: 'hollow_board_thickness', label: '中空板厚度', unit: 'mm' },
  { value: 'hollow_board_gsm', label: '中空板克重', unit: 'g/㎡' },
] as const

type FieldValue = string | number | null | undefined | ReactNode

function isEmptyValue(value: FieldValue) {
  if (value == null) return true
  if (typeof value === 'string') return value.trim() === ''
  return false
}

function Field({ label, value, wide = false }: { label: string; value: FieldValue; wide?: boolean }) {
  return (
    <div className={wide ? 'product-sales-field is-wide' : 'product-sales-field'}>
      <dt>{label}</dt>
      <dd>{isEmptyValue(value) ? null : value}</dd>
    </div>
  )
}

function FieldGroup({ title, tone, icon, children }: { title: string; tone: string; icon: ReactNode; children: ReactNode }) {
  return (
    <section className="product-sales-section" aria-label={title}>
      <h3>
        <span className={`ds-icon is-sm tone-${tone}`}>{icon}</span>
        <span className="ds-head-title">{title}</span>
      </h3>
      <dl className="product-sales-fields">{children}</dl>
    </section>
  )
}

/** 编辑表单：只放"人填"的字段；价格在价格中心维护，不在这里改。 */
type CardForm = {
  department_id: number | null
  specification: string
  color: string
  material: string
  carton_qty: number | null
  carton_length: number | null
  carton_width: number | null
  carton_height: number | null
  unit_gross_weight: number | null
  unit_net_weight: number | null
  material_attributes: Record<string, number | null>
  carton_weight: number | null
  moq: number | null
  remark: string
  standard_package: string
  lead_time_days: number | null
  selling_point_1: string
  selling_point_2: string
  selling_point_3: string
  usage_scenario: string
  competitor_diff: string
  reviewer: string
}

const EMPTY_FORM: CardForm = {
  department_id: null,
  specification: '',
  color: '',
  material: '',
  carton_qty: null,
  carton_length: null,
  carton_width: null,
  carton_height: null,
  unit_gross_weight: null,
  unit_net_weight: null,
  material_attributes: {},
  carton_weight: null,
  moq: null,
  remark: '',
  standard_package: '',
  lead_time_days: null,
  selling_point_1: '',
  selling_point_2: '',
  selling_point_3: '',
  usage_scenario: '',
  competitor_diff: '',
  reviewer: '',
}

export default function ProductSalesCard({
  product, skus, sku, onSkuChange, onImages, cartonSize, displayPhotoId,
}: {
  product: Product
  skus: readonly Sku[]
  sku?: Sku
  onSkuChange: (id: number) => void
  onImages: (sku: Sku) => void
  displayPhotoId?: number
  cartonSize?: string
}) {
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const packing = usePackingLinks()
  const [editing, setEditing] = useState(false)
  const [originalSku, setOriginalSku] = useState<Sku>()
  const [form, setForm] = useState<CardForm>(EMPTY_FORM)

  const canReadCost = can('price:manage')
  const canEdit = can('product:manage')
  const canEditFields = canEdit && !!sku
  const canLink = can('product:view')
  const [materialsTab, setMaterialsTab] = useState(false)
  const skuId = sku?.id
  const sourceCatalogSku = Boolean(sku?.jst_id)
  const sourceSku = sourceCatalogSku || Boolean(sku?.jst_bundle_code)

  const prices = useQuery({
    queryKey: ['business-prices', skuId],
    queryFn: () => getBusinessPrices(skuId!),
    enabled: skuId != null,
  })
  const departments = useQuery({
    queryKey: ['departments'],
    queryFn: listDepartments,
    staleTime: 5 * 60 * 1000,
  })

  const departmentName = useMemo(() => {
    const target = product.department_id
    if (target == null) return null
    const hit = (departments.data || []).find(item => item.id === target)
    return hit?.name ?? `部门 #${target}`
  }, [departments.data, product.department_id])

  const {url: localPhoto} = useImageUrl(displayPhotoId ? 'file:' + displayPhotoId : '')
  const photo = sku ? (sku.source_image_url || localPhoto) : product.source_image_url
  // 口径（2026-12-12 按《产品身份卡 · 销售版》对齐）：
  // 出厂价 = cost_price（成本，仍受权限保护）；基本售价 = sale_price。
  // factory_price 是接口遗留字段名，值仍是 sale_price，不能当成本读取。
  const basicPrice = prices.data?.factory_price
  const costPrice = prices.data?.cost_price
  const priceStatus = prices.isLoading ? '读取中…' : prices.isError ? '价格读取失败' : undefined

  const productName = displayName(product.name)
  const skuName = sku?.name ? displayName(sku.name) : undefined

  const control = prices.data?.control_price
  const controlLabel = prices.isError ? '读取失败' : prices.isPending ? '读取中…'
    : control?.state === 'single' && control.price != null ? formatUnitPrice(control.price, 'CNY')
      : control?.state === 'by_customer' ? '按客户匹配' : control?.state === 'conflict' ? '规则冲突'
        : control?.state === 'no_permission' ? '需价格权限' : '未维护'

  // 毛利率 =（基本售价 − 出厂价/成本）÷ 基本售价，数值算法不变。
  const grossMargin = useMemo(() => {
    if (basicPrice == null || costPrice == null) return null
    const base = Number(basicPrice)
    if (!base) return null
    return (base - Number(costPrice)) / base
  }, [basicPrice, costPrice])


  const openEditor = () => {
    setMaterialsTab(!canEditFields)
    setOriginalSku(sku)
    setForm({
      department_id: product.department_id ?? null,
      specification: sku?.specification ?? '',
      color: sku?.color ?? '',
      material: sku?.material ?? '',
      carton_qty: sku?.carton_qty == null ? null : Number(sku.carton_qty),
      // 模板以 cm 录入，数据库外箱尺寸以 mm 保存。
      carton_length: sku?.carton_length == null ? null : Number(sku.carton_length) / 10,
      carton_width: sku?.carton_width == null ? null : Number(sku.carton_width) / 10,
      carton_height: sku?.carton_height == null ? null : Number(sku.carton_height) / 10,
      unit_gross_weight: sku?.unit_gross_weight == null ? null : Number(sku.unit_gross_weight),
      unit_net_weight: sku?.unit_net_weight == null ? null : Number(sku.unit_net_weight),
      material_attributes: { ...(sku?.material_attributes ?? {}) },
      carton_weight: sku?.carton_weight == null ? null : Number(sku.carton_weight),
      moq: sku?.moq == null ? null : Number(sku.moq),
      remark: product.remark ?? '',
      standard_package: sku?.standard_package ?? '',
      lead_time_days: sku?.lead_time_days ?? null,
      selling_point_1: sku?.selling_point_1 ?? '',
      selling_point_2: sku?.selling_point_2 ?? '',
      selling_point_3: sku?.selling_point_3 ?? '',
      usage_scenario: sku?.usage_scenario ?? '',
      competitor_diff: sku?.competitor_diff ?? '',
      reviewer: sku?.reviewer ?? '',
    })
    setEditing(true)
  }

  const save = useMutation({
    mutationFn: async () => {
      if (originalSku?.id !== sku?.id) throw new Error('商品已变化，请重新打开产品信息卡')
      if (Object.values(form.material_attributes).some(value => value != null && (!Number.isFinite(value) || value <= 0))) {
        throw new Error('材料属性数值必须大于 0；不需要的属性可以留空')
      }
      const tasks: Promise<unknown>[] = []
      let packingChanged = false
      let packingSaved = false
      const productPatch: { department_id?: number | null; remark?: string | null } = {}
      if (form.department_id !== (product.department_id ?? null)) productPatch.department_id = form.department_id
      if (form.remark.trim() !== (product.remark ?? '')) productPatch.remark = form.remark.trim() || null
      if (sku && originalSku) {
        const patch: Record<string, string | number | Record<string, number> | null> = {}
        const put = (key: string, next: string | number | null, current: unknown) => {
          const normalizedCurrent = current == null ? (typeof next === 'string' ? '' : null) : current
          const equal = typeof next === 'number' && normalizedCurrent != null
            ? next === Number(normalizedCurrent) : next === normalizedCurrent
          if (!equal) patch[key] = next === '' ? null : next
        }
        if (!sourceSku) put('specification', form.specification.trim(), sku.specification)
        if (!sourceCatalogSku) put('color', form.color.trim(), sku.color)
        {
          put('material', form.material.trim(), sku.material)
          put('carton_qty', form.carton_qty, originalSku.carton_qty)
          for (const key of ['carton_length', 'carton_width', 'carton_height'] as const) {
            const cm = form[key]
            put(key, cm == null ? null : Number((cm * 10).toFixed(3)), originalSku[key])
          }
          put('carton_weight', form.carton_weight, sku.carton_weight)
          put('moq', form.moq, sku.moq)
        }
        put('unit_gross_weight', form.unit_gross_weight, sku.unit_gross_weight)
        if (!sourceCatalogSku) put('unit_net_weight', form.unit_net_weight, sku.unit_net_weight)
        const attributes = Object.fromEntries(Object.entries(form.material_attributes).filter(([, value]) => value != null)) as Record<string, number>
        const previous = sku.material_attributes ?? {}
        if (Object.keys(attributes).length !== Object.keys(previous).length || Object.entries(attributes).some(([key, value]) => value !== previous[key])) {
          patch.material_attributes = Object.keys(attributes).length ? attributes : null
        }
        put('standard_package', form.standard_package.trim(), sku.standard_package)
        put('lead_time_days', form.lead_time_days, sku.lead_time_days)
        put('selling_point_1', form.selling_point_1.trim(), sku.selling_point_1)
        put('selling_point_2', form.selling_point_2.trim(), sku.selling_point_2)
        put('selling_point_3', form.selling_point_3.trim(), sku.selling_point_3)
        put('usage_scenario', form.usage_scenario.trim(), sku.usage_scenario)
        put('competitor_diff', form.competitor_diff.trim(), sku.competitor_diff)
        put('reviewer', form.reviewer.trim(), sku.reviewer)
        // 包装确认前不发送其他请求。组合和停用商品沿用单条编辑。
        if (canBatchPacking(originalSku)) {
          const changes: Record<string, number | null> = {}
          for (const key of ['carton_length', 'carton_width', 'carton_height', 'carton_qty']) {
            const value = patch[key]
            if (typeof value === 'number' || value === null) {
              changes[key] = value
              delete patch[key]
            }
          }
          if (Object.keys(changes).length) {
            packingSaved = await packing.request(originalSku, changes)
            if (!packingSaved) return false as const
            // 其他资料若保存失败，重试时不能再次提交已确认的批量操作。
            setOriginalSku({ ...originalSku, ...changes })
          }
        }
        packingChanged = Object.keys(patch).some(key => key.startsWith('carton_'))
        if (Object.keys(patch).length) tasks.push(updateSku(sku.id, patch))
      }
      if (Object.keys(productPatch).length) tasks.push(updateProduct(product.id, productPatch))
      if (!tasks.length && !packingSaved) return null
      const results = await Promise.allSettled(tasks)
      const failed = results.find(result => result.status === 'rejected')
      if (failed) {
        if (!packingSaved) throw failed.reason
        const detail = failed.reason instanceof Error ? failed.reason.message : '请重试'
        throw new Error(`箱规已保存，其他资料未全部保存（${detail}）`)
      }
      return { packingChanged, packingSaved, hasOtherChanges: !!tasks.length }
    },
    onSuccess: changed => {
      if (changed === false) return
      setEditing(false)
      if (!changed) {
        Toast.info('没有改动')
        return
      }
      if (changed.hasOtherChanges) {
        void queryClient.invalidateQueries({ queryKey: ['product', product.id] })
        if (changed.packingChanged) void refreshPacking(queryClient)
        else void queryClient.invalidateQueries({ queryKey: ['product-skus', product.id] })
      }
      void queryClient.invalidateQueries({ queryKey: ['skus-for-pricing'] })
      void queryClient.invalidateQueries({ queryKey: ['products'] })
      if (!changed.packingSaved) Toast.success('产品信息卡已保存')
    },
    onError: (error: unknown) => {
      const message = error instanceof Error ? error.message : '保存失败'
      Toast.error(message)
    },
  })

  const set = <K extends keyof CardForm>(key: K, value: CardForm[K]) => setForm(prev => ({ ...prev, [key]: value }))

  return (
    <div className="product-sales-page">
      <div className="product-sales-card">
        <aside className="product-sales-summary" aria-label="商品概况">
          <header className="product-sales-summary-head">
            <strong><span className="ds-icon is-sm tone-blue"><IconImage size="small" /></span>商品概况</strong>
            <div className="product-sales-head-actions">
              <ProductHistory key={sku?.id ?? product.id} productId={product.id} skuId={sku?.id}
                title={sku
                  ? skuCodeLabel(sku) + (displayName(sku.name) ? ' · ' + displayName(sku.name) : '')
                  : product.name} />
              {(canEditFields || canLink) && <Button theme="borderless" size="small" icon={<IconEdit />} onClick={openEditor}>编辑资料</Button>}
            </div>
          </header>
          {sku ? (
            <button
              type="button"
              className={photo ? 'product-sales-photo' : 'product-sales-photo is-empty'}
              onClick={() => onImages(sku)}
              aria-label="查看产品图片"
            >
              {photo ? <img src={photo} alt={skuName || productName} loading="lazy" referrerPolicy="no-referrer" />
                : <><IconImage size="extra-large" /><span>暂无图片</span></>}
            </button>
          ) : (
            <div className={photo ? 'product-sales-photo' : 'product-sales-photo is-empty'}>
              {photo
                ? <Image src={photo} alt={productName} referrerPolicy="no-referrer" />
                : <><IconImage size="extra-large" /><span>暂无图片</span></>}
            </div>
          )}
          <div className="product-sales-identity">
            <h2>{skuName || productName}</h2>
            <p className="product-sales-code">{sku ? `商品编码 ${skuCodeLabel(sku)}` : '商品编码未维护'}</p>
            {sku && skuName && skuName !== productName && (
              <p className="product-sales-code">所属款式 {productName}</p>
            )}
          </div>
          {sku && (
            <dl className="product-sales-prices" aria-label="销售价格">
              {canReadCost && (
                <div className={`is-internal${costPrice == null ? ' is-empty' : ''}`}>
                  <dt>出厂价</dt>
                  <dd>{costPrice == null ? (priceStatus ?? '未维护') : formatUnitPrice(costPrice, 'CNY')}</dd>
                </div>
              )}
              <div className={`product-sales-basic-price${basicPrice == null ? ' is-empty' : ''}`}>
                <dt>基本售价</dt>
                <dd>{basicPrice == null ? (priceStatus ?? '未维护') : formatUnitPrice(basicPrice, 'CNY')}</dd>
              </div>
              <div className={control?.state === 'single' ? undefined : 'is-empty'}>
                <dt>控价（最低保护价）</dt>
                <dd>{controlLabel}</dd>
              </div>
              {canReadCost && (
                <div className={`is-internal${grossMargin == null ? ' is-empty' : ''}`}>
                  <dt>毛利率</dt>
                  <dd className={grossMargin != null && grossMargin < 0.2 ? 'is-danger' : undefined}>
                    {grossMargin == null ? '未维护' : `${(grossMargin * 100).toFixed(1)}%`}
                  </dd>
                </div>
              )}
            </dl>
          )}
          {skus.length > 1 && (
            <div className="product-sales-head-actions">
              <Select
                aria-label="选择产品规格"
                filter={optionMatcher}
                className="product-sales-select"
                value={skuId}
                optionList={skus.map(item => ({
                  value: item.id,
                  label: <ProductChoice src={item.source_image_url}>
                    {item.crm_code === null ? `未维护 · ${item.name || item.specification || "商品"}` : item.name && item.name !== item.sku_code ? `${item.sku_code} · ${displayName(item.name)}` : item.sku_code}
                  </ProductChoice>,
                }))}
                onChange={value => onSkuChange(Number(value))}
              />
            </div>
          )}
        </aside>

        <div className="product-sales-grid">
          <FieldGroup title="产品资料" tone="blue" icon={<IconFile size="small" />}>
            {product.short_name && <Field label="简称" value={product.short_name} />}
            <Field label="归属部门" value={departmentName} />
            {!sourceSku && <Field label="尺寸规格" value={sku?.specification} />}
            {!sourceCatalogSku && <Field label="颜色" value={sku?.color} />}
            <Field label="材质" value={sku?.material} />
            <Field label="标配清单" value={sku?.standard_package} wide />
            {MATERIAL_OPTIONS.filter(option => sku?.material_attributes?.[option.value] != null).map(option => (
              <Field key={option.value} label={`${option.label}(${option.unit})`} value={sku?.material_attributes?.[option.value]} />
            ))}
          </FieldGroup>

          <FieldGroup title="包装与交付" tone="orange" icon={<IconInbox size="small" />}>
            <Field label="装箱数" value={sku?.carton_qty == null ? null : `${sku.carton_qty} ${sku.unit?.trim() || ''}/箱`} />
            <Field label="外箱箱规（长 × 宽 × 高）" value={cartonSize || null} />
            <Field label="整箱毛重(kg)" value={sku?.carton_weight == null ? null : `${sku.carton_weight} kg`} />
            <Field label="单件毛重(kg)" value={sku?.unit_gross_weight} />
            {!sourceCatalogSku && <Field label="单件净重（kg）" value={sku?.unit_net_weight} />}
            <Field label="起订量" value={sku?.moq} />
            <Field label="交期(天)" value={sku?.lead_time_days == null ? null : `${sku.lead_time_days} 天`} />
          </FieldGroup>

          <FieldGroup title="销售话术" tone="green" icon={<IconComment size="small" />}>
            <Field label="卖点1" value={sku?.selling_point_1} />
            <Field label="卖点2" value={sku?.selling_point_2} />
            <Field label="卖点3" value={sku?.selling_point_3} />
            <Field label="适用场景" value={sku?.usage_scenario} wide />
            <Field label="对标竞品/差异点" value={sku?.competitor_diff} wide />
          </FieldGroup>

          <FieldGroup title="审核与备注" tone="purple" icon={<IconEdit size="small" />}>
            <Field label="审核人" value={sku?.reviewer} />
            <Field label="产品备注" value={product.remark} wide />
          </FieldGroup>
        </div>
      </div>

      <SideSheet
        title={canEditFields ? '编辑产品信息卡' : '相关资料'}
        className="product-sales-edit-sheet"
        width="min(560px, 100vw)"
        visible={editing}
        onCancel={() => { if (!save.isPending) setEditing(false) }}
        footer={materialsTab ? (
          <div className="product-sales-edit-footer">
            <Button theme="solid" onClick={() => canEditFields ? setMaterialsTab(false) : setEditing(false)}>
              {canEditFields ? '返回产品资料' : '完成'}
            </Button>
          </div>
        ) : (
          <div className="product-sales-edit-footer">
            <Button type="tertiary" disabled={save.isPending} onClick={() => setEditing(false)}>取消</Button>
            <Button theme="solid" type="primary" loading={save.isPending} onClick={() => save.mutate()}>保存</Button>
          </div>
        )}
      >
        {canEditFields && canLink && <RadioGroup type="button" disabled={save.isPending} style={{ marginBottom: 18 }}
          value={materialsTab ? 'materials' : 'fields'} onChange={e => setMaterialsTab(e.target.value === 'materials')}>
          <Radio value="fields">产品资料</Radio>
          <Radio value="materials">相关资料</Radio>
        </RadioGroup>}
        {editing && materialsTab && canLink && <ProductMaterialEditor key={skuId ?? product.id} product={product.id} sku={skuId} skuLabel={sku ? skuCodeLabel(sku) : undefined} styleLabel={product.jst_style_code || product.name} />}
        {canEditFields && !materialsTab && <div className="product-sales-edit-form" inert={save.isPending}>
          <label>
            <span>归属部门</span>
            <Select
              value={form.department_id ?? undefined}
              placeholder="选择归属部门"
              showClear
              optionList={(departments.data || []).map(item => ({ value: item.id, label: item.name }))}
              onChange={value => set('department_id', value == null ? null : Number(value))}
            />
          </label>
          {!sourceSku && <label><span>尺寸规格</span><Input value={form.specification} onChange={value => set('specification', value)} /></label>}
          {!sourceCatalogSku && <label><span>颜色</span><Input value={form.color} onChange={value => set('color', value)} /></label>}
          <label><span>材质（只写卖点式描述）</span><Input value={form.material} onChange={value => set('material', value)} /></label>
          <label>
            <span>标配清单（名称+外径/长度，不写克重）</span>
            <Input
              value={form.standard_package}
              placeholder="名称 + 外径/长度，不写克重"
              maxLength={500}
              onChange={value => set('standard_package', value)}
            />
          </label>
          <label><span>每箱数量</span><InputNumber value={form.carton_qty ?? undefined} min={0} max={999999999999} precision={0} onChange={value => set('carton_qty', typeof value === 'number' ? value : null)} /></label>
          <div className="product-sales-edit-dimensions">
            <span>外箱箱规（长 × 宽 × 高，cm）</span>
            <div>{(['carton_length', 'carton_width', 'carton_height'] as const).map((key, index) => <InputNumber key={key} aria-label={['箱长(cm)', '箱宽(cm)', '箱高(cm)'][index]} placeholder={['长', '宽', '高'][index]} value={form[key] ?? undefined} min={0} max={99999999.9999} precision={4} onChange={value => set(key, typeof value === 'number' ? value : null)} />)}</div>
          </div>
          <label><span>整箱毛重(kg)</span><InputNumber value={form.carton_weight ?? undefined} min={0} max={999999999.999} precision={3} onChange={value => set('carton_weight', typeof value === 'number' ? value : null)} /></label>
          <p className="product-sales-edit-note">单件毛重含单件包装{!sourceCatalogSku && '单件净重仅指产品本身'}</p>
          <label><span>单件毛重(kg)</span><InputNumber value={form.unit_gross_weight ?? undefined} min={0.001} max={999999999.999} precision={3} onChange={value => set('unit_gross_weight', typeof value === 'number' ? value : null)} /></label>
          {!sourceCatalogSku && <label><span>单件净重（kg）</span><InputNumber value={form.unit_net_weight ?? undefined} min={0.001} max={999999999.999} precision={3} onChange={value => set('unit_net_weight', typeof value === 'number' ? value : null)} /></label>}
          <div className="product-sales-edit-form">
            <span>材料属性（选填，空项不保存）</span>
            <Select aria-label="添加材料属性" placeholder="添加材料属性" value={undefined} optionList={MATERIAL_OPTIONS.filter(option => !(option.value in form.material_attributes)).map(option => ({ value: option.value, label: option.label }))} onChange={value => { if (typeof value === 'string') set('material_attributes', { ...form.material_attributes, [value]: null }) }} />
            {MATERIAL_OPTIONS.filter(option => option.value in form.material_attributes).map(option => <div key={option.value}>
              <label><span>{option.label}({option.unit})</span><InputNumber value={form.material_attributes[option.value] ?? undefined} min={0.0001} max={999999} precision={4} onChange={value => set('material_attributes', { ...form.material_attributes, [option.value]: typeof value === 'number' ? value : null })} /></label>
              <Button theme="borderless" onClick={() => { const attributes = { ...form.material_attributes }; delete attributes[option.value]; set('material_attributes', attributes) }}>删除{option.label}</Button>
            </div>)}
          </div>
          <label><span>起订量</span><InputNumber value={form.moq ?? undefined} min={0} max={999999999999} precision={0} onChange={value => set('moq', typeof value === 'number' ? value : null)} /></label>
          <label>
            <span>交期（天）</span>
            <InputNumber
              value={form.lead_time_days ?? undefined}
              min={0}
              max={3650}
              precision={0}
              onChange={value => set('lead_time_days', typeof value === 'number' ? value : null)}
            />
          </label>
          <label>
            <span>卖点1</span>
            <Input value={form.selling_point_1} maxLength={200}
              onChange={value => set('selling_point_1', value)} />
          </label>
          <label>
            <span>卖点2</span>
            <Input value={form.selling_point_2} maxLength={200}
              onChange={value => set('selling_point_2', value)} />
          </label>
          <label>
            <span>卖点3</span>
            <Input value={form.selling_point_3} maxLength={200}
              onChange={value => set('selling_point_3', value)} />
          </label>
          <label>
            <span>适用场景</span>
            <Input value={form.usage_scenario} maxLength={200}
              onChange={value => set('usage_scenario', value)} />
          </label>
          <label>
            <span>对标竞品/差异点</span>
            <Input value={form.competitor_diff}
              onChange={value => set('competitor_diff', value)} />
          </label>
          <label>
            <span>审核人</span>
            <Input value={form.reviewer} maxLength={64}
              onChange={value => set('reviewer', value)} />
          </label>
          <label><span>备注</span><Input value={form.remark} onChange={value => set('remark', value)} /></label>

        </div>}
      </SideSheet>
      {packing.dialog()}
    </div>
  )
}
