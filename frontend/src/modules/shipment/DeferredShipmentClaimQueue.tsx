import type { ComponentProps } from 'react'
import { Button } from '@douyinfe/semi-ui'
import { useQuery } from '@tanstack/react-query'
import type ShipmentClaimQueue from './ShipmentClaimQueue'

// 工作台只需显示榜单和入口，打开明细时再加载认领表格、日历和客户表单。
// 两个入口共用模块，关闭后再次打开仍由原组件重新读取业务数据。
export default function DeferredShipmentClaimQueue(props: ComponentProps<typeof ShipmentClaimQueue>) {
  const moduleQuery = useQuery({
    queryKey: ['shipment-claim-module'],
    queryFn: () => import('./ShipmentClaimQueue'),
    staleTime: 'static',
  })
  const Queue = moduleQuery.data?.default
  if (Queue) return <Queue {...props} />
  return <div role="status">
    {moduleQuery.isError
      ? <Button size="small" onClick={() => void moduleQuery.refetch()}>重新加载出库单明细</Button>
      : '正在加载出库单明细'}
    <Button size="small" theme="borderless" onClick={props.onClose}>关闭</Button>
  </div>
}
