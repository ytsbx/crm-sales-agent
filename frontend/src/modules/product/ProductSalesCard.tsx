import { useMemo, useState, type ReactNode } from 'react'
import { Button, Input, InputNumber, Select, SideSheet, Toast } from '@douyinfe/semi-ui'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import ExpressFreightPanel from '../logistics/ExpressFreightPanel'

import { getBusinessPrices, getSkuPackingCost, listPriceRules } from '../../shared/api/pricing'
import { updateProduct, updateSku } from '../../shared/api/product'
import { listDepartments } from '../../shared/api/system'
import { formatBeijingTime } from '../../shared/beijing-time'
import { displayName } from '../../shared/display-name'
import { formatUnitPrice } from '../../shared/components/money'
import SectionCard from '../../shared/components/SectionCard'
import { usePermissions } from '../../shared/hooks/permissions'
import type { Product, Sku } from '../../shared/types'
import './product-sales-card.css'

/**
 * 产品信息卡（销售版）。
 *
 * 字段顺序按《产品身份卡 · 销售版》模板的 25 列排：
 * 编码 / 名称 / 归属部门 / 尺寸 / 颜色 / 材质 / 标配清单 / 装箱数 / 箱规 / 毛重 /
 * 起订量 / 交期 / 出厂价 / 建议零售价 / 最低折扣 / 单件成本 / 毛利率 /
 * 卖点 1-3 / 适用场景 / 对标竞品 / 最后更新 / 审核人 / 备注。
 *
 * 空值不再整行隐藏 —— 卡片要让人一眼看出"这一项还没人填"，
 * 这是业务员补齐资料的清单，藏掉空格等于把待办藏掉了。
 */

type FieldValue = string | number | null | undefined | ReactNode

function isEmptyValue(value: FieldValue) {
  if (value == null) return true
  if (typeof value === 'string') return value.trim() === ''
  return false
}

function Field({ label, value, tone }: { label: string; value: FieldValue; tone?: 'muted' | 'danger' }) {
  const empty = isEmptyValue(value)
  return (
    <div className="product-sales-field">
      <dt>{label}</dt>
      <dd className={[empty ? 'product-sales-empty' : '', tone === 'danger' ? 'product-sales-danger' : '']
        .filter(Boolean).join(' ') || undefined}>
        {empty ? '未维护' : value}
      </dd>
    </div>
  )
}

function FieldGroup({ title, children, hint }: { title: string; children: ReactNode; hint?: string }) {
  return (
    <section className="product-sales-section" aria-label={title}>
      <h3>
        {title}
        {hint && <span className="product-sales-hint">{hint}</span>}
      </h3>
      <dl className="product-sales-fields">{children}</dl>
    </section>
  )
}

/** 编辑表单：只放"人填"的字段；价格在价格中心维护，不在这里改。 */
type CardForm = {
  department_id: number | null
  standard_package: string
  lead_time_days: number | null
  selling_point_1: string
  selling_point_2: string
  selling_point_3: string
  usage_scenario: string
  competitor_diff: string
  reviewer: string
  unit_cost: number | null
}

const EMPTY_FORM: CardForm = {
  department_id: null,
  standard_package: '',
  lead_time_days: null,
  selling_point_1: '',
  selling_point_2: '',
  selling_point_3: '',
  usage_scenario: '',
  competitor_diff: '',
  reviewer: '',
  unit_cost: null,
}

export default function ProductSalesCard({
  product, skus, sku, onSkuChange, onImages, cartonSize, innerCartonSize,
}: {
  product: Product
  skus: readonly Sku[]
  sku?: Sku
  onSkuChange: (id: number) => void
  onImages: (sku: Sku) => void
  cartonSize?: string
  innerCartonSize?: string
}) {
  const { can } = usePermissions()
  const queryClient = useQueryClient()
  const [freightSkuId, setFreightSkuId] = useState<number>()
  const [editing, setEditing] = useState(false)
  const [form, setForm] = useState<CardForm>(EMPTY_FORM)

  const canReadCost = can('price:manage')
  const canEdit = can('product:manage')
  const skuId = sku?.id

  const prices = useQuery({
    queryKey: ['business-prices', skuId],
    queryFn: () => getBusinessPrices(skuId!),
    enabled: skuId != null,
  })
  const packingCost = useQuery({
    queryKey: ['sku-packing-cost', skuId],
    queryFn: () => getSkuPackingCost(skuId!),
    enabled: skuId != null && canReadCost,
  })
  // 最低折扣要拿价格规则里的最低保护价换算；没有 price:manage 的人不查也不显示。
  const priceRules = useQuery({
    queryKey: ['price-rules-card', skuId],
    queryFn: () => listPriceRules({ sku_id: skuId!, page_size: 100 }),
    enabled: skuId != null && canReadCost,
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

  const photo = sku?.source_image_url || product.source_image_url
  const factoryPrice = prices.data?.factory_price
  const retailPrice = prices.data?.suggested_retail_price
  const priceStatus = prices.isLoading ? '读取中…' : prices.isError ? '价格读取失败' : undefined
  const packingCostStatus = packingCost.isLoading ? '读取中…' : packingCost.isError ? '读取失败' : packingCost.data?.carton_extra_labor_cost

  const productName = displayName(product.name)
  const skuName = sku?.name ? displayName(sku.name) : undefined

  // 最低保护价取当前生效规则里最低的一条（按客户等级/数量分档时，最低的那档就是底线）。
  const floorPrice = useMemo(() => {
    const rows = (priceRules.data?.items || []).filter(row => row.status === 'active' && row.minimum_price != null)
    if (!rows.length) return null
    return rows.reduce((min, row) => (Number(row.minimum_price) < Number(min.minimum_price) ? row : min), rows[0])
  }, [priceRules.data])

  const minDiscount = useMemo(() => {
    if (floorPrice?.minimum_price == null || !retailPrice) return null
    return Number(floorPrice.minimum_price) / Number(retailPrice)
  }, [floorPrice, retailPrice])

  const grossMargin = useMemo(() => {
    if (factoryPrice == null || sku?.unit_cost == null) return null
    const base = Number(factoryPrice)
    if (!base) return null
    return (base - Number(sku.unit_cost)) / base
  }, [factoryPrice, sku?.unit_cost])

  const canEstimate = sku?.status === 'active' && can('product:view')
  const hasParcelSize = Boolean(sku?.express_length && sku.express_width && sku.express_height && sku.express_gross_weight)
  const hasCartonSize = Boolean(cartonSize && sku?.carton_length && sku.carton_width && sku.carton_height && sku.carton_weight && sku.carton_qty)
  const pricesHref = `/prices?tab=${canReadCost ? 'costs' : 'business-prices'}&sku_id=${skuId}`

  const openEditor = () => {
    setForm({
      department_id: product.department_id ?? null,
      standard_package: sku?.standard_package ?? '',
      lead_time_days: sku?.lead_time_days ?? null,
      selling_point_1: sku?.selling_point_1 ?? '',
      selling_point_2: sku?.selling_point_2 ?? '',
      selling_point_3: sku?.selling_point_3 ?? '',
      usage_scenario: sku?.usage_scenario ?? '',
      competitor_diff: sku?.competitor_diff ?? '',
      reviewer: sku?.reviewer ?? '',
      unit_cost: sku?.unit_cost ?? null,
    })
    setEditing(true)
  }

  const save = useMutation({
    mutationFn: async () => {
      const tasks: Promise<unknown>[] = []
      if (form.department_id !== (product.department_id ?? null)) {
        // 归属部门是产品级：同一款式的所有规格共用一个部门。
        tasks.push(updateProduct(product.id, { department_id: form.department_id }))
      }
      if (sku) {
        const patch: Record<string, string | number | null> = {}
        const put = (key: string, next: string | number | null, current: unknown) => {
          const normalizedCurrent = current == null ? (typeof next === 'string' ? '' : null) : current
          if (next !== normalizedCurrent) patch[key] = next === '' ? null : next
        }
        put('standard_package', form.standard_package.trim(), sku.standard_package)
        put('lead_time_days', form.lead_time_days, sku.lead_time_days)
        put('selling_point_1', form.selling_point_1.trim(), sku.selling_point_1)
        put('selling_point_2', form.selling_point_2.trim(), sku.selling_point_2)
        put('selling_point_3', form.selling_point_3.trim(), sku.selling_point_3)
        put('usage_scenario', form.usage_scenario.trim(), sku.usage_scenario)
        put('competitor_diff', form.competitor_diff.trim(), sku.competitor_diff)
        put('reviewer', form.reviewer.trim(), sku.reviewer)
        if (canReadCost) put('unit_cost', form.unit_cost, sku.unit_cost)
        if (Object.keys(patch).length) tasks.push(updateSku(sku.id, patch))
      }
      if (!tasks.length) return 0
      await Promise.all(tasks)
      return tasks.length
    },
    onSuccess: changed => {
      setEditing(false)
      if (changed === 0) {
        Toast.info('没有改动')
        return
      }
      void queryClient.invalidateQueries({ queryKey: ['product', product.id] })
      void queryClient.invalidateQueries({ queryKey: ['product-skus', product.id] })
      void queryClient.invalidateQueries({ queryKey: ['products'] })
      Toast.success('产品信息卡已保存')
    },
    onError: (error: unknown) => {
      const message = error instanceof Error ? error.message : '保存失败'
      Toast.error(message)
    },
  })

  const set = <K extends keyof CardForm>(key: K, value: CardForm[K]) => setForm(prev => ({ ...prev, [key]: value }))

  return (
    <SectionCard
      className="product-sales-card"
      title="产品信息卡"
      extra={(
        <div className="product-sales-head-actions">
          {skus.length > 1 && <Select
            aria-label="选择产品规格"
            className="product-sales-select"
            value={skuId}
            optionList={skus.map(item => ({
              value: item.id,
              label: item.name && item.name !== item.sku_code ? `${item.sku_code} · ${displayName(item.name)}` : item.sku_code,
            }))}
            onChange={value => onSkuChange(Number(value))}
          />}
          {canEdit && sku && <Button theme="borderless" size="small" onClick={openEditor}>编辑资料</Button>}
        </div>
      )}
    >
      <div className="product-sales-overview">
        {photo && <div className="product-sales-photo">
          <img src={photo} alt={skuName || productName} loading="lazy" referrerPolicy="no-referrer" />
          {sku && <Button theme="borderless" size="small" onClick={() => onImages(sku)}>查看图片</Button>}
        </div>}
        <div className="product-sales-summary">
          {sku && <p className="product-sales-code">SKU {sku.sku_code}</p>}
          <h2>{skuName || productName}</h2>
          {skuName && skuName !== productName && <p className="product-sales-parent">所属款式 · {productName}</p>}
          {sku && (
            <div className="product-sales-actions">
              {canEstimate && <Button theme="solid" type="primary" onClick={() => setFreightSkuId(sku.id)}>试算运费</Button>}
              <Link className="product-sales-price-link" to={pricesHref}>查看价格</Link>
            </div>
          )}
          {sku && (factoryPrice != null || retailPrice != null) && (
            <dl className="product-sales-prices" aria-label="销售价格">
              {factoryPrice != null && <div><dt>出厂价</dt><dd>{formatUnitPrice(factoryPrice, 'CNY')}</dd></div>}
              {retailPrice != null && <div><dt>建议零售价</dt><dd>{formatUnitPrice(retailPrice, 'CNY')}</dd></div>}
            </dl>
          )}
          {sku && factoryPrice == null && retailPrice == null && (
            <p className="product-sales-status">{priceStatus ?? '当前 SKU 没有有效价格'}</p>
          )}
          {canEstimate && !hasParcelSize && !hasCartonSize && (
            <p className="product-sales-status">试算时需要填写实际外包装尺寸和毛重。</p>
          )}
        </div>
      </div>

      <div className="product-sales-details">
        <FieldGroup title="基本资料">
          <Field label="归属部门" value={departmentName} />
          <Field label="尺寸规格" value={sku?.specification} />
          <Field label="颜色" value={sku?.color} />
          <Field label="材质" value={sku?.material} />
          <Field label="计量单位" value={sku?.unit} />
          <Field label="标配清单" value={sku?.standard_package} />
        </FieldGroup>

        <FieldGroup title="包装与交付">
          <Field label="装箱数" value={sku?.carton_qty == null ? null : `${sku.carton_qty} ${sku.unit || '个'}/箱`} />
          <Field label="箱规 长*宽*高" value={cartonSize ? `${cartonSize} cm` : null} />
          <Field label="毛重" value={sku?.carton_weight == null ? null : `${sku.carton_weight} kg`} />
          <Field label="起订量" value={sku?.moq} />
          <Field label="交期" value={sku?.lead_time_days == null ? null : `${sku.lead_time_days} 天`} />
          <Field label="单件重量" value={sku?.weight == null ? null : `${sku.weight} kg`} />
          <Field label="内箱尺寸" value={innerCartonSize ? `${innerCartonSize} cm` : null} />
          <Field label="内箱含包装重" value={sku?.bulk_gross_weight == null ? null : `${sku.bulk_gross_weight} kg`} />
          <Field label="单个包装体积" value={sku?.unit_package_volume == null ? null : `${sku.unit_package_volume} m³`} />
          {canReadCost && <Field label="装箱人工成本" value={packingCostStatus ?? null} />}
        </FieldGroup>

        <FieldGroup title="销售话术" hint="业务员直接照着说">
          <Field label="卖点 1" value={sku?.selling_point_1} />
          <Field label="卖点 2" value={sku?.selling_point_2} />
          <Field label="卖点 3" value={sku?.selling_point_3} />
          <Field label="适用场景" value={sku?.usage_scenario} />
          <Field label="对标竞品/差异点" value={sku?.competitor_diff} />
        </FieldGroup>

        {canReadCost && (
          <FieldGroup title="价格与毛利" hint="仅价格管理权限可见">
            <Field label="出厂价" value={factoryPrice == null ? null : formatUnitPrice(factoryPrice, 'CNY')} />
            <Field label="建议零售价" value={retailPrice == null ? null : formatUnitPrice(retailPrice, 'CNY')} />
            <Field
              label="最低折扣"
              value={minDiscount == null
                ? null
                : `${(minDiscount * 10).toFixed(1)} 折（保护价 ${formatUnitPrice(floorPrice!.minimum_price, 'CNY')}）`}
            />
            <Field label="单件成本" value={sku?.unit_cost == null ? null : formatUnitPrice(sku.unit_cost, 'CNY')} />
            <Field
              label="毛利率"
              tone={grossMargin != null && grossMargin < 0.2 ? 'danger' : undefined}
              value={grossMargin == null ? null : `${(grossMargin * 100).toFixed(1)}%`}
            />
          </FieldGroup>
        )}

        <FieldGroup title="更新与备注">
          <Field label="最后更新" value={product.updated_at ? formatBeijingTime(product.updated_at) : null} />
          <Field label="审核人" value={sku?.reviewer} />
          <Field label="备注" value={product.remark} />
        </FieldGroup>
      </div>

      {sku && canEstimate && (
        <SideSheet
          title="运费试算"
          className="quote-freight-sheet product-sales-freight-sheet"
          width="min(960px, 100vw)"
          visible={freightSkuId === sku.id}
          onCancel={() => setFreightSkuId(undefined)}
        >
          <ExpressFreightPanel
            key={sku.id}
            initialSkuId={sku.id}
          />
        </SideSheet>
      )}

      <SideSheet
        title="编辑产品信息卡"
        className="product-sales-edit-sheet"
        width="min(560px, 100vw)"
        visible={editing}
        onCancel={() => setEditing(false)}
        footer={(
          <div className="product-sales-edit-footer">
            <Button onClick={() => setEditing(false)}>取消</Button>
            <Button theme="solid" type="primary" loading={save.isPending} onClick={() => save.mutate()}>保存</Button>
          </div>
        )}
      >
        <div className="product-sales-edit-form">
          <label>
            <span>归属部门</span>
            <Select
              value={form.department_id ?? undefined}
              placeholder="选择归属部门"
              optionList={(departments.data || []).map(item => ({ value: item.id, label: item.name }))}
              onChange={value => set('department_id', value == null ? null : Number(value))}
            />
          </label>
          <label>
            <span>标配清单</span>
            <Input
              value={form.standard_package}
              placeholder="名称 + 外径/长度，不写克重"
              maxLength={500}
              onChange={value => set('standard_package', value)}
            />
          </label>
          <label>
            <span>交期（天）</span>
            <InputNumber
              value={form.lead_time_days ?? undefined}
              min={0}
              max={3650}
              precision={0}
              placeholder="从下单到出货的自然日"
              onChange={value => set('lead_time_days', typeof value === 'number' ? value : null)}
            />
          </label>
          <label>
            <span>卖点 1</span>
            <Input value={form.selling_point_1} maxLength={200} placeholder="一句话说清凭什么买你"
              onChange={value => set('selling_point_1', value)} />
          </label>
          <label>
            <span>卖点 2</span>
            <Input value={form.selling_point_2} maxLength={200} placeholder="第二个决策理由，别和卖点 1 重复"
              onChange={value => set('selling_point_2', value)} />
          </label>
          <label>
            <span>卖点 3</span>
            <Input value={form.selling_point_3} maxLength={200} placeholder="最多三条，再多客户记不住"
              onChange={value => set('selling_point_3', value)} />
          </label>
          <label>
            <span>适用场景</span>
            <Input value={form.usage_scenario} maxLength={200} placeholder="客户在什么场合用"
              onChange={value => set('usage_scenario', value)} />
          </label>
          <label>
            <span>对标竞品/差异点</span>
            <Input value={form.competitor_diff} placeholder="比谁好、好在哪"
              onChange={value => set('competitor_diff', value)} />
          </label>
          <label>
            <span>审核人</span>
            <Input value={form.reviewer} maxLength={64} placeholder="谁核对过这一行资料"
              onChange={value => set('reviewer', value)} />
          </label>
          {canReadCost && (
            <label>
              <span>单件成本（内部，仅主管可见）</span>
              <InputNumber
                value={form.unit_cost ?? undefined}
                min={0}
                precision={4}
                placeholder="含料工费，不含运费"
                onChange={value => set('unit_cost', typeof value === 'number' ? value : null)}
              />
            </label>
          )}
          <p className="product-sales-edit-note">
            出厂价、建议零售价、最低保护价在价格中心维护；毛利率 = （出厂价 − 单件成本）÷ 出厂价。
          </p>
        </div>
      </SideSheet>
    </SectionCard>
  )
}
