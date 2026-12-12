import { Children, useMemo, useState, type ReactElement, type ReactNode } from 'react'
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

/**
 * 一个字段。模板里除「毛利率」是灰底自动算，其余 24 列都是黄底待填，
 * 所以默认按"必填"处理：没填就显式写「待填」+ 标签前一个黄点，
 * 而不是藏起来或者含糊地写「未维护」——这张卡同时是补资料的清单。
 */
function Field({ label, value, auto }: { label: string; value: FieldValue; auto?: boolean }) {
  const empty = isEmptyValue(value)
  return (
    <div className="product-sales-field">
      <dt>
        {label}
        {!auto && empty && <i className="product-sales-req" aria-hidden />}
      </dt>
      <dd className={[empty ? (auto ? 'product-sales-empty' : 'product-sales-todo') : '']
        .filter(Boolean).join(' ') || undefined}>
        {empty ? (auto ? '自动算' : '待填') : value}
      </dd>
    </div>
  )
}

function FieldGroup({ title, children, hint, accent, cols = 3 }: {
  title: string; children: ReactNode; hint?: string; accent?: string; cols?: 1 | 2 | 3
}) {
  // 每组一张独立白卡 + 一条 3px 色条：产品信息卡不再把 20 多个字段平铺进一张大卡里罗列。
  // 色条只区分模块性质（资料=蓝、话术=紫、台账=灰），不做装饰，一页最多三种色。
  // 标题右侧的 x/y 是这一组的补齐进度：分子是已填的必填项，全填完转绿。
  const items = Children.toArray(children) as ReactElement<{ value?: FieldValue; auto?: boolean }>[]
  const required = items.filter(item => !item.props.auto)
  const filled = required.filter(item => !isEmptyValue(item.props.value)).length
  const done = required.length > 0 && filled === required.length
  return (
    <section className="card-block product-sales-section" aria-label={title}>
      <h3>
        {accent && <span className="product-sales-section-bar" style={{ background: accent }} aria-hidden />}
        {title}
        {hint && <span className="product-sales-hint">{hint}</span>}
        {required.length > 0 && (
          <span className={`product-sales-progress${done ? ' is-done' : ''}`} title="已填 / 必填">{filled}/{required.length}</span>
        )}
      </h3>
      <dl className={`product-sales-fields product-sales-fields--col${cols}`}>{children}</dl>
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
  // 口径（2026-12-12 按《产品身份卡 · 销售版》对齐）：
  // 出厂价 = 基本售价/分销供货价（聚水潭 sale_price）；建议零售价 = 吊牌价（market_price）；
  // 单件成本 = 聚水潭 cost_price，只有 price:manage 拿得到。
  const factoryPrice = prices.data?.factory_price
  const retailPrice = prices.data?.market_price || null
  const costPrice = prices.data?.cost_price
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

  // 最低折扣 = 控价（最低保护价）÷ 建议零售价；没维护吊牌价时退回出厂价当分母。
  const minDiscount = useMemo(() => {
    const base = retailPrice ?? factoryPrice
    if (floorPrice?.minimum_price == null || base == null || !Number(base)) return null
    return Number(floorPrice.minimum_price) / Number(base)
  }, [floorPrice, retailPrice, factoryPrice])

  // 毛利率 =（出厂价 − 单件成本）÷ 出厂价；没有成本权限或成本未维护时不算。
  const grossMargin = useMemo(() => {
    if (factoryPrice == null || costPrice == null) return null
    const base = Number(factoryPrice)
    if (!base) return null
    return (base - Number(costPrice)) / base
  }, [factoryPrice, costPrice])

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
  // 「更多参数」默认展开：这几项也是要维护的，收起来只会让页面下半截更空
  const [extraOpen, setExtraOpen] = useState(true)

  return (
    <div className="product-sales-page">
      <div className="card-block product-sales-card">
        <div className="product-sales-head">
          <span className="card-title">产品信息卡</span>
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
        </div>
        <div className="product-sales-overview">
        {photo && <div className="product-sales-photo">
          <img src={photo} alt={skuName || productName} loading="lazy" referrerPolicy="no-referrer" />
          {sku && <Button theme="borderless" size="small" onClick={() => onImages(sku)}>查看图片</Button>}
        </div>}
        <div className="product-sales-summary">
          {sku && <p className="product-sales-code">产品编码 {sku.sku_code}</p>}
          <h2>{skuName || productName}</h2>
          {skuName && skuName !== productName && <p className="product-sales-parent">所属款式 · {productName}</p>}
          {sku && (
            <div className="product-sales-actions">
              {canEstimate && <Button theme="solid" type="primary" onClick={() => setFreightSkuId(sku.id)}>试算运费</Button>}
              <Link className="product-sales-price-link" to={pricesHref}>查看价格</Link>
            </div>
          )}
          {sku && (
            <dl className="product-sales-prices" aria-label="销售价格">
              <div className={factoryPrice == null ? 'is-empty' : undefined}>
                <dt>出厂价</dt>
                <dd>{factoryPrice == null ? (priceStatus ?? '未维护') : formatUnitPrice(factoryPrice, 'CNY')}</dd>
              </div>
              <div className={retailPrice == null ? 'is-empty' : undefined}>
                <dt>建议零售价</dt>
                <dd>{retailPrice == null ? '未维护' : formatUnitPrice(retailPrice, 'CNY')}</dd>
              </div>
              <div className={floorPrice?.minimum_price == null ? 'is-empty' : undefined}>
                <dt>
                  最低折扣
                  {floorPrice?.minimum_price != null && minDiscount != null && (
                    <em>{(minDiscount * 10).toFixed(1)} 折</em>
                  )}
                </dt>
                <dd>{floorPrice?.minimum_price == null ? '未维护' : formatUnitPrice(floorPrice.minimum_price, 'CNY')}</dd>
              </div>
              {canReadCost && (
                <div className={`is-internal${costPrice == null ? ' is-empty' : ''}`}>
                  <dt>单件成本</dt>
                  <dd>{costPrice == null ? '未维护' : formatUnitPrice(costPrice, 'CNY')}</dd>
                </div>
              )}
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

        </div>
      </div>

      </div>

      <div className="product-sales-grid">
        <div className="product-sales-col">
          <FieldGroup title="产品资料" accent="#3b6fe0">
            <Field label="归属部门" value={departmentName} />
            <Field label="尺寸规格" value={sku?.specification} />
            <Field label="颜色" value={sku?.color} />
            <Field label="材质" value={sku?.material} />
            <Field label="标配清单" value={sku?.standard_package} />
          </FieldGroup>
          <FieldGroup
            title="包装与交付"
            accent="#3b6fe0"
            hint={canEstimate && !hasParcelSize && !hasCartonSize ? '补齐外包装尺寸和毛重才能试算运费' : undefined}
          >
            <Field label="装箱数(个/箱)" value={sku?.carton_qty == null ? null : `${sku.carton_qty} ${sku.unit || '个'}/箱`} />
            <Field label="箱规 长*宽*高(cm)" value={cartonSize ? `${cartonSize} cm` : null} />
            <Field label="毛重(kg)" value={sku?.carton_weight == null ? null : `${sku.carton_weight} kg`} />
            <Field label="起订量" value={sku?.moq} />
            <Field label="交期(天)" value={sku?.lead_time_days == null ? null : `${sku.lead_time_days} 天`} />
          </FieldGroup>

            {/* 模板 25 列之外的系统字段收进折叠区：主卡只保留销售版口径，别把模板没有的东西混进去 */}
            <details className="product-sales-extra" open={extraOpen} onToggle={event => setExtraOpen((event.target as HTMLDetailsElement).open)}>
              <summary>更多参数（模板外，系统扩展）</summary>
              <dl className="product-sales-fields">
                <Field label="计量单位" value={sku?.unit} />
                <Field label="单件重量" value={sku?.weight == null ? null : `${sku.weight} kg`} />
                <Field label="内箱尺寸" value={innerCartonSize ? `${innerCartonSize} cm` : null} />
                <Field label="内箱含包装重" value={sku?.bulk_gross_weight == null ? null : `${sku.bulk_gross_weight} kg`} />
                <Field label="单个包装体积" value={sku?.unit_package_volume == null ? null : `${sku.unit_package_volume} m³`} />
                {canReadCost && <Field label="装箱人工成本" value={packingCostStatus ?? null} />}
              </dl>
            </details>

        </div>

        <div className="product-sales-col">
          <FieldGroup title="销售话术" accent="#7c5cff" hint="业务员直接照着说" cols={1}>
            <Field label="卖点 1" value={sku?.selling_point_1} />
            <Field label="卖点 2" value={sku?.selling_point_2} />
            <Field label="卖点 3" value={sku?.selling_point_3} />
            <Field label="适用场景" value={sku?.usage_scenario} />
            <Field label="对标竞品/差异点" value={sku?.competitor_diff} />
          </FieldGroup>
          <FieldGroup title="更新与备注" accent="#9aa7b8" cols={1}>
            <Field label="最后更新" value={product.updated_at ? formatBeijingTime(product.updated_at) : null} auto />
            <Field label="审核人" value={sku?.reviewer} />
            <Field label="备注" value={product.remark} />
          </FieldGroup>
        </div>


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
          <p className="product-sales-edit-note">
            出厂价、建议零售价由聚水潭同步，控价在价格中心维护；毛利率 =（出厂价 − 单件成本）÷ 出厂价。
          </p>
        </div>
      </SideSheet>
    </div>
  )
}
