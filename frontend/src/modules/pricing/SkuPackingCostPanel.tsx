import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button, Input, Modal, Toast } from '@douyinfe/semi-ui'
import { getSkuPackingCost, updateSkuPackingCost } from '../../shared/api/pricing'
import SectionCard from '../../shared/components/SectionCard'

export default function SkuPackingCostPanel({ skuId }: { skuId: number }) {
  const queryClient = useQueryClient()
  const queryKey = ['sku-packing-cost', skuId]
  const query = useQuery({ queryKey, queryFn: () => getSkuPackingCost(skuId) })
  const [edit, setEdit] = useState<{ value: string; expected: string | null } | null>(null)
  const save = useMutation({
    mutationFn: async () => {
      if (!edit) throw new Error('请先打开成本编辑')
      const value = edit.value.trim()
      if (value && !/^\d{1,10}(\.\d{1,2})?$/.test(value)) {
        throw new Error('请填写非负金额，最多 10 位整数、2 位小数')
      }
      return updateSkuPackingCost(skuId, value || null, edit.expected)
    },
    onSuccess: (data) => {
      queryClient.setQueryData(queryKey, data)
      setEdit(null)
      Toast.success('装箱额外人工成本已保存')
    },
    onError: (error: Error) => {
      Toast.error(error.message)
      void queryClient.invalidateQueries({ queryKey })
    },
  })
  return (
    <SectionCard title="装箱额外人工成本" style={{ marginBottom: 16 }} extra={
      <Button theme="outline" disabled={!query.data || query.isFetching} onClick={() => {
        const value = query.data!.carton_extra_labor_cost
        setEdit({ value: value ?? '', expected: value })
      }}>维护成本</Button>
    }>
      {query.isError ? <Button onClick={() => void query.refetch()}>读取失败，点击重试</Button> : (
        <div style={{ fontSize: 18, fontWeight: 600 }}>
          {query.isLoading ? '读取中…' : query.data?.carton_extra_labor_cost == null
            ? '未维护' : `${query.data.carton_extra_labor_cost} 元/箱`}
        </div>
      )}
      <div style={{ marginTop: 8, fontSize: 12, color: 'var(--crm-text-3)' }}>
        单独记录装箱人工费用，当前不会自动计入核价或报价成本。
      </div>
      <Modal title="维护装箱额外人工成本" visible={edit !== null} onCancel={() => {
        if (!save.isPending) setEdit(null)
      }} onOk={() => save.mutate()} confirmLoading={save.isPending}>
        <label htmlFor="packing-labor-cost">金额（元/箱）</label>
        <Input id="packing-labor-cost" inputMode="decimal" style={{ marginTop: 8 }}
          value={edit?.value ?? ''} disabled={save.isPending}
          onChange={(value) => setEdit((current) => current ? { ...current, value } : current)}
          placeholder="留空表示未维护，确实为零请填 0" />
      </Modal>
    </SectionCard>
  )
}
