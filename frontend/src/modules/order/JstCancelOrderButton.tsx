import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Button, Popconfirm, Toast } from '@douyinfe/semi-ui'
import { api } from '../../shared/api/client'

export default function JstCancelOrderButton({ orderId }: { orderId: string }) {
  const queryClient = useQueryClient()
  const cancel = useMutation({
    mutationFn: () => api.post(`/orders/jst/${orderId}/cancel`, {}),
    onSuccess: () => Toast.success('聚水潭已确认取消订单'),
    onError: error => Toast.error(error.message),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['jst-order-detail', orderId] })
      void queryClient.invalidateQueries({ queryKey: ['quote-version'] })
      void queryClient.invalidateQueries({ queryKey: ['quotes'] })
    },
  })

  return (
    <Popconfirm
      title={`取消聚水潭订单 ${orderId}`}
      content="订单取消后，可使用原报价重新下单"
      onConfirm={() => cancel.mutate()}
    >
      <Button theme="outline" type="danger" loading={cancel.isPending}>取消订单</Button>
    </Popconfirm>
  )
}
