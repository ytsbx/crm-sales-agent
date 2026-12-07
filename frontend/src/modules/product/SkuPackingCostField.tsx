import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button, Input } from '@douyinfe/semi-ui'

import { getSkuPackingCost } from '../../shared/api/pricing'

export interface PackingCostDraft {
  value: string
  original: string | null
  ready: boolean
}

interface Props {
  /** 新建 SKU 时传 null：没有历史值，直接可填。 */
  skuId: number | null
  disabled?: boolean
  onDraftChange: (draft: PackingCostDraft) => void
}

/**
 * 产品详情里的「装箱额外人工成本」输入行。
 *
 * 金额仍走价格中心的 packing-cost 接口：产品接口不返回成本，
 * 这样没有 price:manage 的人看不到金额，也不会因为表单提交覆盖成本。
 */
export default function SkuPackingCostField({ skuId, disabled, onDraftChange }: Props) {
  const query = useQuery({
    queryKey: ['sku-packing-cost', skuId],
    queryFn: () => getSkuPackingCost(skuId!),
    enabled: skuId != null,
    staleTime: 0,
  })
  const [value, setValue] = useState('')

  useEffect(() => {
    if (skuId == null) {
      setValue('')
      onDraftChange({ value: '', original: null, ready: true })
      return
    }
    // 切 SKU 时 useQuery 可能还留着上一条缓存，必须核对 sku_id 再回填。
    if (!query.data || query.data.sku_id !== skuId) return
    const raw = query.data.carton_extra_labor_cost
    setValue(raw ?? '')
    onDraftChange({ value: raw ?? '', original: raw ?? null, ready: true })
    // onDraftChange 是父组件内联函数，放进依赖会每次渲染都回填并覆盖用户输入。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [skuId, query.data])

  const loading = skuId != null && query.isLoading
  const failed = skuId != null && query.isError

  return (
    <div className="full">
      <div className="form-field-label">装箱额外人工成本（元/箱，选填）</div>
      <Input
        inputMode="decimal"
        value={value}
        disabled={disabled || loading || failed}
        onChange={(next) => {
          setValue(next)
          onDraftChange({
            value: next,
            original: query.data?.sku_id === skuId
              ? query.data.carton_extra_labor_cost ?? null
              : null,
            ready: true,
          })
        }}
        placeholder={loading ? '读取中…' : '留空表示未维护；确实为零请填 0'}
      />
      <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-text-3)' }}>
        单独记录，不计入核价或报价成本
      </div>
      {failed && (
        <div style={{ marginTop: 4, fontSize: 12, color: 'var(--crm-error)' }}>
          当前值读取失败，暂不能修改。
          <Button theme="borderless" size="small" onClick={() => void query.refetch()}>
            重试
          </Button>
        </div>
      )}
    </div>
  )
}
