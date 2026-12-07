import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Select } from '@douyinfe/semi-ui'

import { searchPricingSkus, type PricingSkuOption } from '../../shared/api/pricing'
import { formatUnitPrice } from '../../shared/components/money'
import { skuSelectedLabel } from './skuSearchLabel'

/**
 * 报价录入用的 SKU 搜索选择器。
 *
 * 为什么不用 `Select` 直接铺全量 option：
 * 生产有 5000+ SKU，全量塞进下拉既慢又没必要。这里输入后走服务端模糊搜索，
 * 只取前 20 条；下拉里的每一行直接给出业务员判断要用的三件事：
 * 产品图、编码、建议价。选中后输入框只显示短标签，避免图片把 32px 的
 * 表单行撑高、把旁边数量和单价挤歪。
 */

type SkuOption = {
  value: number
  label: ReactNode
  selectedLabel: string
  /** 选中后用独立的两段渲染：名称可省略，编码始终露出来。 */
  selectedName?: string
  selectedCode?: string
  sku?: PricingSkuOption
}

function titleOf(sku: PricingSkuOption): string {
  return (sku.name || sku.product_name || '未命名产品').trim()
}

function subtitleOf(sku: PricingSkuOption): string {
  const parts: string[] = []
  if (sku.product_name && sku.product_name !== titleOf(sku)) parts.push(sku.product_name)
  if (sku.specification) parts.push(`规格 ${sku.specification}`)
  if (sku.unit) parts.push(`单位 ${sku.unit}`)
  return parts.join(' · ')
}

function priceNode(sku: PricingSkuOption): ReactNode {
  if (sku.price_status === 'conflict') {
    return <em className="is-warn">价格版本冲突</em>
  }
  if (sku.sale_price == null || sku.price_status === 'missing') {
    return <em>未维护建议价</em>
  }
  return (
    <>
      <b>{formatUnitPrice(sku.sale_price, 'CNY')}</b>
      <em>建议价</em>
    </>
  )
}

function optionLabel(sku: PricingSkuOption): ReactNode {
  const subtitle = subtitleOf(sku)
  return (
    <div className="sku-search-option">
      <span className={`sku-search-thumb${sku.image_url ? '' : ' is-empty'}`}>
        {sku.image_url
          ? <img src={sku.image_url} alt="" loading="lazy" referrerPolicy="no-referrer" />
          : '无图'}
      </span>
      <span className="sku-search-main">
        <span className="sku-search-name" title={titleOf(sku)}>{titleOf(sku)}</span>
        <span className="sku-search-meta" title={[sku.sku_code && `编码 ${sku.sku_code}`, subtitle].filter(Boolean).join(' · ')}>
          {sku.sku_code && <b>编码 {sku.sku_code}</b>}
          {subtitle && <span> · {subtitle}</span>}
        </span>
      </span>
      <span className="sku-search-price">{priceNode(sku)}</span>
    </div>
  )
}

export default function SkuSearchSelect({
  value, fallbackLabel, disabled, onChange,
}: {
  value?: number
  /** 已保存明细回填时用：当前选中 SKU 不在搜索结果里，也要显示得出名字。 */
  fallbackLabel?: string
  disabled?: boolean
  onChange: (sku: PricingSkuOption | undefined) => void
}) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [keyword, setKeyword] = useState('')
  const composingRef = useRef(false)
  /**
   * Semi 的 onChange 在快速改搜索结果时可能拿到上一轮 optionList 的闭包，
   * 按 id 去当前 options 里找会找不到。这里按 id 累积所有已经出现过的
   * SKU，onChange 只认 id，回查这份表。
   */
  const skuByIdRef = useRef(new Map<number, PricingSkuOption>())

  useEffect(() => {
    const timer = setTimeout(() => setKeyword(search.trim()), 250)
    return () => clearTimeout(timer)
  }, [search])

  const query = useQuery({
    queryKey: ['quote-sku-search', keyword],
    queryFn: () => searchPricingSkus({ keyword, limit: 20 }),
    enabled: open && !disabled,
    placeholderData: (previous) => previous,
    staleTime: 30_000,
  })

  useEffect(() => {
    for (const sku of query.data ?? []) skuByIdRef.current.set(sku.id, sku)
  }, [query.data])

  const options: SkuOption[] = (query.data ?? []).map((sku) => ({
    value: sku.id,
    label: optionLabel(sku),
    selectedLabel: skuSelectedLabel(sku),
    selectedName: titleOf(sku),
    selectedCode: sku.sku_code || undefined,
    sku,
  }))
  if (value != null && !options.some((option) => option.value === value)) {
    const text = fallbackLabel || `SKU 编号 ${value}`
    // 已保存明细只有“名称（编码：xxx）”字符串，拆成两段后编码才不会被省略号吃掉。
    const matched = text.match(/^(.*)（编码：([^）]+)）$/)
    options.unshift({
      value,
      label: text,
      selectedLabel: text,
      selectedName: matched?.[1],
      selectedCode: matched?.[2],
    })
  }

  return (
    <Select
      aria-label="搜索并选择现货 SKU"
      className="sku-search-select"
      style={{ width: '100%' }}
      placeholder="输入产品名称、编码或规格搜索"
      value={value}
      disabled={disabled}
      optionList={options}
      /* 必须给一个 truthy 的 filter，Semi 才会渲染搜索输入框；
         真正的筛选已经在服务端做完，所以这里固定返回 true，避免它再按
         ReactNode label 做一次本地过滤，把“按款号搜到、但标签里没款号”的行吃掉。 */
      filter={() => true}
      remote
      showClear
      loading={query.isFetching || search.trim() !== keyword}
      emptyContent={query.isFetching ? '搜索中…' : '没有匹配的 SKU，换个名称或编码试试'}
      dropdownClassName="sku-search-dropdown"
      onDropdownVisibleChange={(visible) => {
        setOpen(visible)
        if (!visible) {
          setSearch('')
          setKeyword('')
        }
      }}
      onSearch={(next) => {
        if (!composingRef.current) setSearch(next)
      }}
      inputProps={{
        onCompositionStart: () => { composingRef.current = true },
        onCompositionEnd: (event) => {
          composingRef.current = false
          const next = event.currentTarget.value
          // 等输入法最后一次 input 事件走完，再用最终中文触发搜索。
          window.setTimeout(() => setSearch(next), 0)
        },
      }}
      renderSelectedItem={(option: unknown) => {
        const item = option as SkuOption
        if (!item.selectedName || !item.selectedCode) return item.selectedLabel
        return (
          <span className="sku-selected-label">
            <span className="sku-selected-name">{item.selectedName}</span>
            <span className="sku-selected-code">{item.selectedCode}</span>
          </span>
        )
      }}
      onChange={(next) => {
        const nextValue = next as number | undefined
        if (nextValue == null) {
          onChange(undefined)
          return
        }
        // 已保存明细的兜底项不在 skuByIdRef 里；点它不应把原值清掉。
        const sku = skuByIdRef.current.get(nextValue)
        if (sku) onChange(sku)
      }}
    />
  )
}
